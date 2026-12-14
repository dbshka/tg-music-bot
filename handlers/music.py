import asyncio
import html
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional

from aiogram import Router, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    FSInputFile,
    CallbackQuery,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from aiogram.utils.chat_action import ChatActionSender
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

from config import DEFAULT_AUDIO_BITRATE, MAX_FILE_SIZE_BYTES
from services.extractor import (
    find_first_url,
    resolve_track_url,
    resolve_text_to_track_info,
    resolve_canonical_track_info_async,
    has_track_modifiers,
    extract_track_modifiers,
    parse_url_and_modifiers,
    ExtractedTrack,
    UnsupportedUrlError,
)
from services.downloader import (
    download_track,
    DOWNLOAD_SEMAPHORE,
    log_memory_stage,
)
from services.database import (
    register_user_async,
    log_user_activity_async,
    increment_user_download_async,
    get_cached_track_async,
    delete_cached_track_async,
    normalize_cache_key,
    save_cached_track_async,
    save_cached_tracks_batch_async,
    invalidate_cached_file_id_async,
    save_user_history_async,
)
from services.lyrics import register_lyrics_target
from services.scheduler import FAILURE_ALERT_TRACKER, SINGLE_FLIGHT
from services.tracklist import (
    TRACKLIST_SESSIONS,
    detect_collection_url,
    extract_collection,
    is_probable_artist_query,
    render_tracklist_page,
    search_artist_tracks,
)
from services.identity import (
    extract_modifiers,
    format_track_display,
    is_candidate_matching_modifiers,
    parse_multi_artist_query,
)
from services.persistent_cache import (
    build_source_key,
    get_persistent_track_async,
    save_persistent_track_async,
    invalidate_persistent_track_async,
    check_metadata_match,
    sync_persistent_user_async,
)
from handlers.inline import is_unusable_file_id_error, is_valid_telegram_file_id
from handlers.tag_editor import get_audio_edit_keyboard

logger = logging.getLogger(__name__)

router = Router(name="music_router")
_BACKGROUND_TASKS: set = set()


