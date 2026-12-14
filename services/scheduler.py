"""
Priority Download Scheduler, Single-Flight deduplication, and Admin Failure Alerts.
Designed for Render Free (512 MB RAM, 0.1 CPU): zero extra threads, zero polling.
"""
import asyncio
import heapq
import itertools
import logging
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Deque, Dict, List, Optional, Tuple

import config

logger = logging.getLogger(__name__)

HIGH_PRIORITY = 0
LOW_PRIORITY = 1

_SECRET_URL_CREDS_RE = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@')
_VLESS_RE = re.compile(r'vless://\S+', re.IGNORECASE)
_TOKEN_RE = re.compile(r'\b\d{8,12}:[A-Za-z0-9_-]{30,}\b')


def sanitize_alert_text(text: str) -> str:
    """Удаляет возможные секреты (токены, пароли прокси, VLESS, cookies) из текста алертов."""
    if not text:
        return ""
    cleaned = _SECRET_URL_CREDS_RE.sub(r'\1***@', str(text))
    cleaned = _VLESS_RE.sub("vless://***", cleaned)
    cleaned = _TOKEN_RE.sub("***BOT_TOKEN***", cleaned)
    return cleaned[:300]


class DownloadScheduler:
    """
    Легковесный asyncio-планировщик слотов загрузки с приоритетами:
    - HIGH_PRIORITY (0): одиночные пользовательские запросы (текст, ссылка, inline, выбор из списка).
    - LOW_PRIORITY (1): пакетное скачивание треков из альбома / плейлиста.

    Внутри одного приоритета соблюдается FIFO.
    Совместим с интерфейсом asyncio.Semaphore (`async with scheduler:` и свойство `_value`).
    """

    def __init__(self, max_concurrent: int = 1):
        self._max_concurrent = max(1, int(max_concurrent))
        self._available = self._max_concurrent
        self._waiters: List[Tuple[int, int, asyncio.Future]] = []
        self._seq = itertools.count()

    @property
    def _value(self) -> int:
        """Количество свободных слотов (обратная совместимость с тестами DOWNLOAD_SEMAPHORE)."""
        return self._available

    @_value.setter
    def _value(self, val: int) -> None:
        self._available = max(0, int(val))

    @property
    def waiting_count(self) -> int:
        return sum(1 for _, _, fut in self._waiters if not fut.done())

    async def acquire(self, priority: int = HIGH_PRIORITY) -> bool:
        if self._available > 0:
            self._available -= 1
            return True

        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        entry = (int(priority), next(self._seq), fut)
        heapq.heappush(self._waiters, entry)
        try:
            await fut
            return True
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled() and fut.exception() is None:
                # Слот уже был передан этой задаче в момент отмены — возвращаем его в пул!
                self.release()
            else:
                fut.cancel()
            raise

    def release(self) -> None:
        while self._waiters:
            _prio, _seq, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(True)
                return
        if self._available < self._max_concurrent:
            self._available += 1

    @asynccontextmanager
    async def slot(self, priority: int = HIGH_PRIORITY):
        await self.acquire(priority=priority)
        try:
            yield
        finally:
            self.release()

    async def __aenter__(self):
        await self.acquire(priority=HIGH_PRIORITY)
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


class SingleFlight:
    """
    Дедупликация одновременных загрузок по каноническому ключу
    (norm_key, variant, audio_format, bitrate).
    Второй запрос не запускает yt-dlp/FFmpeg повторно, а ждёт результат первого.
    """

    def __init__(self):
        self._in_flight: Dict[Tuple[str, str, str, str], asyncio.Future] = {}

    async def acquire(self, key: Tuple[str, str, str, str]) -> Tuple[bool, asyncio.Future]:
        existing = self._in_flight.get(key)
        if existing is not None and not existing.done():
            return False, existing
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._in_flight[key] = fut
        return True, fut

    def complete(self, key: Tuple[str, str, str, str], value: Any) -> None:
        fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result(value)

    def fail(self, key: Tuple[str, str, str, str], exc: BaseException) -> None:
        fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_exception(exc)
            # Предотвращаем предупреждение "Future exception was never retrieved", если никто не ждал
            fut.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)

    def cancel(self, key: Tuple[str, str, str, str]) -> None:
        fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.cancel()

    def active_count(self) -> int:
        return len(self._in_flight)


