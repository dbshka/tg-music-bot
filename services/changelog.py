"""
Auto Changelog Broadcast on Deploy.
Sends a one-time HTML update message to all reachable users when BOT_VERSION changes.
Persists `last_announced_version` in both local SQLite (`app_meta`) and Cloudflare D1
(when configured) so Render Free restarts never duplicate broadcasts.
"""
import asyncio
import logging
from typing import Any, Dict, List, Optional

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

import config
from services.database import (
    get_all_broadcast_chat_ids_async,
    get_app_meta_async,
    set_app_meta_async,
)
from services.persistent_cache import (
    get_all_persistent_chat_ids_async,
    get_persistent_meta_async,
    set_persistent_meta_async,
)

logger = logging.getLogger(__name__)

META_KEY_LAST_VERSION = "last_announced_version"
BROADCAST_DELAY_SECONDS = 0.06


def get_whatsnew_text(version: Optional[str] = None) -> str:
    """Возвращает аккуратное HTML-сообщение с номером версии и списком новых функций."""
    ver = version or config.BOT_VERSION
    return (
        f"🚀 <b>Обновление бота — v{ver}</b>\n\n"
        "Что нового:\n"
        "• 🎤 <b>Поиск по исполнителю</b> — напишите имя артиста, и бот покажет список его популярных треков со сквозной нумерацией кнопок (1–10, 11–20...);\n"
        "• 💿 <b>Альбомы и плейлисты</b> — поддержка Spotify, Apple Music, Яндекс Музыки и YouTube: пакетная отправка альбомов/плейлистов компактными медиагруппами (до 10 треков в одном сообщении) с единой обложкой и тегом альбома;\n"
        "• 📝 <b>Текст песни</b> — кнопка «📝 Текст» прямо под скачанным треком;\n"
        "• 🕘 <b>История загрузок</b> — команда /history для мгновенной повторной отправки последних треков.\n\n"
        "Посмотреть этот список в любой момент можно командой /whatsnew."
    )


async def get_last_announced_version_async() -> Optional[str]:
    """Проверяет последнюю разосланную версию в SQLite и Cloudflare D1."""
    local_ver = await get_app_meta_async(META_KEY_LAST_VERSION)
    if local_ver == config.BOT_VERSION:
        return local_ver
    d1_ver = await get_persistent_meta_async(META_KEY_LAST_VERSION)
    if d1_ver:
        # Синхронизируем локальную БД, если контейнер был пересобран на Render
        if d1_ver != local_ver:
            await set_app_meta_async(META_KEY_LAST_VERSION, d1_ver)
        return d1_ver
    return local_ver


async def mark_version_announced_async(version: str) -> None:
    """Фиксирует версию как разосланную в SQLite и Cloudflare D1."""
    await set_app_meta_async(META_KEY_LAST_VERSION, version)
    try:
        await set_persistent_meta_async(META_KEY_LAST_VERSION, version)
    except Exception as ex:
        logger.debug("D1 meta sync skipped: %s", ex)


async def collect_all_chat_ids_async() -> List[int]:
    """Объединяет уникальные chat_id из локального SQLite и Cloudflare D1."""
    local_ids = await get_all_broadcast_chat_ids_async()
    d1_ids: List[int] = []
    try:
        d1_ids = await get_all_persistent_chat_ids_async()
    except Exception as ex:
        logger.debug("D1 users fetch skipped: %s", ex)

    seen = set()
    unique: List[int] = []
    for cid in (*local_ids, *d1_ids):
        if cid not in seen:
            seen.add(cid)
            unique.append(cid)
    return unique


async def announce_update_if_needed(
    bot: Any,
    delay_sec: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """
    Если AUTO_ANNOUNCE_UPDATE включён и текущая BOT_VERSION ещё не рассылалась:
    1. Сразу фиксирует last_announced_version = BOT_VERSION (защита от повторной рассылки при рестарте).
    2. Отправляет сообщение всем уникальным пользователям с паузой 0.06с и обработкой FloodWait / 403 / 400.
    3. Отправляет краткий итог администраторам (ADMIN_IDS).
    """
    if not config.AUTO_ANNOUNCE_UPDATE:
        logger.info("AUTO_ANNOUNCE_UPDATE отключён — рассылка обновлений пропущена.")
        return None

    if delay_sec > 0:
        await asyncio.sleep(delay_sec)

    current_ver = config.BOT_VERSION
    last_ver = await get_last_announced_version_async()
    if last_ver == current_ver:
        logger.info("Версия v%s уже анонсирована ранее — рассылка пропущена.", current_ver)
        return None

    # Сразу фиксируем версию, чтобы рестарт контейнера во время рассылки не запустил дубль
    await mark_version_announced_async(current_ver)

    chat_ids = await collect_all_chat_ids_async()
    text = get_whatsnew_text(current_ver)

    delivered = 0
    unavailable = 0

    for cid in chat_ids:
        try:
            await bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
            delivered += 1
        except TelegramRetryAfter as retry_err:
            wait_for = max(0.1, float(getattr(retry_err, "retry_after", 1.0)))
            await asyncio.sleep(wait_for)
            try:
                await bot.send_message(chat_id=cid, text=text, parse_mode="HTML")
                delivered += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                unavailable += 1
            except Exception as inner_err:
                logger.warning("Ошибка повторной отправки анонса v%s пользователю %s: %s", current_ver, cid, inner_err)
                unavailable += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            unavailable += 1
        except Exception as err:
            logger.warning("Ошибка отправки анонса v%s пользователю %s: %s", current_ver, cid, err)
            unavailable += 1

        if BROADCAST_DELAY_SECONDS > 0:
            await asyncio.sleep(BROADCAST_DELAY_SECONDS)

    summary = {
        "version": current_ver,
        "total": len(chat_ids),
        "delivered": delivered,
        "unavailable": unavailable,
    }
    logger.info(
        "Анонс v%s завершён: всего=%d, доставлено=%d, недоступны=%d",
        current_ver, len(chat_ids), delivered, unavailable,
    )

    admin_text = (
        f"📣 <b>Авторассылка обновления v{current_ver} завершена</b>\n\n"
        f"Всего пользователей: <b>{len(chat_ids)}</b>\n"
        f"Доставлено: <b>{delivered}</b>\n"
        f"Недоступны: <b>{unavailable}</b>"
    )
    for admin_id in list(getattr(config, "ADMIN_IDS", [config.ADMIN_ID])):
        try:
            await bot.send_message(chat_id=admin_id, text=admin_text, parse_mode="HTML")
        except Exception as ex:
            logger.warning("Не удалось отправить итог рассылки админу %s: %s", admin_id, ex)

    return summary
