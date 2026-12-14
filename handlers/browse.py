"""
Handlers for:
- Unified Tracklist Pagination (1-10, 11-20...) for Artist Top Tracks, Albums, and Playlists
- Fair Sequential Batch Download (LOW_PRIORITY, 1 per user, stop button, cache-first)
- LRCLIB Lyrics button callback ('lyr:<key>')
- Personal History (/history + instant file_id resend)
"""
import asyncio
import html
import logging
import uuid
from typing import Dict, List, Optional

from aiogram import Router, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
from services.database import (
    delete_user_history_by_file_id_async,
    get_cached_track_async,
    get_user_history_async,
    get_user_history_item_async,
    increment_user_download_async,
    invalidate_cached_file_id_async,
    save_cached_tracks_batch_async,
    save_user_history_async,
)
from services.changelog import get_whatsnew_text
from services.downloader import DOWNLOAD_SCHEDULER, download_track
from services.identity import format_track_display
from services.lyrics import (
    fetch_lyrics_async,
    register_lyrics_target,
    resolve_lyrics_target,
    split_lyrics_chunks,
)
from services.scheduler import FAILURE_ALERT_TRACKER, LOW_PRIORITY
from services.tracklist import (
    TRACKLIST_SESSIONS,
    TrackEntry,
    TracklistSession,
    render_tracklist_page,
)
from handlers.inline import is_unusable_file_id_error
from handlers.tag_editor import get_audio_edit_keyboard

logger = logging.getLogger(__name__)
router = Router(name="browse_router")

# Реестр активных пакетных загрузок: максимум 1 на пользователя
_ACTIVE_USER_BATCHES: Dict[int, asyncio.Task] = {}
_BATCH_TASKS_BY_ID: Dict[str, Dict] = {}
BATCH_INTER_TRACK_DELAY = 1.5


def _is_session_owner(session: TracklistSession, user_id: Optional[int]) -> bool:
    if session.owner_user_id is None or user_id is None:
        return True
    return session.owner_user_id == user_id


def _get_stop_keyboard(batch_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="⏹ Остановить", callback_data=f"tl:stop:{batch_id}")
        ]]
    )


# ============================================================================
# 1. TRACKLIST CALLBACKS (Pagination, Pick Track, Switch to Track Search, Batch)
# ============================================================================

@router.callback_query(F.data == "tl:noop")
async def cb_tracklist_noop(callback: CallbackQuery):
    await callback.answer()


