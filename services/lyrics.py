"""
Lightweight Lyrics Service using free LRCLIB API (https://lrclib.net).
Features:
- /api/get by (artist_name, track_name, duration) with fallback to /api/search
- Prefers plainLyrics; cleanly strips [mm:ss.xx] timestamps from syncedLyrics
- Bounded L1 LRU cache (maxsize=100, TTL=3600s) for lyrics text
- Short callback ID registry (8 chars -> callback_data 'lyr:<id>' <= 12 bytes)
- Line-aware message chunking for Telegram's 4096-char limit
"""
import hashlib
import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional

import aiohttp

from services.database import LRUMemoryCache
from services.http_client import get_shared_session
from services.identity import clean_unicode_text

logger = logging.getLogger(__name__)

_LRC_TIMESTAMP_RE = re.compile(r'^\s*\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]\s*')

# L1 кэш текстов песен (100 записей, 1 час)
_LYRICS_CACHE = LRUMemoryCache(maxsize=100, ttl_seconds=3600)

# Реестр коротких ключей для кнопки "📝 Текст" под отправленными треками (callback_data <= 64 байт)
_LYRICS_KEY_REGISTRY = LRUMemoryCache(maxsize=300, ttl_seconds=86400)


def register_lyrics_target(artist: str, title: str, duration: Optional[int] = None) -> str:
    """Регистрирует метаданные трека под коротким 8-символьным ID для callback_data."""
    clean_art = clean_unicode_text(artist or "").strip()
    clean_tit = clean_unicode_text(title or "").strip()
    dur_int = int(duration or 0)
    raw = f"{clean_art.lower()}|{clean_tit.lower()}|{dur_int}"
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    _LYRICS_KEY_REGISTRY.set(key, {
        "artist": clean_art,
        "title": clean_tit,
        "duration": dur_int,
    })
    return key


def resolve_lyrics_target(lyrics_key: str) -> Optional[Dict[str, Any]]:
    """Возвращает зарегистрированные (artist, title, duration) по короткому ключу."""
    return _LYRICS_KEY_REGISTRY.get(lyrics_key)


def strip_synced_timestamps(synced_lyrics: str) -> str:
    """Аккуратно удаляет таймкоды [00:12.34] из syncedLyrics, сохраняя структуру строк."""
    if not synced_lyrics:
        return ""
    lines = []
    for line in synced_lyrics.splitlines():
        cleaned = _LRC_TIMESTAMP_RE.sub("", line).rstrip()
        lines.append(cleaned)
    return "\n".join(lines).strip()


def _extract_lyrics_from_payload(data: Dict[str, Any]) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    plain = (data.get("plainLyrics") or "").strip()
    if plain:
        return plain
    synced = (data.get("syncedLyrics") or "").strip()
    if synced:
        stripped = strip_synced_timestamps(synced)
        if stripped:
            return stripped
    return None


def split_lyrics_chunks(text: str, max_len: int = 3900) -> List[str]:
    """Разбивает длинный текст песни на части <= max_len по границам строк."""
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0

    for line in text.splitlines():
        line_len = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + line_len > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = []
            current_len = 0

        # Если одна строка сама длиннее max_len — режем по max_len
        if len(line) > max_len:
            for i in range(0, len(line), max_len):
                part = line[i:i + max_len]
                if current_lines:
                    chunks.append("\n".join(current_lines))
                    current_lines = []
                    current_len = 0
                chunks.append(part)
        else:
            current_lines.append(line)
            current_len += len(line) + (1 if len(current_lines) > 1 else 0)

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


async def fetch_lyrics_async(
    artist: str,
    title: str,
    duration: Optional[int] = None,
    session: Optional[aiohttp.ClientSession] = None,
) -> Optional[str]:
    """
    Получает текст песни через LRCLIB API:
    1. L1 LRU-кэш.
    2. GET https://lrclib.net/api/get?artist_name=...&track_name=...&duration=...
    3. Fallback: GET https://lrclib.net/api/search?q=...
    """
    clean_art = clean_unicode_text(artist or "").strip()
    clean_tit = clean_unicode_text(title or "").strip()
    if not clean_tit:
        return None

    dur_int = int(duration or 0)
    cache_key = f"{clean_art.lower()}|{clean_tit.lower()}|{dur_int}"
    cached = _LYRICS_CACHE.get(cache_key)
    if cached is not None:
        return cached.get("lyrics")

    http_sess = session or get_shared_session()
    headers = {"User-Agent": "tg-music-bot/3.0 (https://github.com/dbshka/tg-music-bot)"}
    lyrics_text: Optional[str] = None

    # 1. Точный запрос /api/get
    if clean_art:
        params: Dict[str, Any] = {
            "artist_name": clean_art,
            "track_name": clean_tit,
        }
        if dur_int > 0:
            params["duration"] = dur_int
        get_url = f"https://lrclib.net/api/get?{urllib.parse.urlencode(params)}"
        try:
            async with http_sess.get(get_url, headers=headers, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    lyrics_text = _extract_lyrics_from_payload(data)
        except Exception as ex:
            logger.debug("LRCLIB /api/get failed: %s", ex)

    # 2. Fallback /api/search
    if not lyrics_text:
        q = f"{clean_art} {clean_tit}".strip() if clean_art else clean_tit
        search_url = f"https://lrclib.net/api/search?{urllib.parse.urlencode({'q': q})}"
        try:
            async with http_sess.get(search_url, headers=headers, timeout=aiohttp.ClientTimeout(total=4.0)) as resp:
                if resp.status == 200:
                    results = await resp.json(content_type=None)
                    if isinstance(results, list):
                        for item in results:
                            extracted = _extract_lyrics_from_payload(item)
                            if extracted:
                                lyrics_text = extracted
                                break
        except Exception as ex:
            logger.debug("LRCLIB /api/search failed: %s", ex)

    if lyrics_text:
        _LYRICS_CACHE.set(cache_key, {"lyrics": lyrics_text})
    return lyrics_text