def _track_bg_task(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


class SearchFSM(StatesGroup):
    waiting_for_artist = State()
    waiting_for_title = State()


def get_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура с кнопкой поиска по автору и названию."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Найти песню")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def get_cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    """Клавиатура с кнопкой отмены в режиме поиска."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Отмена")],
        ],
        resize_keyboard=True,
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id if message.from_user else message.chat.id
    chat_id = message.chat.id
    username = message.from_user.username if message.from_user else None
    full_name = message.from_user.full_name if message.from_user else None
    await register_user_async(user_id=user_id, chat_id=chat_id, username=username, full_name=full_name)
    _track_bg_task(sync_persistent_user_async(user_id=user_id, chat_id=chat_id))
    start_text = (
        "Поиск и загрузка музыки в MP3.\n\n"
        "Отправьте ссылку на трек или напишите:\n"
        "<code>Исполнитель — Название</code>\n\n"
        "Если исполнителей два или больше, укажите их через запятую:\n"
        "<code>Исполнитель 1, Исполнитель 2 — Название</code>\n\n"
        "Поддерживаемые платформы:\n"
        "Spotify · Apple Music · YouTube · SoundCloud · Яндекс Музыка\n\n"
        "Формат аудио: MP3.\n\n"
        "Также можно отправить аудиофайл и изменить его теги."
    )
    await message.answer(start_text, reply_markup=get_main_reply_keyboard(), parse_mode="HTML")


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext):
    await state.clear()
    help_text = (
        "Как пользоваться\n\n"
        "1. Загрузка по ссылке\n\n"
        "Отправьте ссылку на отдельный трек из одной из поддерживаемых платформ:\n"
        "Spotify · Apple Music · YouTube · SoundCloud · Яндекс Музыка\n\n"
        "Формат аудио: MP3.\n\n"
        "2. Поиск по названию\n\n"
        "Напишите:\n"
        "<code>Исполнитель — Название</code>\n\n"
        "Если исполнителей несколько:\n"
        "<code>Исполнитель 1, Исполнитель 2 — Название</code>\n\n"
        "Также можно использовать /search.\n\n"
        "3. Редактирование тегов\n\n"
        "Отправьте аудиофайл или нажмите «Изменить теги» под отправленным треком.\n\n"
        "Команды:\n\n"
        "/start — Главное меню\n"
        "/search — Поиск трека\n"
        "/donate — Поддержать проект\n"
        "/cancel — Отмена действия\n"
        "/help — Эта справка"
    )
    await message.answer(help_text, reply_markup=get_main_reply_keyboard(), parse_mode="HTML")


@router.message(Command("version"))
async def cmd_version(message: Message):
    from config import BOT_VERSION
    await message.answer(f"Версия: v{BOT_VERSION}")


@router.message(Command("cancel"))
@router.message(F.text.in_({"Отмена", "❌ Отмена"}))
async def cancel_handler(message: Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state:
        await state.clear()
        await message.answer("Поиск отменён.", reply_markup=get_main_reply_keyboard())
    else:
        await message.answer("Сейчас нечего отменять.", reply_markup=get_main_reply_keyboard())


@router.callback_query(F.data == "search:cancel")
async def cb_search_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.answer("Поиск отменён.")
    try:
        await callback.message.edit_text("Поиск отменён.")
    except Exception:
        pass


@router.message(F.text.in_({"Найти песню", "🔍 Найти песню (автор ➔ название)"}))
@router.message(Command("search"))
async def cmd_search_start(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(SearchFSM.waiting_for_artist)
    await message.answer(
        "Шаг 1 из 2: введите имя исполнителя.\n\n"
        "Если исполнителей два или больше, укажите их через запятую:\n"
        "<code>Исполнитель 1, Исполнитель 2</code>\n\n"
        "Можно сразу отправить исполнителя и название:\n"
        "<code>Исполнитель — Название</code>",
        reply_markup=get_cancel_reply_keyboard(),
        parse_mode="HTML"
    )


@router.callback_query(F.data == "search:use_quick_artist")
async def cb_use_quick_artist(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    artist = data.get("quick_artist")
    if not artist:
        await callback.answer("Исполнитель не указан.", show_alert=True)
        return
    await state.update_data(artist=artist)
    await state.set_state(SearchFSM.waiting_for_title)
    await callback.answer()
    prompt_text = (
        f"Исполнитель: <b>{html.escape(artist)}</b>\n\n"
        "Шаг 2 из 2: введите название трека."
    )
    try:
        await callback.message.edit_text(prompt_text, parse_mode="HTML")
    except Exception:
        await callback.message.answer(prompt_text, parse_mode="HTML", reply_markup=get_cancel_reply_keyboard())


@router.message(SearchFSM.waiting_for_artist)
async def process_search_artist(message: Message, state: FSMContext):
    if not message.text or message.text.startswith("/"):
        return
    artist_text = message.text.strip()
    if not artist_text:
        return

    # Если пользователь прислал ссылку
    url = find_first_url(artist_text)
    if url:
        await state.clear()
        clean_url, mods, _ = parse_url_and_modifiers(artist_text)
        variant = ", ".join(mods) if mods else "original"
        await _execute_download_and_send(message=message, raw_query=artist_text, url=clean_url or url, variant=variant)
        return

    # Если пользователь прислал сразу "Исполнитель — Название" или "Исполнитель 1, Исполнитель 2 -- Название"
    artists_list, parsed_title, raw_artist = parse_multi_artist_query(artist_text)
    if parsed_title and raw_artist:
        await state.clear()
        artist_words = set(re.findall(r'[\w]+', raw_artist.lower()))
        clean_title, mods = extract_track_modifiers(parsed_title, ignore_words=artist_words)
        variant = ", ".join(mods) if mods else "original"
        display_name = format_track_display(artists_list, clean_title)
        await message.answer(
            f"Ищу: <b>{html.escape(display_name)}</b>",
            parse_mode="HTML",
            reply_markup=get_main_reply_keyboard()
        )
        await _execute_download_and_send(
            message=message,
            raw_query=artist_text,
            custom_artist=raw_artist,
            custom_title=clean_title,
            variant=variant
        )
        return

    await state.update_data(artist=artist_text)
    await state.set_state(SearchFSM.waiting_for_title)
    await message.answer(
        f"Исполнитель: <b>{html.escape(artist_text)}</b>\n\n"
        "Шаг 2 из 2: введите название трека.",
        parse_mode="HTML",
        reply_markup=get_cancel_reply_keyboard()
    )


@router.message(SearchFSM.waiting_for_title)
async def process_search_title(message: Message, state: FSMContext):
    if not message.text or message.text.startswith("/"):
        return
    title_text = message.text.strip()
    if not title_text:
        return

    # Если пользователь прислал ссылку
    url = find_first_url(title_text)
    if url:
        await state.clear()
        await message.answer("Ссылка принята.", reply_markup=get_main_reply_keyboard())
        clean_url, mods, _ = parse_url_and_modifiers(title_text)
        variant = ", ".join(mods) if mods else "original"
        await _execute_download_and_send(message=message, raw_query=title_text, url=clean_url or url, variant=variant)
        return

    data = await state.get_data()
    artist = (data.get("artist") or "").strip()
    await state.clear()

    artist_words = set(re.findall(r'[\w]+', artist.lower())) if artist else None
    clean_title, mods = extract_track_modifiers(title_text, ignore_words=artist_words)
    variant = ", ".join(mods) if mods else "original"

    display_name = format_track_display(artist, clean_title)
    await message.answer(
        f"Ищу: <b>{html.escape(display_name)}</b>",
        parse_mode="HTML",
        reply_markup=get_main_reply_keyboard()
    )
    await _execute_download_and_send(
        message=message,
        raw_query=f"{artist} {title_text}".strip(),
        custom_artist=artist,
        custom_title=clean_title,
        variant=variant
    )


@router.message(F.text | F.caption)
async def handle_music_request(message: Message, state: FSMContext):
    user_text = (message.text or message.caption or "").strip()
    if not user_text or user_text.startswith("/"):
        return

    # 1. Ссылка (Spotify, Apple Music, YouTube, SoundCloud и др.) + модификаторы
    clean_url, url_mods, _ = parse_url_and_modifiers(user_text)
    if clean_url:
        # 1a. Альбом или плейлист -> единый движок пагинации 1-10, 11-20...
        if detect_collection_url(clean_url):
            status_msg = await message.reply("Загружаю список треков...")
            try:
                kind, coll_title, tracks = await extract_collection(clean_url)
                owner_id = message.from_user.id if message.from_user else message.chat.id
                sess = TRACKLIST_SESSIONS.create(
                    owner_user_id=owner_id,
                    title=coll_title,
                    kind=kind,
                    raw_query=clean_url,
                    tracks=tracks,
                )
                text, kb = render_tracklist_page(sess, page=0)
                await status_msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
            except Exception as coll_err:
                logger.info("Collection extraction failed for %s: %s", clean_url, coll_err)
                await status_msg.edit_text(
                    f"Не удалось открыть альбом или плейлист: {html.escape(str(coll_err))}",
                    parse_mode="HTML",
                )
            return

        variant = ", ".join(url_mods) if url_mods else "original"
        await _execute_download_and_send(message=message, raw_query=user_text, url=clean_url, variant=variant)
        return

    # 2. Разделение по тире: "Исполнитель — Название" или "Исполнитель 1, Исполнитель 2 -- Название"
    artists_list, parsed_title, raw_artists = parse_multi_artist_query(user_text)
    if parsed_title and raw_artists:
        artist_words = set(re.findall(r'[\w]+', raw_artists.lower()))
        clean_title, text_mods = extract_track_modifiers(parsed_title, ignore_words=artist_words)
        variant = ", ".join(text_mods) if text_mods else "original"
        await _execute_download_and_send(
            message=message,
            raw_query=user_text,
            custom_artist=raw_artists,
            custom_title=clean_title,
            variant=variant
        )
        return

    # 2a. Короткий запрос без разделителей и модификаторов: проверяем точное совпадение по имени исполнителя
    if is_probable_artist_query(user_text):
        try:
            artist_name, artist_tracks = await search_artist_tracks(user_text)
            if artist_name and artist_tracks:
                owner_id = message.from_user.id if message.from_user else message.chat.id
                sess = TRACKLIST_SESSIONS.create(
                    owner_user_id=owner_id,
                    title=artist_name,
                    kind="artist",
                    raw_query=user_text,
                    tracks=artist_tracks,
                )
                text, kb = render_tracklist_page(sess, page=0)
                await message.reply(text, parse_mode="HTML", reply_markup=kb)
                return
        except Exception as art_err:
            logger.debug("Artist lookup skipped for '%s': %s", user_text, art_err)

    # 2b. Текст без дефиса: проверяем модификаторы
    clean_text, text_mods = extract_track_modifiers(user_text)
    variant = ", ".join(text_mods) if text_mods else "original"

    # 3. Текст без тире и не ссылка: запускаем пошаговый поиск
    await state.clear()
    await state.set_state(SearchFSM.waiting_for_artist)
    await state.update_data(quick_artist=clean_text)

    quick_markup = None
    if len(clean_text) <= 40:
        quick_markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=f"Использовать «{clean_text}» как исполнителя", callback_data="search:use_quick_artist")],
                [InlineKeyboardButton(text="Отмена", callback_data="search:cancel")]
            ]
        )

    await message.answer(
        "Шаг 1 из 2: введите имя исполнителя.\n\n"
        "Если исполнителей два или больше, укажите их через запятую:\n"
        "<code>Исполнитель 1, Исполнитель 2</code>\n\n"
        "Можно сразу отправить:\n"
        "<code>Исполнитель — Название</code>",
        parse_mode="HTML",
        reply_markup=quick_markup or get_cancel_reply_keyboard()
    )


def format_download_error(e: Exception, track_info: Optional[ExtractedTrack] = None) -> str:
    """
    Преобразует внутренние ошибки и исключения yt-dlp/сети в понятные,
    лаконичные сообщения для пользователя без технических деталей и дампов.
    """
    err_str = str(e)
    if err_str.startswith("⚠️"):
        err_str = err_str.replace("⚠️ ", "").strip()
    if track_info and track_info.platform == "Spotify":
        for code in (47, 48):
            if err_str.startswith(f"Возникла ошибка {code}."):
                return (
                    f"Возникла ошибка {code}. Трек распознан в Spotify, но подходящий источник аудио не найден. "
                    "Если у вас есть прямая ссылка на ту же запись в YouTube или SoundCloud, пришлите её."
                )
    if err_str.startswith("Возникла ошибка"):
        return err_str

    err_lower = err_str.lower()
    if "drm protected" in err_lower or "is drm protected" in err_lower:
        return "Возникла ошибка 1. Попробуйте другой источник или отправьте название трека текстом."
    if track_info and track_info.platform in ("Yandex Music", "VK Music") and (
        "не найден" in err_lower or "не подошел" in err_lower or "кандидат" in err_lower or "not found" in err_lower
    ):
        return "Возникла ошибка 2. Попробуйте ещё раз или отправьте название трека текстом."
    if any(k in err_lower for k in ("private video", "this video is private", "video is private")):
        return "Возникла ошибка 3. Попробуйте другой трек."
    if any(k in err_lower for k in ("confirm your age", "age-restricted", "age restricted", "content warning", "requires authentication")):
        return "Возникла ошибка 4. Попробуйте другой трек."
    if any(k in err_lower for k in ("not available in your country", "uploader has not made this video available", "geo-restricted", "georestricted", "blocked in your country")):
        return "Возникла ошибка 5. Попробуйте другой источник."
    if isinstance(e, TelegramRetryAfter) or any(k in err_lower for k in ("confirm you're not a bot", "confirm you’re not a bot", "sign in to confirm", "automated queries", "too many requests", "http error 429", "bot-check", "bot check")):
        return "Возникла ошибка 6. Попробуйте ещё раз через некоторое время."
    if any(k in err_lower for k in ("format is not available", "requested format", "no audio stream", "format not available")):
        return "Возникла ошибка 7. Попробуйте другой трек или отправьте название текстом."
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)) or any(k in err_lower for k in ("timed out", "timeout", "timedout", "connection reset", "network is unreachable", "temporary failure in name resolution")):
        return "Возникла ошибка 8. Попробуйте ещё раз."
    if any(k in err_lower for k in ("ffmpeg", "ffprobe", "conversion failed", "postprocessing")):
        return "Возникла ошибка 9. Попробуйте ещё раз."
    if any(k in err_lower for k in ("video unavailable", "this video is unavailable", "has been removed", "deleted", "does not exist")):
        return "Возникла ошибка 10. Попробуйте другой трек."

    return "Возникла ошибка 11. Попробуйте ещё раз."


class DownloadProgressUpdater:
    """
    Потокобезопасный и защищенный от rate-limit (троттлинг 1.2s / 5% дельта)
    обновлятор прогресса загрузки и пост-обработки для Telegram.
    """
    def __init__(self, status_msg: Optional[Message], display_title: str, platform_label: str):
        self.status_msg = status_msg
        self.display_title = display_title
        self.platform_label = platform_label
        try:
            self.loop = asyncio.get_running_loop()
        except RuntimeError:
            self.loop = None
        self.last_pct: int = -1
        self.last_edit_time: float = time.perf_counter()
        self.min_interval: float = 1.2
        self.min_delta: int = 5
        self.stage: str = "downloading"
        self._closed: bool = False
        self._edit_lock = asyncio.Lock()
        self._tasks: set = set()

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_progress(self, stage: str, pct: int):
        if self._closed or not self.status_msg or not self.loop or self.loop.is_closed():
            return
        try:
            self.loop.call_soon_threadsafe(self._schedule_update, stage, pct)
        except Exception:
            pass

    def _schedule_update(self, stage: str, pct: int):
        if self._closed or not self.status_msg:
            return
        now = time.perf_counter()

        if stage == "processing":
            if self.stage != "processing":
                self.stage = "processing"
                if now - self.last_edit_time < 0.8:
                    delay = max(0.1, 0.8 - (now - self.last_edit_time))
                    self._spawn(self._delayed_processing_edit(delay))
                else:
                    self.last_edit_time = now
                    text = f"Обработка аудио: <b>{html.escape(self.display_title)}</b>{self.platform_label}"
                    self._spawn(self._safe_edit(text))
            return

        if stage == "downloading" and self.stage == "downloading":
            clamped_pct = max(0, min(100, pct))
            if clamped_pct == 100 and self.last_pct == 100:
                return
            if clamped_pct != 100:
                if self.last_pct >= 0 and abs(clamped_pct - self.last_pct) < self.min_delta:
                    return
                if (now - self.last_edit_time) < self.min_interval:
                    return

            self.last_pct = clamped_pct
            self.last_edit_time = now
            text = f"Загрузка: <b>{html.escape(self.display_title)}</b>{self.platform_label}\nПрогресс: {clamped_pct}%"
            self._spawn(self._safe_edit(text))

    async def _delayed_processing_edit(self, delay: float):
        await asyncio.sleep(delay)
        if self._closed or self.stage != "processing" or not self.status_msg:
            return
        self.last_edit_time = time.perf_counter()
        text = f"Обработка аудио: <b>{html.escape(self.display_title)}</b>{self.platform_label}"
        await self._safe_edit(text)

    async def _safe_edit(self, text: str):
        if self._closed or not self.status_msg:
            return
        async with self._edit_lock:
            if self._closed or not self.status_msg:
                return
            try:
                await self.status_msg.edit_text(text, parse_mode="HTML")
            except Exception:
                pass

    def close(self):
        self._closed = True
        for t in list(self._tasks):
            if not t.done():
                t.cancel()
        self._tasks.clear()


def _cached_audio_mismatch(cached, variant, expected_duration):
    cached_duration = cached.get("duration") or 0
    cached_modifiers = extract_modifiers(f"{cached.get('title') or ''} {cached.get('artist') or ''}")
    if variant == "original":
        if expected_duration and cached_duration > 0 and abs(cached_duration - expected_duration) > 4:
            return "duration mismatch"
        if cached_modifiers:
            return "unexpected version"
    elif not is_candidate_matching_modifiers(
        extract_modifiers(variant), cached_modifiers | extract_modifiers(cached.get("variant"))
    ):
        return "version mismatch"
    return None


async def _execute_download_and_send(
    message: Message,
    raw_query: str,
    url: Optional[str] = None,
    custom_artist: Optional[str] = None,
    custom_title: Optional[str] = None,
    variant: str = "original",
    requester_user_id: Optional[int] = None,
    custom_album: Optional[str] = None,
    custom_thumbnail_url: Optional[str] = None,
):
    req_id = uuid.uuid4().hex[:6]
    t_req_start = time.perf_counter()
    effective_user_id = requester_user_id if requester_user_id is not None else (message.from_user.id if message.from_user else None)
    user_id = effective_user_id if effective_user_id is not None else "unknown"
    print(
        f"[MUSIC][request_id={req_id}] handler START user={user_id} raw_query='{raw_query[:80]}' is_url={bool(url)} "
        f"artist='{custom_artist}' title='{custom_title}' variant='{variant}'",
        flush=True
    )

    if message.from_user and requester_user_id is None:
        await log_user_activity_async(message.from_user.id, message.from_user.username, message.from_user.full_name)
        _track_bg_task(sync_persistent_user_async(user_id=message.from_user.id, chat_id=message.chat.id))

    if url:
        cache_key = url
    elif custom_artist and custom_title:
        cache_key = f"{custom_artist} - {custom_title}".lower()
    else:
        cache_key = raw_query.lower()

    downloaded_audio = None
    track_info = None
    stage = "metadata"
    t_cleanup = 0.0
    status_msg = None
    progress_updater = None
    sf_key = None
    sf_is_leader = False
    try:
        t_m0 = time.perf_counter()
        if url:
            status_msg = await message.reply("Проверяю ссылку...")
            print(f"[MUSIC][request_id={req_id}] resolve_track_url START url='{url}'", flush=True)
            track_info = await asyncio.wait_for(resolve_track_url(url), timeout=10.0)
            # Определение варианта для URL-входов:
            # Приоритет:
            # 1. Явные пользовательские модификаторы (url_mods / variant != "original")
            # 2. Канонический вариант из названия трека (Spotify, Apple Music и др.)
            # 3. "original"
            if variant == "original" and track_info and track_info.title:
                _, title_mods = extract_track_modifiers(track_info.title)
                if title_mods:
                    if "super slowed" in title_mods:
                        variant = "super slowed"
                    elif "super slow" in title_mods:
                        variant = "super slow"
                    elif "ultra slowed" in title_mods:
                        variant = "ultra slowed"
                    else:
                        variant = ", ".join(title_mods)
                    print(f"[MUSIC][request_id={req_id}] Variant detected from canonical title: variant='{variant}' (title='{track_info.title}')", flush=True)
        elif custom_artist and custom_title:
            disp_name = format_track_display(custom_artist, custom_title)
            status_msg = await message.reply(
                f"Ищу: <b>{html.escape(disp_name)}</b>",
                parse_mode="HTML"
            )
            combined_q = f"{custom_artist} {custom_title}"
            canonical = None
            if variant == "original" and not has_track_modifiers(combined_q):
                canonical = await resolve_canonical_track_info_async(combined_q)

            if canonical and variant == "original":
                eff_artist = canonical.artist or custom_artist
                eff_title = canonical.title or custom_title
                custom_artist = eff_artist
                custom_title = eff_title
                track_info = ExtractedTrack(
                    platform=canonical.platform,
                    target=f"ytsearch5:{eff_artist} {eff_title}",
                    is_search=True,
                    title=eff_title,
                    artist=eff_artist,
                    thumbnail_url=canonical.thumbnail_url,
                    duration=canonical.duration
                )
            else:
                target_q = f"{custom_artist} {custom_title}"
                if variant != "original":
                    target_q = f"{custom_artist} {custom_title} {variant}"
                track_info = ExtractedTrack(
                    platform="TextSearch",
                    target=f"ytsearch6:{target_q}" if variant != "original" else f"ytsearch5:{target_q}",
                    is_search=True,
                    title=custom_title,
                    artist=custom_artist,
                    thumbnail_url=None,
                    duration=None
                )
        else:
            status_msg = await message.reply(
                f"Ищу: <b>{html.escape(raw_query)}</b>",
                parse_mode="HTML"
            )
            print(f"[MUSIC][request_id={req_id}] resolve_text_to_track_info START query='{raw_query}'", flush=True)
            track_info = await asyncio.wait_for(resolve_text_to_track_info(raw_query), timeout=10.0)

        if not track_info:
            raise ValueError("Возникла ошибка 12. Проверьте название трека и попробуйте ещё раз.")

        t_metadata = time.perf_counter() - t_m0
        print(f"[MUSIC][request_id={req_id}] metadata SUCCESS in {t_metadata*1000:.1f}ms platform='{track_info.platform}' target='{track_info.target}' duration={track_info.duration}s", flush=True)

        source_key, source_type, source_id = build_source_key(url or track_info.target)
        is_direct_media = bool(url and any(d in url.lower() for d in ("youtube.com", "youtu.be", "music.youtube.com", "soundcloud.com", "bandcamp.com", "tiktok.com")))
        has_canonical_dur = bool(track_info.duration and track_info.duration > 35)
        is_apple_music = track_info.platform in ("Apple Music", "Spotify", "Canonical/Deezer", "Canonical/iTunes", "Yandex Music", "VK Music")
        is_text_input = not url
        expected_cache_duration = track_info.duration if has_canonical_dur and not is_direct_media else None

        # ⚡ Шаг 0: Проверка в двух-уровневом кэше L1 (RAM) / L2 (SQLite) с проверкой точности хронометража и изоляцией вариантов
        stage = "cache"
        t_c0 = time.perf_counter()
        local_keys = [cache_key]
        if source_type != "youtube" and track_info.artist and track_info.title:
            alias = f"{track_info.artist} - {track_info.title}".lower()
            if normalize_cache_key(alias) != normalize_cache_key(cache_key):
                local_keys.append(alias)
        cached = None
        for key in local_keys:
            candidate = await get_cached_track_async(key, variant=variant)
            if not candidate:
                continue
            mismatch = _cached_audio_mismatch(candidate, variant, expected_cache_duration)
            if mismatch:
                logger.info("[MUSIC][request_id=%s] Local cache invalid: %s", req_id, mismatch)
                await delete_cached_track_async(key, variant=variant)
                continue
            cached = candidate
            break

        # A valid local hit needs no Cloudflare D1 round trip.
        if not cached and source_type == "youtube" and variant == "original":
            cached_persistent = await get_persistent_track_async(source_key)
            if cached_persistent and is_valid_telegram_file_id(cached_persistent.telegram_file_id):
                is_match, cached_hash, current_hash = check_metadata_match(
                    cached_persistent,
                    artist=track_info.artist,
                    title=track_info.title,
                    album=getattr(track_info, "album", None),
                    duration=track_info.duration
                )
                if is_match:
                    candidate = {
                        "file_id": cached_persistent.telegram_file_id,
                        "title": cached_persistent.title,
                        "artist": cached_persistent.artist,
                        "duration": cached_persistent.duration,
                        "variant": "original"
                    }
                    if not _cached_audio_mismatch(candidate, variant, expected_cache_duration):
                        cached = candidate
                        print(f"[MUSIC][request_id={req_id}] Persistent cache HIT: {source_key}", flush=True)
                else:
                    print(
                        f"[MUSIC][request_id={req_id}] Persistent cache metadata mismatch for {source_key}: "
                        f"cached_hash={cached_hash} current_hash={current_hash}. Cache MISS.",
                        flush=True
                    )
        t_cache = time.perf_counter() - t_c0

        if cached:
            cached_dur = cached.get("duration") or 0
            print(f"[MUSIC][request_id={req_id}] cache lookup HIT in {t_cache*1000:.2f}ms (duration={cached_dur}s)", flush=True)
            stage = "telegram_upload"
            t_u0 = time.perf_counter()
            owner_id = effective_user_id
            c_title = cached.get("title") or (track_info.title or custom_title or "Unknown Track")
            c_artist = cached.get("artist") or (track_info.artist or custom_artist or "Unknown Artist")
            lyr_key = register_lyrics_target(c_artist, c_title, cached_dur)
            try:
                await message.answer_audio(
                    audio=cached["file_id"],
                    title=c_title,
                    performer=c_artist,
                    duration=cached_dur,
                    reply_markup=get_audio_edit_keyboard(owner_id, lyrics_key=lyr_key)
                )
            except TelegramAPIError as cache_err:
                if not is_unusable_file_id_error(cache_err):
                    raise
                logger.info("[MUSIC][request_id=%s] Cached Telegram file_id is no longer usable", req_id)
                await invalidate_cached_file_id_async(cached["file_id"])
                if source_type == "youtube":
                    await invalidate_persistent_track_async(source_key, cached["file_id"])
            else:
                t_telegram = time.perf_counter() - t_u0
                if status_msg:
                    try:
                        await status_msg.delete()
                    except TelegramAPIError:
                        pass
                if effective_user_id:
                    await save_user_history_async(effective_user_id, cached["file_id"], c_title, c_artist, cached_dur)
                    await increment_user_download_async(effective_user_id)
                t_total_cache = time.perf_counter() - t_req_start
                print(
                    f"[PERF][request_id={req_id}] cache_lookup={t_cache:.3f}s telegram_upload={t_telegram:.3f}s TOTAL={t_total_cache:.3f}s (CACHE_HIT)",
                    flush=True
                )
                return

        # Single-Flight дедупликация: если идентичный трек уже скачивается, ждём его file_id
        sf_key = (normalize_cache_key(cache_key), variant, "m4a", DEFAULT_AUDIO_BITRATE)
        sf_is_leader, sf_fut = await SINGLE_FLIGHT.acquire(sf_key)
        if not sf_is_leader:
            try:
                shared_res = await sf_fut
            except Exception:
                shared_res = None
            if shared_res and shared_res.get("file_id"):
                owner_id = effective_user_id
                s_title = shared_res.get("title") or (track_info.title or "Unknown Track")
                s_artist = shared_res.get("artist") or (track_info.artist or "Unknown Artist")
                s_dur = int(shared_res.get("duration") or 0)
                lyr_key = register_lyrics_target(s_artist, s_title, s_dur)
                await message.answer_audio(
                    audio=shared_res["file_id"],
                    title=s_title,
                    performer=s_artist,
                    duration=s_dur,
                    reply_markup=get_audio_edit_keyboard(owner_id, lyrics_key=lyr_key),
                )
                if status_msg:
                    try:
                        await status_msg.delete()
                    except TelegramAPIError:
                        pass
                if effective_user_id:
                    await save_user_history_async(effective_user_id, shared_res["file_id"], s_title, s_artist, s_dur)
                    await increment_user_download_async(effective_user_id)
                return
            # Если лидер не смог отдать file_id, становимся лидером сами
            sf_is_leader, sf_fut = await SINGLE_FLIGHT.acquire(sf_key)

        display_title = format_track_display(track_info.artist, track_info.title)
        platform_label = f"\nПлатформа: <b>{track_info.platform}</b>" if track_info.platform and "Search" not in track_info.platform else ""
        if status_msg:
            await status_msg.edit_text(
                f"Загрузка: <b>{html.escape(display_title)}</b>{platform_label}",
                parse_mode="HTML"
            )

        progress_updater = DownloadProgressUpdater(status_msg, display_title, platform_label)
        stage = "download"

        print(f"[MUSIC][request_id={req_id}] download_track START target='{track_info.target}' is_apple_music={is_apple_music} is_text_input={is_text_input}", flush=True)
        try:
            async with DOWNLOAD_SEMAPHORE:
                async with ChatActionSender.upload_voice(bot=message.bot, chat_id=message.chat.id):
                    downloaded_audio = await download_track(
                        query_or_url=track_info.target,
                        custom_title=track_info.title,
                        custom_artist=track_info.artist,
                        thumbnail_url=custom_thumbnail_url or track_info.thumbnail_url,
                        expected_duration=track_info.duration,
                        request_id=req_id,
                        is_apple_music=is_apple_music,
                        is_text_input=is_text_input,
                        requested_variant=variant,
                        custom_album=custom_album or getattr(track_info, "album", None),
                        progress_callback=progress_updater.on_progress
                    )
        except Exception as dl_err:
            is_direct_url = bool(url and any(d in url.lower() for d in ("youtube.com", "youtu.be", "soundcloud.com")))
            if is_direct_url or is_text_input or not url or (track_info and track_info.is_search):
                # Invariant: EXACT MEDIA FAILURE != SEARCH FAILURE
                # Если прямая ссылка или поисковый запрос уже завершились ошибкой, не делаем вторичный дублирующий поиск
                logger.error("Download failed for %s: %s", (url or (track_info.target if track_info else raw_query)), dl_err)
                raise dl_err

            fallback_query = None
            clean_artist = re.sub(r'[/\\_]+', ' ', track_info.artist or '').strip()
            clean_title = re.sub(r'[/\\_]+', ' ', track_info.title or '').strip()
            clean_title = re.sub(
                r'\s*[\(\[](?:Official\s*(?:Music\s*)?Video|Official\s*Audio|Lyric\s*Video|Video|HQ|HD|Visualizer)[^\)\]]*[\)\]]',
                '',
                clean_title,
                flags=re.IGNORECASE
            ).strip()

            if clean_artist and clean_title and clean_artist.lower() not in clean_title.lower():
                fallback_query = f"{clean_artist} - {clean_title}"
            elif clean_title:
                fallback_query = clean_title
            elif clean_artist:
                fallback_query = clean_artist

            if fallback_query:
                print(f"[MUSIC][request_id={req_id}] Прямая ссылка не отдала аудио ({dl_err}), скачиваем через поиск: '{fallback_query}'", flush=True)
                async with DOWNLOAD_SEMAPHORE:
                    async with ChatActionSender.upload_voice(bot=message.bot, chat_id=message.chat.id):
                        downloaded_audio = await download_track(
                            query_or_url=f"ytsearch5:{fallback_query}",
                            custom_title=track_info.title,
                            custom_artist=track_info.artist,
                            thumbnail_url=custom_thumbnail_url or track_info.thumbnail_url,
                            expected_duration=track_info.duration,
                            request_id=f"{req_id}_fb",
                            is_apple_music=is_apple_music,
                            is_text_input=is_text_input,
                            requested_variant=variant,
                            custom_album=custom_album or getattr(track_info, "album", None),
                            progress_callback=progress_updater.on_progress
                        )
            else:
                raise dl_err

        if progress_updater:
            progress_updater.close()

        print(f"[MUSIC][request_id={req_id}] download_track SUCCESS title='{downloaded_audio.title}' duration={downloaded_audio.duration}s size={downloaded_audio.filesize} bytes", flush=True)

        if downloaded_audio.filesize > MAX_FILE_SIZE_BYTES:
            await status_msg.edit_text("Возникла ошибка 13. Получившийся файл слишком большой для отправки.")
            return

        # Финальный барьер перед отправкой в Telegram: аутентичность и хронометраж студийного оригинала или канонической версии
        if not is_direct_media:
            if variant == "original" and has_canonical_dur:
                actual_final_dur = downloaded_audio.duration or 0
                final_diff = abs(actual_final_dur - track_info.duration)
                max_final_diff = max(4, min(7, int(track_info.duration * 0.02)))
                if final_diff > max_final_diff:
                    print(f"[MUSIC][request_id={req_id}] FINAL VALIDATION FAILED: final_diff={final_diff}s > {max_final_diff}s (got {actual_final_dur}s vs canonical {track_info.duration}s for студийного оригинала). Refusing to send to Telegram.", flush=True)
                    await status_msg.edit_text("Возникла ошибка 14. Точная версия трека не найдена.")
                    downloaded_audio.cleanup()
                    return
            elif variant != "original":
                target_mods = extract_modifiers(variant)
                # Финальная проверка подлинности найденного варианта:
                # В первую очередь используем source_modifiers и source_title из DownloadedAudio,
                # так как downloaded_audio.title может быть намеренно нормализован через custom_title.
                cand_mods = set(downloaded_audio.source_modifiers or set())
                if not cand_mods and downloaded_audio.source_title:
                    ignore_artist = set(re.findall(r'[\w]+', (downloaded_audio.artist or '').lower()))
                    cand_mods = extract_modifiers(downloaded_audio.source_title, ignore_words=ignore_artist)
                if not cand_mods:
                    file_text = f"{downloaded_audio.title} {downloaded_audio.artist}".lower()
                    ignore_artist = set(re.findall(r'[\w]+', (downloaded_audio.artist or '').lower()))
                    cand_mods = extract_modifiers(file_text, ignore_words=ignore_artist)

                if not is_candidate_matching_modifiers(target_mods, cand_mods):
                    print(f"[MUSIC][request_id={req_id}] FINAL VALIDATION FAILED: downloaded audio '{downloaded_audio.title}' (source: '{downloaded_audio.source_title}') lacks requested variant '{variant}' (got mods: {cand_mods}, target: {target_mods}). Refusing to send to Telegram.", flush=True)
                    await status_msg.edit_text("Возникла ошибка 15. Запрошенная версия трека не найдена.")
                    downloaded_audio.cleanup()
                    return

        await status_msg.edit_text("Отправляю трек...")

        audio_file = FSInputFile(downloaded_audio.file_path)
        thumb_path = downloaded_audio.thumbnail_path
        thumb_file = (
            FSInputFile(thumb_path)
            if (thumb_path and thumb_path.exists() and thumb_path.is_file() and thumb_path.stat().st_size > 0)
            else None
        )

        owner_id = effective_user_id
        lyr_key = register_lyrics_target(downloaded_audio.artist, downloaded_audio.title, downloaded_audio.duration)
        stage = "telegram_upload"
        t_u0 = time.perf_counter()
        print(f"[MUSIC][request_id={req_id}] send_audio START", flush=True)
        log_memory_stage("before Telegram upload", req_id=req_id, source=source_type, file_path=downloaded_audio.file_path)
        try:
            sent_msg = await message.answer_audio(
                audio=audio_file,
                title=downloaded_audio.title,
                performer=downloaded_audio.artist,
                duration=downloaded_audio.duration,
                thumbnail=thumb_file,
                reply_markup=get_audio_edit_keyboard(owner_id, lyrics_key=lyr_key)
            )
        except Exception as send_err:
            if thumb_file:
                print(f"[MUSIC][request_id={req_id}] send_audio with thumbnail failed ({send_err}), retrying without thumbnail...", flush=True)
                sent_msg = await message.answer_audio(
                    audio=audio_file,
                    title=downloaded_audio.title,
                    performer=downloaded_audio.artist,
                    duration=downloaded_audio.duration,
                    thumbnail=None,
                    reply_markup=get_audio_edit_keyboard(owner_id, lyrics_key=lyr_key)
                )
            else:
                raise
        log_memory_stage("after Telegram upload", req_id=req_id, source=source_type, file_path=downloaded_audio.file_path)
        t_telegram = time.perf_counter() - t_u0
        print(f"[MUSIC][request_id={req_id}] send_audio SUCCESS in {t_telegram:.2f}s", flush=True)

        # Сохраняем в кэш одной транзакцией для мгновенной отдачи будущим запросам с учетом варианта
        if sent_msg.audio and sent_msg.audio.file_id:
            if sf_is_leader and sf_key is not None:
                SINGLE_FLIGHT.complete(sf_key, {
                    "file_id": sent_msg.audio.file_id,
                    "title": downloaded_audio.title,
                    "artist": downloaded_audio.artist,
                    "duration": downloaded_audio.duration,
                })
                sf_is_leader = False
            cache_entries = [
                (
                    cache_key,
                    sent_msg.audio.file_id,
                    downloaded_audio.title,
                    downloaded_audio.artist,
                    downloaded_audio.duration,
                    variant,
                )
            ]
            if downloaded_audio.artist and downloaded_audio.title:
                cache_entries.append((
                    f"{downloaded_audio.artist} - {downloaded_audio.title}",
                    sent_msg.audio.file_id,
                    downloaded_audio.title,
                    downloaded_audio.artist,
                    downloaded_audio.duration,
                    variant,
                ))
            await save_cached_tracks_batch_async(cache_entries)
            if effective_user_id:
                await save_user_history_async(
                    effective_user_id,
                    sent_msg.audio.file_id,
                    downloaded_audio.title,
                    downloaded_audio.artist,
                    downloaded_audio.duration,
                )
            if source_type == "youtube" and variant == "original":
                _track_bg_task(
                    save_persistent_track_async(
                        source_key=source_key,
                        source_type=source_type,
                        source_id=source_id,
                        artist=downloaded_audio.artist or track_info.artist or "Unknown Artist",
                        title=downloaded_audio.title or track_info.title or "Unknown Track",
                        album=downloaded_audio.album or getattr(track_info, "album", None),
                        duration=downloaded_audio.duration or track_info.duration or 0,
                        telegram_file_id=sent_msg.audio.file_id
                    )
                )
            print(f"[MUSIC][request_id={req_id}] cache save SUCCESS", flush=True)

        if effective_user_id:
            await increment_user_download_async(effective_user_id)
        await FAILURE_ALERT_TRACKER.record_success(message.bot)

        t_total = time.perf_counter() - t_req_start
        perf = downloaded_audio.perf_timings or {}
        print(
            f"[PERF][request_id={req_id}] ===== PRODUCTION TIMING SUMMARY =====\n"
            f"[PERF][request_id={req_id}] cache_lookup={t_cache:.3f}s\n"
            f"[PERF][request_id={req_id}] metadata={t_metadata:.3f}s\n"
            f"[PERF][request_id={req_id}] search={perf.get('search', 0.0):.3f}s\n"
            f"[PERF][request_id={req_id}] candidate_selection={perf.get('candidate_selection', 0.0):.3f}s\n"
            f"[PERF][request_id={req_id}] download={perf.get('download', 0.0):.3f}s\n"
            f"[PERF][request_id={req_id}] ffmpeg={perf.get('ffmpeg', 0.0):.3f}s\n"
            f"[PERF][request_id={req_id}] metadata_write={perf.get('tags', 0.0):.3f}s\n"
            f"[PERF][request_id={req_id}] telegram_upload={t_telegram:.3f}s\n"
            f"[PERF][request_id={req_id}] TOTAL={t_total:.3f}s\n"
            f"[PERF][request_id={req_id}] ======================================",
            flush=True
        )
        print(f"[MUSIC][request_id={req_id}] handler END total={t_total:.2f}s", flush=True)

        try:
            await status_msg.delete()
        except Exception:
            pass

    except UnsupportedUrlError as e:
        logger.info("[MUSIC][request_id=%s] UnsupportedUrlError: %s", req_id, e)
        user_friendly = str(e)
        try:
            if status_msg:
                await status_msg.edit_text(user_friendly, parse_mode="HTML")
            else:
                await message.reply(user_friendly, parse_mode="HTML")
        except Exception:
            try:
                await message.reply(user_friendly, parse_mode="HTML")
            except Exception:
                pass

    except Exception as e:
        if sf_is_leader and sf_key is not None:
            SINGLE_FLIGHT.fail(sf_key, e)
            sf_is_leader = False
        if stage in ("download", "telegram_upload"):
            await FAILURE_ALERT_TRACKER.record_failure(message.bot, e, context=f"{stage}:{req_id}")
        logger.exception("[MUSIC][request_id=%s] Ошибка обработки stage=%s", req_id, stage)
        user_friendly = format_download_error(e, track_info)
        if user_friendly.startswith("Возникла ошибка 8."):
            timeout_hint = {
                "metadata": "Не удалось вовремя получить сведения о треке.",
                "cache": "Не удалось вовремя проверить кэш трека.",
                "download": "Загрузка аудио не завершилась вовремя.",
                "telegram_upload": "Telegram не подтвердил отправку вовремя.",
            }[stage]
            user_friendly = f"Возникла ошибка 8. {timeout_hint} Попробуйте ещё раз. Код запроса: {req_id}."

        try:
            if status_msg:
                await status_msg.edit_text(user_friendly, parse_mode="HTML")
            else:
                await message.reply(user_friendly, parse_mode="HTML")
        except Exception:
            try:
                await message.reply(user_friendly, parse_mode="HTML")
            except Exception:
                pass
    finally:
        if sf_is_leader and sf_key is not None:
            SINGLE_FLIGHT.cancel(sf_key)
        if progress_updater:
            progress_updater.close()
        if downloaded_audio:
            t_cl0 = time.perf_counter()
            downloaded_audio.cleanup()
            t_cleanup = time.perf_counter() - t_cl0
            print(f"[MUSIC][request_id={req_id}] cleanup={t_cleanup:.4f}s", flush=True)