@router.callback_query(F.data.startswith("tl:n:"))
async def cb_tracklist_navigate(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer()
        return
    sid, page_str = parts[2], parts[3]
    session = TRACKLIST_SESSIONS.get(sid)
    if not session:
        await callback.answer("Список устарел. Повторите поиск.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_session_owner(session, user_id):
        await callback.answer("Этот список открыл другой пользователь.", show_alert=True)
        return

    try:
        page = int(page_str)
    except ValueError:
        page = 0

    text, kb = render_tracklist_page(session, page=page)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramAPIError:
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("tl:p:"))
async def cb_tracklist_pick_track(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer()
        return
    sid, idx_str = parts[2], parts[3]
    session = TRACKLIST_SESSIONS.get(sid)
    if not session:
        await callback.answer("Список устарел. Повторите поиск.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_session_owner(session, user_id):
        await callback.answer("Этот список открыл другой пользователь.", show_alert=True)
        return

    try:
        idx = int(idx_str)
        track = session.tracks[idx]
    except (ValueError, IndexError):
        await callback.answer("Трек не найден.", show_alert=True)
        return

    await callback.answer("Запускаю загрузку...")
    from handlers.music import _execute_download_and_send

    is_url = track.source_url_or_query.startswith(("http://", "https://"))
    if is_url:
        await _execute_download_and_send(
            message=callback.message,
            raw_query=f"{track.artist} - {track.title}".strip(" -"),
            url=track.source_url_or_query,
            custom_artist=track.artist or None,
            custom_title=track.title or None,
            variant="original",
            requester_user_id=user_id,
        )
    else:
        await _execute_download_and_send(
            message=callback.message,
            raw_query=f"{track.artist} - {track.title}".strip(" -"),
            custom_artist=track.artist or None,
            custom_title=track.title or None,
            variant="original",
            requester_user_id=user_id,
        )


@router.callback_query(F.data.startswith("tl:t:"))
async def cb_tracklist_search_as_track(callback: CallbackQuery):
    """Переключает поиск по автору на обычный поиск трека по исходному тексту."""
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    sid = parts[2]
    session = TRACKLIST_SESSIONS.get(sid)
    if not session:
        await callback.answer("Список устарел. Отправьте запрос заново.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_session_owner(session, user_id):
        await callback.answer("Этот список открыл другой пользователь.", show_alert=True)
        return

    await callback.answer("Ищу как название трека...")
    from handlers.music import _execute_download_and_send

    await _execute_download_and_send(
        message=callback.message,
        raw_query=session.raw_query,
        variant="original",
        requester_user_id=user_id,
    )


# ============================================================================
# 2. FAIR SEQUENTIAL BATCH DOWNLOAD (LOW PRIORITY, 1 PER USER, CANCELLABLE)
# ============================================================================

async def _run_batch_download(
    batch_id: str,
    user_id: int,
    message: Message,
    collection_title: str,
    tracks: List[TrackEntry],
) -> None:
    total = len(tracks)
    sent_ok = 0
    failed_count = 0
    stopped = False

    status_msg = await message.answer(
        f"📥 Загрузка «<b>{html.escape(collection_title)}</b>»: 0 / {total}...",
        parse_mode="HTML",
        reply_markup=_get_stop_keyboard(batch_id),
    )

    try:
        for i, tr in enumerate(tracks, 1):
            try:
                await status_msg.edit_text(
                    f"📥 Загрузка «<b>{html.escape(collection_title)}</b>»: {i} / {total}\n"
                    f"<i>{html.escape(format_track_display(tr.artist, tr.title))}</i>",
                    parse_mode="HTML",
                    reply_markup=_get_stop_keyboard(batch_id),
                )
            except TelegramAPIError:
                pass

            cache_key = (
                tr.source_url_or_query
                if tr.source_url_or_query.startswith(("http://", "https://"))
                else f"{tr.artist} - {tr.title}".strip(" -")
            )
            downloaded = None
            try:
                # 1. Сначала проверяем L1/L2 кэш (мгновенная отправка БЕЗ занятия слота планировщика)
                cached = await get_cached_track_async(cache_key, variant="original")
                if not cached and tr.artist and tr.title:
                    cached = await get_cached_track_async(f"{tr.artist} - {tr.title}", variant="original")

                sent_from_cache = False
                if cached and cached.get("file_id"):
                    c_title = cached.get("title") or tr.title
                    c_artist = cached.get("artist") or tr.artist or "Unknown Artist"
                    c_dur = int(cached.get("duration") or tr.duration or 0)
                    lyr_key = register_lyrics_target(c_artist, c_title, c_dur)
                    try:
                        await message.answer_audio(
                            audio=cached["file_id"],
                            title=c_title,
                            performer=c_artist,
                            duration=c_dur,
                            reply_markup=get_audio_edit_keyboard(user_id, lyrics_key=lyr_key),
                        )
                        await save_user_history_async(user_id, cached["file_id"], c_title, c_artist, c_dur)
                        await increment_user_download_async(user_id)
                        sent_ok += 1
                        sent_from_cache = True
                    except TelegramAPIError as cache_err:
                        if is_unusable_file_id_error(cache_err):
                            await invalidate_cached_file_id_async(cached["file_id"])
                        else:
                            raise

                if not sent_from_cache:
                    # 2. Запрашиваем слот у планировщика с LOW_PRIORITY (1)
                    target = (
                        tr.source_url_or_query
                        if tr.source_url_or_query.startswith(("http://", "https://"))
                        else f"ytsearch5:{tr.artist} - {tr.title}".strip(" -")
                    )
                    req_id = f"bat_{batch_id}_{i}"
                    async with DOWNLOAD_SCHEDULER.slot(priority=LOW_PRIORITY):
                        downloaded = await download_track(
                            query_or_url=target,
                            custom_title=tr.title or None,
                            custom_artist=tr.artist or None,
                            expected_duration=tr.duration or None,
                            request_id=req_id,
                            is_text_input=not target.startswith(("http://", "https://")),
                        )

                    audio_file = FSInputFile(downloaded.file_path)
                    thumb_file = (
                        FSInputFile(downloaded.thumbnail_path)
                        if downloaded.thumbnail_path and downloaded.thumbnail_path.exists()
                        else None
                    )
                    lyr_key = register_lyrics_target(downloaded.artist, downloaded.title, downloaded.duration)
                    sent_msg = await message.answer_audio(
                        audio=audio_file,
                        title=downloaded.title,
                        performer=downloaded.artist,
                        duration=downloaded.duration,
                        thumbnail=thumb_file,
                        reply_markup=get_audio_edit_keyboard(user_id, lyrics_key=lyr_key),
                    )
                    if sent_msg and sent_msg.audio and sent_msg.audio.file_id:
                        fid = sent_msg.audio.file_id
                        entries = [(cache_key, fid, downloaded.title, downloaded.artist, downloaded.duration, "original")]
                        if downloaded.artist and downloaded.title:
                            entries.append((f"{downloaded.artist} - {downloaded.title}", fid, downloaded.title, downloaded.artist, downloaded.duration, "original"))
                        await save_cached_tracks_batch_async(entries)
                        await save_user_history_async(user_id, fid, downloaded.title, downloaded.artist, downloaded.duration)
                    await increment_user_download_async(user_id)
                    await FAILURE_ALERT_TRACKER.record_success(message.bot)
                    sent_ok += 1

            except asyncio.CancelledError:
                stopped = True
                raise
            except Exception as track_err:
                failed_count += 1
                logger.warning("[BATCH %s] Трек %d/%d не скачался (%s - %s): %s", batch_id, i, total, tr.artist, tr.title, track_err)
                await FAILURE_ALERT_TRACKER.record_failure(message.bot, track_err, context=f"batch:{tr.artist}-{tr.title}")
            finally:
                # Немедленно удаляем временные файлы после каждого трека (Render 512MB / эфемерный диск)
                if downloaded is not None:
                    downloaded.cleanup()

            # Пауза между треками: защита от FloodWait + окно для HIGH-priority запросов
            if i < total and BATCH_INTER_TRACK_DELAY > 0:
                await asyncio.sleep(BATCH_INTER_TRACK_DELAY)

    except asyncio.CancelledError:
        stopped = True
    finally:
        _ACTIVE_USER_BATCHES.pop(user_id, None)
        _BATCH_TASKS_BY_ID.pop(batch_id, None)

        if stopped:
            summary = f"⏹ Загрузка «<b>{html.escape(collection_title)}</b>» остановлена.\nСкачано: <b>{sent_ok}/{total}</b>"
        else:
            summary = f"✅ Загрузка «<b>{html.escape(collection_title)}</b>» завершена.\nСкачано: <b>{sent_ok}/{total}</b>"
        if failed_count > 0:
            summary += f", не найдено: <b>{failed_count}</b>"
        try:
            await status_msg.edit_text(summary, parse_mode="HTML", reply_markup=None)
        except Exception:
            pass


async def _start_batch_for_user(
    callback: CallbackQuery,
    session: TracklistSession,
    tracks: List[TrackEntry],
) -> None:
    user_id = callback.from_user.id if callback.from_user else callback.message.chat.id
    existing = _ACTIVE_USER_BATCHES.get(user_id)
    if existing is not None and not existing.done():
        await callback.answer(
            "У вас уже идёт пакетная загрузка. Дождитесь окончания или нажмите «Остановить».",
            show_alert=True,
        )
        return

    if not tracks:
        await callback.answer("Нет треков для загрузки.", show_alert=True)
        return

    batch_id = uuid.uuid4().hex[:8]
    await callback.answer(f"Начинаю загрузку {len(tracks)} треков...")

    task = asyncio.create_task(
        _run_batch_download(
            batch_id=batch_id,
            user_id=user_id,
            message=callback.message,
            collection_title=session.title,
            tracks=tracks,
        )
    )
    _ACTIVE_USER_BATCHES[user_id] = task
    _BATCH_TASKS_BY_ID[batch_id] = {"task": task, "owner_id": user_id}


@router.callback_query(F.data.startswith("tl:bp:"))
async def cb_batch_page(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer()
        return
    sid, page_str = parts[2], parts[3]
    session = TRACKLIST_SESSIONS.get(sid)
    if not session:
        await callback.answer("Список устарел. Отправьте ссылку заново.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_session_owner(session, user_id):
        await callback.answer("Этот список открыл другой пользователь.", show_alert=True)
        return

    try:
        page = max(0, int(page_str))
    except ValueError:
        page = 0
    page_tracks = session.tracks[page * 10:(page + 1) * 10]
    await _start_batch_for_user(callback, session, page_tracks)


@router.callback_query(F.data.startswith("tl:ba:"))
async def cb_batch_all(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    sid = parts[2]
    session = TRACKLIST_SESSIONS.get(sid)
    if not session:
        await callback.answer("Список устарел. Отправьте ссылку заново.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    if not _is_session_owner(session, user_id):
        await callback.answer("Этот список открыл другой пользователь.", show_alert=True)
        return

    tracks = session.tracks[:config.MAX_BATCH_TRACKS]
    await _start_batch_for_user(callback, session, tracks)


@router.callback_query(F.data.startswith("tl:stop:"))
async def cb_batch_stop(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    batch_id = parts[2]
    info = _BATCH_TASKS_BY_ID.get(batch_id)
    if not info:
        await callback.answer("Загрузка уже завершена.")
        return
    user_id = callback.from_user.id if callback.from_user else None
    if user_id and info.get("owner_id") and user_id != info["owner_id"]:
        await callback.answer("Остановить загрузку может только её автор.", show_alert=True)
        return

    task: asyncio.Task = info["task"]
    if not task.done():
        task.cancel()
    await callback.answer("Останавливаю загрузку...")


# ============================================================================
# 3. LYRICS CALLBACK (LRCLIB)
# ============================================================================

@router.callback_query(F.data.startswith("lyr:"))
async def cb_lyrics(callback: CallbackQuery):
    lyrics_key = callback.data.split(":", 1)[1].strip()
    target = resolve_lyrics_target(lyrics_key)
    if not target:
        # Fallback: пробуем взять метаданные прямо из аудио-сообщения, если кэш очистился после рестарта
        audio = getattr(callback.message, "audio", None) if callback.message else None
        if audio and (audio.title or audio.performer):
            target = {
                "artist": audio.performer or "",
                "title": audio.title or "",
                "duration": audio.duration or 0,
            }
        else:
            await callback.answer("Текст не найден")
            return

    artist = target.get("artist") or ""
    title = target.get("title") or ""
    duration = target.get("duration") or 0

    lyrics_text = await fetch_lyrics_async(artist=artist, title=title, duration=duration)
    if not lyrics_text:
        await callback.answer("Текст не найден")
        return

    await callback.answer()
    header = f"📝 <b>{html.escape(format_track_display(artist, title))}</b>\n\n"
    chunks = split_lyrics_chunks(lyrics_text, max_len=3900)
    for idx, chunk in enumerate(chunks):
        prefix = header if idx == 0 else ""
        await callback.message.answer(f"{prefix}{html.escape(chunk)}", parse_mode="HTML")


# ============================================================================
# 4. PERSONAL HISTORY (/history + instant file_id resend)
# ============================================================================

@router.message(Command("whatsnew"))
async def cmd_whatsnew(message: Message):
    """Показывает список новых возможностей текущей версии бота."""
    await message.answer(get_whatsnew_text(), parse_mode="HTML")


@router.message(Command("history"))
async def cmd_history(message: Message):
    user_id = message.from_user.id if message.from_user else message.chat.id
    items = await get_user_history_async(user_id, limit=10)
    if not items:
        await message.answer("История загрузок пока пуста. Отправьте название трека или ссылку!")
        return

    lines = ["🕘 <b>Последние скачанные треки:</b>\n"]
    row1: List[InlineKeyboardButton] = []
    row2: List[InlineKeyboardButton] = []
    for idx, item in enumerate(items, 1):
        disp = format_track_display(item.get("artist"), item.get("title"))
        dur = int(item.get("duration") or 0)
        dur_str = f" — {dur // 60}:{dur % 60:02d}" if dur > 0 else ""
        lines.append(f"<b>{idx}.</b> {html.escape(disp)}{dur_str}")
        btn = InlineKeyboardButton(text=str(idx), callback_data=f"hist:{item['id']}")
        if idx <= 5:
            row1.append(btn)
        else:
            row2.append(btn)

    rows = [r for r in (row1, row2) if r]
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("hist:"))
async def cb_history_resend(callback: CallbackQuery):
    raw_id = callback.data.split(":", 1)[1].strip()
    if not raw_id.isdigit():
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else callback.message.chat.id
    item = await get_user_history_item_async(int(raw_id), user_id)
    if not item:
        await callback.answer("Запись истории не найдена.", show_alert=True)
        return

    file_id = item["file_id"]
    title = item.get("title") or "Unknown Track"
    artist = item.get("artist") or "Unknown Artist"
    duration = int(item.get("duration") or 0)
    lyr_key = register_lyrics_target(artist, title, duration)

    try:
        await callback.message.answer_audio(
            audio=file_id,
            title=title,
            performer=artist,
            duration=duration,
            reply_markup=get_audio_edit_keyboard(user_id, lyrics_key=lyr_key),
        )
        await callback.answer()
    except TelegramAPIError as err:
        if is_unusable_file_id_error(err):
            await delete_user_history_by_file_id_async(file_id)
            await invalidate_cached_file_id_async(file_id)
            await callback.answer("Файл устарел в Telegram. Отправьте название трека для повторной загрузки.", show_alert=True)
        else:
            logger.warning("Ошибка пересылки трека из истории: %s", err)
            await callback.answer("Не удалось отправить трек.", show_alert=True)