def classify_failure_reason(errors: List[str]) -> str:
    """Классифицирует вероятную причину серийных сбоев по последним ошибкам."""
    joined = " | ".join(e.lower() for e in errors if e)
    if any(k in joined for k in ("sing-box", "vless", "10808", "10809", "socks5", "connection refused")):
        return "Проблема с VLESS / sing-box прокси"
    if any(k in joined for k in ("not a bot", "sign in", "cookie", "429", "too many requests", "bot-check", "age-restricted")):
        return "Блокировка YouTube (cookies / bot-check / 429)"
    if any(k in joined for k in ("timed out", "timeout", "proxy", "connection reset", "unreachable", "name resolution", "ssl")):
        return "Сетевой таймаут или недоступность прокси"
    if any(k in joined for k in ("ffmpeg", "ffprobe", "postprocessing", "conversion failed")):
        return "Ошибка обработки аудио (FFmpeg)"
    if any(k in joined for k in ("yt-dlp", "format", "extractor", "unavailable", "no audio")):
        return "Ошибка извлечения аудио (yt-dlp / источник)"
    return "Неизвестная серийная ошибка загрузки"


class FailureAlertTracker:
    """
    Отслеживает подряд идущие сбои загрузок и уведомляет администраторов
    при достижении порога (с cooldown и уведомлением о восстановлении).
    """

    def __init__(
        self,
        threshold: Optional[int] = None,
        cooldown_seconds: Optional[int] = None,
    ):
        self._threshold = threshold
        self._cooldown_seconds = cooldown_seconds
        self.consecutive_failures: int = 0
        self.last_alert_ts: float = 0.0
        self.alert_active: bool = False
        self._recent_errors: Deque[str] = deque(maxlen=5)

    @property
    def threshold(self) -> int:
        return self._threshold if self._threshold is not None else config.ALERT_FAILURE_THRESHOLD

    @property
    def cooldown_seconds(self) -> int:
        return self._cooldown_seconds if self._cooldown_seconds is not None else config.ALERT_COOLDOWN_SECONDS

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.last_alert_ts = 0.0
        self.alert_active = False
        self._recent_errors.clear()

    async def record_failure(self, bot: Any, error: BaseException, context: str = "") -> bool:
        """
        Фиксирует сбой загрузки. Возвращает True, если был отправлен алерт администратору.
        """
        self.consecutive_failures += 1
        err_clean = sanitize_alert_text(f"{type(error).__name__}: {error}")
        self._recent_errors.append(err_clean)

        if self.consecutive_failures < self.threshold:
            return False

        now = time.monotonic()
        if self.last_alert_ts > 0 and (now - self.last_alert_ts) < self.cooldown_seconds:
            return False

        self.last_alert_ts = now
        self.alert_active = True
        reason = classify_failure_reason(list(self._recent_errors))
        last_err = self._recent_errors[-1] if self._recent_errors else "unknown"
        ctx_line = f"\nКонтекст: <code>{sanitize_alert_text(context)}</code>" if context else ""
        msg_text = (
            f"⚠️ <b>Алерт: серийные сбои загрузок ({self.consecutive_failures} подряд)</b>\n\n"
            f"Вероятная причина: <b>{reason}</b>\n"
            f"Последняя ошибка: <code>{last_err}</code>"
            f"{ctx_line}"
        )
        await self._notify_admins(bot, msg_text)
        return True

    async def record_success(self, bot: Any) -> bool:
        """
        Сбрасывает счётчик сбоев. Если ранее был активен алерт, отправляет сообщение о восстановлении.
        """
        was_alert_active = self.alert_active
        self.consecutive_failures = 0
        self._recent_errors.clear()
        if was_alert_active:
            self.alert_active = False
            await self._notify_admins(bot, "✅ Загрузки снова работают.")
            return True
        return False

    async def _notify_admins(self, bot: Any, text: str) -> None:
        if bot is None:
            return
        admin_ids = list(getattr(config, "ADMIN_IDS", [config.ADMIN_ID]))
        for admin_id in admin_ids:
            try:
                await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
            except Exception as ex:
                logger.warning("Не удалось отправить алерт администратору %s: %s", admin_id, ex)


# Глобальные синглтоны (используются в downloader.py, handlers/music.py, handlers/browse.py)
SINGLE_FLIGHT = SingleFlight()
FAILURE_ALERT_TRACKER = FailureAlertTracker()
