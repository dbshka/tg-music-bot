"""
Unified Tracklist Engine (1-10, 11-20 pagination), Artist Top Tracks Search,
and Album/Playlist Extraction (Spotify, Apple Music, Yandex Music, YouTube).
Optimized for Render Free (512 MB RAM, 0.1 CPU): lightweight JSON APIs,
bounded LRU session cache, callback_data <= 64 bytes.
"""
import asyncio
import html
import json
import logging
import re
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config
from services.http_client import get_shared_session
from services.identity import (
    clean_unicode_text,
    has_track_modifiers,
    transliterate_text,
)
from services.security import is_safe_url_async
from services.vless_proxy import get_proxy_for_source

logger = logging.getLogger(__name__)

_MAX_COLLECTION_TRACKS = 150
_DEDUP_STRIP_RE = re.compile(
    r'\s*[\(\[](?:remaster(?:ed)?(?:\s*\d{4})?|single\s+version|album\s+version|'
    r'radio\s+edit|explicit|clean|deluxe(?:\s+edition)?|bonus\s+track|'
    r'official\s*(?:audio|video|music\s*video)|lyric\s*video|hd|hq|\d{4}\s*remaster)[^\)\]]*[\)\]]',
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r'[^\w]+', re.UNICODE)
_SPOTIFY_COLL_RE = re.compile(r'/(album|playlist)/([a-zA-Z0-9]+)')
_YANDEX_ALBUM_RE = re.compile(r'/album/(\d+)')
_YANDEX_USER_PL_RE = re.compile(r'/users/([^/]+)/playlists/(\d+)')
_YANDEX_SHORT_PL_RE = re.compile(r'/playlists/([^/?#]+)')
_APPLE_ALBUM_ID_RE = re.compile(r'/album/(?:[^/]+/)?(?:id)?(\d+)')
_APPLE_TWO_IDS_RE = re.compile(r'/album/[^/\s?]+/\d+/\d+')
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.DOTALL)


@dataclass
class TrackEntry:
    artist: str
    title: str
    duration: int = 0
    source_url_or_query: str = ""
    album: Optional[str] = None
    cover_url: Optional[str] = None

    @property
    def formatted_duration(self) -> str:
        if not self.duration or self.duration <= 0:
            return ""
        m, s = divmod(int(self.duration), 60)
        return f"{m}:{s:02d}"


@dataclass
class TracklistSession:
    session_id: str
    owner_user_id: Optional[int]
    title: str
    kind: str  # "artist" | "album" | "playlist"
    raw_query: str
    tracks: List[TrackEntry] = field(default_factory=list)


class TracklistSessionStore:
    """Потокобезопасный LRU-кэш сессий списков треков с TTL (Render Free safe)."""

    def __init__(self, maxsize: int = 100, ttl_seconds: int = 1800):
        self.maxsize = maxsize
        self.ttl_seconds = ttl_seconds
        self._cache: OrderedDict[str, Tuple[TracklistSession, float]] = OrderedDict()
        self._lock = threading.Lock()

    def create(
        self,
        owner_user_id: Optional[int],
        title: str,
        kind: str,
        raw_query: str,
        tracks: List[TrackEntry],
    ) -> TracklistSession:
        sid = uuid.uuid4().hex[:8]
        sess = TracklistSession(
            session_id=sid,
            owner_user_id=owner_user_id,
            title=title,
            kind=kind,
            raw_query=raw_query,
            tracks=tracks,
        )
        with self._lock:
            self._cache[sid] = (sess, time.monotonic() + self.ttl_seconds)
            self._cache.move_to_end(sid)
            if len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)
        return sess

    def get(self, session_id: str) -> Optional[TracklistSession]:
        with self._lock:
            item = self._cache.get(session_id)
            if item is None:
                return None
            sess, expire_at = item
            if time.monotonic() > expire_at:
                self._cache.pop(session_id, None)
                return None
            self._cache.move_to_end(session_id)
            return sess

    def size(self) -> int:
        with self._lock:
            return len(self._cache)


TRACKLIST_SESSIONS = TracklistSessionStore(maxsize=100, ttl_seconds=1800)


# ============================================================================
# 1. RENDERING (1-10, 11-20...) & COMPACT KEYBOARD (callback_data <= 64 bytes)
# ============================================================================

def render_tracklist_page(
    session: TracklistSession,
    page: int = 0,
    page_size: int = 10,
) -> Tuple[str, InlineKeyboardMarkup]:
    """Формирует текст страницы списка треков и компактную клавиатуру (callback_data <= 64 байт)."""
    total = len(session.tracks)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))

    start_idx = page * page_size
    end_idx = min(start_idx + page_size, total)
    page_tracks = session.tracks[start_idx:end_idx]

    icon = "🎤" if session.kind == "artist" else ("💿" if session.kind == "album" else "📋")
    header = f"{icon} <b>{html.escape(session.title)}</b> ({start_idx + 1}–{end_idx} из {total})\n"

    lines = [header]
    for offset, tr in enumerate(page_tracks):
        num = start_idx + offset + 1
        if session.kind == "artist" and tr.artist and tr.artist.lower() == session.title.lower():
            label = html.escape(tr.title)
        elif tr.artist:
            label = f"{html.escape(tr.artist)} — {html.escape(tr.title)}"
        else:
            label = html.escape(tr.title)
        dur = f" — {tr.formatted_duration}" if tr.formatted_duration else ""
        lines.append(f"<b>{num}.</b> {label}{dur}")

    text = "\n".join(lines)
    sid = session.session_id
    rows: List[List[InlineKeyboardButton]] = []

    # Ряды 1 и 2: кнопки со сквозными номерами (1..10, 11..20, 21..30...)
    row1: List[InlineKeyboardButton] = []
    row2: List[InlineKeyboardButton] = []
    for offset in range(len(page_tracks)):
        global_idx = start_idx + offset
        btn = InlineKeyboardButton(
            text=str(start_idx + offset + 1),
            callback_data=f"tl:p:{sid}:{global_idx}",
        )
        if offset < 5:
            row1.append(btn)
        else:
            row2.append(btn)
    if row1:
        rows.append(row1)
    if row2:
        rows.append(row2)

    # Навигация (скрыта, если страница одна)
    if total_pages > 1:
        prev_page = (page - 1) % total_pages
        next_page = (page + 1) % total_pages
        rows.append([
            InlineKeyboardButton(text="⬅️", callback_data=f"tl:n:{sid}:{prev_page}"),
            InlineKeyboardButton(text=f"{page + 1} / {total_pages}", callback_data="tl:noop"),
            InlineKeyboardButton(text="➡️", callback_data=f"tl:n:{sid}:{next_page}"),
        ])

    # Действия в зависимости от типа списка
    if session.kind == "artist":
        rows.append([
            InlineKeyboardButton(
                text="🔎 Искать как название трека",
                callback_data=f"tl:t:{sid}",
            )
        ])
    else:
        max_batch = config.MAX_BATCH_TRACKS
        action_row = [
            InlineKeyboardButton(text="📥 Скачать страницу", callback_data=f"tl:bp:{sid}:{page}")
        ]
        if total > page_size:
            limit_n = min(total, max_batch)
            action_row.append(
                InlineKeyboardButton(text=f"📥 Скачать все (до {limit_n})", callback_data=f"tl:ba:{sid}")
            )
        else:
            action_row.append(
                InlineKeyboardButton(text="📥 Скачать все", callback_data=f"tl:ba:{sid}")
            )
        rows.append(action_row)

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# ============================================================================
# 2. NORMALIZATION & DEDUPLICATION
# ============================================================================

def _norm_key(text: str) -> str:
    cleaned = clean_unicode_text(text).lower()
    cleaned = _DEDUP_STRIP_RE.sub("", cleaned)
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    return " ".join(cleaned.split())


def deduplicate_tracks(tracks: List[TrackEntry], limit: int = _MAX_COLLECTION_TRACKS) -> List[TrackEntry]:
    """Удаляет дубликаты треков (сингл/альбом/ремастер), сохраняя порядок популярности."""
    seen = set()
    result: List[TrackEntry] = []
    for tr in tracks:
        if not tr.title or not tr.title.strip():
            continue
        sig = (_norm_key(tr.artist), _norm_key(tr.title))
        if not sig[1] or sig in seen:
            continue
        seen.add(sig)
        result.append(tr)
        if len(result) >= limit:
            break
    return result


# ============================================================================
# 3. ARTIST DETECTION & TOP TRACKS SEARCH (Deezer / iTunes / Yandex Music)
# ============================================================================

def is_probable_artist_query(query: str) -> bool:
    """
    Быстрая эвристика: может ли текстовый запрос быть именем исполнителя.
    Сразу возвращает False для URL, разделителей (—, -, –, |, --, ' by '),
    DSP-модификаторов и слишком длинных строк (> 5 слов).
    """
    q = clean_unicode_text(query).strip()
    if not q or len(q) < 2 or len(q) > 50:
        return False
    low = q.lower()
    if "http://" in low or "https://" in low or "www." in low:
        return False
    for sep in (" — ", " - ", " – ", " | ", "--", "—", "–", "|"):
        if sep in q:
            return False
    if re.search(r'\s+by\s+', low):
        return False
    if len(q.split()) > 5:
        return False
    if has_track_modifiers(q):
        return False
    return True


def _is_confident_artist_match(query: str, artist_name: str) -> bool:
    """
    Строго проверяет, что найденный артист высокоточно соответствует запросу,
    чтобы названия песен (например 'Shape of You', 'Белая ночь') не принимались за артистов.
    """
    q_norm = _norm_key(query)
    a_norm = _norm_key(artist_name)
    if not q_norm or not a_norm:
        return False
    if q_norm == a_norm:
        return True
    q_no_the = re.sub(r'^the\s+', '', q_norm)
    a_no_the = re.sub(r'^the\s+', '', a_norm)
    if q_no_the == a_no_the:
        return True
    # Сравнение через транслитерацию (например 'Serega Pirat' <-> 'Серега Пират')
    if _norm_key(transliterate_text(query)) == _norm_key(transliterate_text(artist_name)):
        return True
    return False


async def _fetch_deezer_artist_tracks(session: aiohttp.ClientSession, query: str) -> Tuple[Optional[str], List[TrackEntry]]:
    try:
        search_url = f"https://api.deezer.com/search/artist?q={urllib.parse.quote(query)}&limit=5"
        async with session.get(search_url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
            if resp.status != 200:
                return None, []
            data = await resp.json(content_type=None)
        artists = data.get("data") or []
        matched = None
        for a in artists:
            name = (a.get("name") or "").strip()
            if name and _is_confident_artist_match(query, name):
                matched = a
                break
        if not matched:
            return None, []

        artist_id = matched.get("id")
        artist_name = matched.get("name", query).strip()
        top_url = f"https://api.deezer.com/artist/{artist_id}/top?limit=100"
        async with session.get(top_url, timeout=aiohttp.ClientTimeout(total=3.5)) as resp2:
            if resp2.status != 200:
                return artist_name, []
            top_data = await resp2.json(content_type=None)

        tracks: List[TrackEntry] = []
        for item in top_data.get("data") or []:
            t_title = (item.get("title") or "").strip()
            t_artist = (item.get("artist", {}).get("name") or artist_name).strip()
            dur = int(item.get("duration") or 0)
            if t_title:
                tracks.append(TrackEntry(
                    artist=t_artist,
                    title=t_title,
                    duration=dur,
                    source_url_or_query=f"{t_artist} - {t_title}",
                ))
        return artist_name, deduplicate_tracks(tracks)
    except Exception as ex:
        logger.debug("Deezer artist search error for '%s': %s", query, ex)
        return None, []


async def _fetch_itunes_artist_tracks(session: aiohttp.ClientSession, query: str) -> Tuple[Optional[str], List[TrackEntry]]:
    try:
        search_url = f"https://itunes.apple.com/search?term={urllib.parse.quote(query)}&media=music&entity=musicArtist&limit=5"
        async with session.get(search_url, timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
            if resp.status != 200:
                return None, []
            data = await resp.json(content_type=None)
        matched = None
        for a in data.get("results") or []:
            name = (a.get("artistName") or "").strip()
            if name and _is_confident_artist_match(query, name):
                matched = a
                break
        if not matched:
            return None, []

        artist_id = matched.get("artistId")
        artist_name = matched.get("artistName", query).strip()
        lookup_url = f"https://itunes.apple.com/lookup?id={artist_id}&entity=song&limit=100"
        async with session.get(lookup_url, timeout=aiohttp.ClientTimeout(total=3.5)) as resp2:
            if resp2.status != 200:
                return artist_name, []
            lookup_data = await resp2.json(content_type=None)

        tracks: List[TrackEntry] = []
        for item in lookup_data.get("results") or []:
            if item.get("wrapperType") != "track":
                continue
            t_title = (item.get("trackName") or "").strip()
            t_artist = (item.get("artistName") or artist_name).strip()
            dur = int((item.get("trackTimeMillis") or 0) / 1000)
            if t_title:
                tracks.append(TrackEntry(
                    artist=t_artist,
                    title=t_title,
                    duration=dur,
                    source_url_or_query=f"{t_artist} - {t_title}",
                ))
        return artist_name, deduplicate_tracks(tracks)
    except Exception as ex:
        logger.debug("iTunes artist search error for '%s': %s", query, ex)
        return None, []


async def _yandex_api_get_json(url: str, timeout_sec: float = 3.5) -> Optional[Dict[str, Any]]:
    """Лёгкий async GET к api.music.yandex.net с поддержкой RUSSIAN_PROXY и fallback на прямой запрос."""
    headers = {
        "User-Agent": "YandexMusic/24021131 (Android 12; Pixel 6)",
        "Accept": "application/json",
    }
    token = getattr(config, "YANDEX_MUSIC_TOKEN", None)
    if token and token.strip():
        headers["Authorization"] = f"OAuth {token.strip()}"

    proxy = get_proxy_for_source("yandex", stage="resolve")
    # 1. Через RUSSIAN_PROXY (если настроен)
    if proxy:
        try:
            if proxy.lower().startswith("socks"):
                from aiohttp_socks import ProxyConnector
                connector = ProxyConnector.from_url(proxy)
                async with aiohttp.ClientSession(connector=connector) as proxy_sess:
                    async with proxy_sess.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
                        if resp.status == 200:
                            return await resp.json(content_type=None)
            else:
                session = get_shared_session()
                async with session.get(url, headers=headers, proxy=proxy, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
                    if resp.status == 200:
                        return await resp.json(content_type=None)
        except Exception as ex:
            logger.debug("Yandex API proxy fetch failed: %s", ex)

    # 2. Прямой запрос через общую сессию
    try:
        session = get_shared_session()
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=timeout_sec)) as resp:
            if resp.status == 200:
                return await resp.json(content_type=None)
    except Exception as ex:
        logger.debug("Yandex API direct fetch failed: %s", ex)
    return None


async def _fetch_yandex_artist_tracks(query: str) -> Tuple[Optional[str], List[TrackEntry]]:
    """Fallback для СНГ и андеграунд-артистов через Yandex Music JSON API."""
    search_url = f"https://api.music.yandex.net/search?type=artist&text={urllib.parse.quote(query)}&page=0"
    data = await _yandex_api_get_json(search_url)
    if not data:
        return None, []

    artists = ((data.get("result") or {}).get("artists") or {}).get("results") or []
    matched = None
    for a in artists[:5]:
        name = (a.get("name") or "").strip()
        if name and _is_confident_artist_match(query, name):
            matched = a
            break
    if not matched:
        return None, []

    artist_id = matched.get("id")
    artist_name = (matched.get("name") or query).strip()
    tracks_url = f"https://api.music.yandex.net/artists/{artist_id}/tracks?page=0&page-size=100"
    t_data = await _yandex_api_get_json(tracks_url)
    if not t_data:
        return artist_name, []

    raw_tracks = (t_data.get("result") or {}).get("tracks") or []
    tracks: List[TrackEntry] = []
    for item in raw_tracks:
        t_title = (item.get("title") or "").strip()
        if not t_title:
            continue
        a_names = [a.get("name") for a in (item.get("artists") or []) if a.get("name")]
        t_artist = ", ".join(a_names) if a_names else artist_name
        dur = int(round((item.get("durationMs") or 0) / 1000.0))
        tracks.append(TrackEntry(
            artist=t_artist,
            title=t_title,
            duration=dur,
            source_url_or_query=f"{t_artist} - {t_title}",
        ))
    return artist_name, deduplicate_tracks(tracks)


async def search_artist_tracks(query: str) -> Tuple[Optional[str], List[TrackEntry]]:
    """
    Ищет популярные треки исполнителя через лёгкие JSON API:
    1. Параллельно Deezer + iTunes (быстро, без yt-dlp).
    2. Если треков мало (< 3) или артист не найден — пробует Yandex Music API (СНГ/андеграунд).
    Возвращает (canonical_artist_name, deduplicated_tracks).
    """
    if not is_probable_artist_query(query):
        return None, []

    session = get_shared_session()
    (dz_name, dz_tracks), (it_name, it_tracks) = await asyncio.gather(
        _fetch_deezer_artist_tracks(session, query),
        _fetch_itunes_artist_tracks(session, query),
    )

    best_name = dz_name or it_name
    combined: List[TrackEntry] = []
    if dz_tracks:
        combined.extend(dz_tracks)
    if it_tracks:
        combined.extend(it_tracks)
    combined = deduplicate_tracks(combined)

    # Fallback на Яндекс Музыку для СНГ / локальных артистов
    if len(combined) < 3:
        ym_name, ym_tracks = await _fetch_yandex_artist_tracks(query)
        if ym_tracks:
            best_name = best_name or ym_name
            combined = deduplicate_tracks(combined + ym_tracks)

    if not best_name or not combined:
        return None, []
    return best_name, combined


# ============================================================================
# 4. ALBUMS & PLAYLISTS EXTRACTION (Spotify, Apple Music, Yandex, YouTube)
# ============================================================================

def detect_collection_url(url: str) -> Optional[Tuple[str, str]]:
    """
    Определяет, является ли URL ссылкой на альбом или плейлист (а НЕ на отдельный трек).
    Возвращает (platform, kind) — например ('spotify', 'album'), ('apple', 'playlist'),
    ('yandex', 'album'), ('youtube', 'playlist') — либо None для одиночных треков.
    """
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None
    domain = (parsed.hostname or parsed.netloc or "").lower()
    path = parsed.path or ""
    path_low = path.lower()
    qs = urllib.parse.parse_qs(parsed.query)

    if "spotify.com" in domain:
        if "/album/" in path_low:
            return "spotify", "album"
        if "/playlist/" in path_low:
            return "spotify", "playlist"
        return None

    if "apple.com" in domain:
        # ?i=... или /album/name/albumId/trackId — это конкретный трек!
        if "/album/" in path_low and "i" not in qs and not _APPLE_TWO_IDS_RE.search(path_low):
            return "apple", "album"
        if "/playlist/" in path_low:
            return "apple", "playlist"
        return None

    if "music.yandex." in domain or "yandex." in domain:
        if "/album/" in path_low and "/track/" not in path_low:
            return "yandex", "album"
        if "/playlists/" in path_low:
            return "yandex", "playlist"
        return None

    if "youtube.com" in domain or "youtu.be" in domain:
        if "/playlist" in path_low or ("list" in qs and "v" not in qs):
            return "youtube", "playlist"
        return None

    return None


async def _extract_spotify_collection(url: str, kind: str, session: aiohttp.ClientSession) -> Tuple[str, List[TrackEntry]]:
    m = _SPOTIFY_COLL_RE.search(url)
    if not m:
        return "", []
    coll_type, coll_id = m.group(1), m.group(2)
    embed_url = f"https://open.spotify.com/embed/{coll_type}/{coll_id}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }
    async with session.get(embed_url, headers=headers, timeout=aiohttp.ClientTimeout(total=6.0)) as resp:
        if resp.status != 200:
            return "", []
        body = await resp.text()

    m_data = _NEXT_DATA_RE.search(body)
    if not m_data:
        return "", []
    data = json.loads(m_data.group(1))
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not entity:
        return "", []

    coll_title = (entity.get("name") or entity.get("title") or "Spotify").strip()
    album_name: Optional[str] = coll_title if kind == "album" else None
    album_cover: Optional[str] = None
    if kind == "album":
        sources = (entity.get("coverArt") or {}).get("sources") or []
        if sources and isinstance(sources, list):
            best = max(sources, key=lambda s: int(s.get("width") or 0) if isinstance(s, dict) else 0)
            if isinstance(best, dict) and best.get("url"):
                album_cover = str(best["url"]).strip()
        if not album_cover:
            images = (entity.get("visualIdentity") or {}).get("image") or []
            if images and isinstance(images, list) and isinstance(images[0], dict) and images[0].get("url"):
                album_cover = str(images[0]["url"]).strip()

    track_list = entity.get("trackList") or []
    tracks: List[TrackEntry] = []
    for item in track_list[:_MAX_COLLECTION_TRACKS]:
        t_title = (item.get("title") or "").strip()
        t_artist = (item.get("subtitle") or "").strip().replace("\xa0", " ")
        dur = int(round((item.get("duration") or 0) / 1000.0))
        uri = item.get("uri") or ""
        source_target = f"{t_artist} - {t_title}" if t_artist else t_title
        if uri.startswith("spotify:track:"):
            tid = uri.split(":")[-1]
            # Для скачивания используем чистый текстовый поиск по метаданным, чтобы избежать лишнего Spotify resolve
            source_target = f"{t_artist} - {t_title}" if t_artist else f"https://open.spotify.com/track/{tid}"
        if t_title:
            tracks.append(TrackEntry(
                artist=t_artist,
                title=t_title,
                duration=dur,
                source_url_or_query=source_target,
                album=album_name,
                cover_url=album_cover,
            ))
    return coll_title, tracks


async def _extract_apple_collection(url: str, kind: str, session: aiohttp.ClientSession) -> Tuple[str, List[TrackEntry]]:
    if kind == "album":
        m_id = _APPLE_ALBUM_ID_RE.search(url)
        if m_id:
            album_id = m_id.group(1)
            country_m = re.search(r"music\.apple\.com/([a-z]{2})/", url)
            country = country_m.group(1) if country_m else "us"
            lookup_url = f"https://itunes.apple.com/lookup?id={album_id}&entity=song&country={country}&limit=200"
            async with session.get(lookup_url, timeout=aiohttp.ClientTimeout(total=6.0)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    results = data.get("results") or []
                    coll_title = "Apple Music"
                    album_cover: Optional[str] = None
                    tracks: List[TrackEntry] = []
                    for item in results:
                        if item.get("wrapperType") == "collection":
                            coll_title = (item.get("collectionName") or coll_title).strip()
                            art100 = (item.get("artworkUrl100") or "").strip()
                            if art100:
                                album_cover = art100.replace("100x100bb", "600x600bb")
                        elif item.get("wrapperType") == "track":
                            t_title = (item.get("trackName") or "").strip()
                            t_artist = (item.get("artistName") or "").strip()
                            dur = int((item.get("trackTimeMillis") or 0) / 1000)
                            if not album_cover:
                                art100 = (item.get("artworkUrl100") or "").strip()
                                if art100:
                                    album_cover = art100.replace("100x100bb", "600x600bb")
                            if t_title:
                                tracks.append(TrackEntry(
                                    artist=t_artist,
                                    title=t_title,
                                    duration=dur,
                                    source_url_or_query=f"{t_artist} - {t_title}",
                                    album=coll_title,
                                    cover_url=album_cover,
                                ))
                    if tracks:
                        # Проставляем итоговые album / cover_url на случай, если collection шёл после track
                        for tr in tracks:
                            tr.album = coll_title
                            tr.cover_url = album_cover
                        return coll_title, tracks[:_MAX_COLLECTION_TRACKS]

    # HTML JSON-LD / schema.org fallback для Apple Music плейлистов и альбомов
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    async with session.get(url.split("?")[0], headers=headers, timeout=aiohttp.ClientTimeout(total=6.0)) as resp:
        if resp.status != 200:
            return "", []
        body = await resp.text()

    coll_title = "Apple Music"
    tracks: List[TrackEntry] = []
    for m_ld in re.finditer(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', body, re.DOTALL | re.IGNORECASE):
        try:
            ld = json.loads(m_ld.group(1))
        except Exception:
            continue
        if isinstance(ld, dict) and ld.get("track"):
            coll_title = (ld.get("name") or coll_title).strip()
            for tr in ld.get("track") or []:
                if not isinstance(tr, dict):
                    continue
                t_title = (tr.get("name") or "").strip()
                by_art = tr.get("byArtist")
                if isinstance(by_art, list):
                    t_artist = ", ".join(a.get("name", "") for a in by_art if isinstance(a, dict) and a.get("name"))
                elif isinstance(by_art, dict):
                    t_artist = (by_art.get("name") or "").strip()
                else:
                    t_artist = ""
                if t_title:
                    tracks.append(TrackEntry(
                        artist=t_artist,
                        title=t_title,
                        duration=0,
                        source_url_or_query=f"{t_artist} - {t_title}" if t_artist else t_title,
                    ))
            if tracks:
                break
    return coll_title, tracks[:_MAX_COLLECTION_TRACKS]


async def _extract_yandex_collection(url: str, kind: str) -> Tuple[str, List[TrackEntry]]:
    parsed = urllib.parse.urlparse(url)
    path = parsed.path
    raw_tracks: List[Dict[str, Any]] = []
    coll_title = "Яндекс Музыка"

    album_name: Optional[str] = None
    album_cover: Optional[str] = None

    if kind == "album":
        m = _YANDEX_ALBUM_RE.search(path)
        if not m:
            return "", []
        data = await _yandex_api_get_json(f"https://api.music.yandex.net/albums/{m.group(1)}/with-tracks", timeout_sec=5.0)
        res = (data or {}).get("result") or {}
        coll_title = (res.get("title") or coll_title).strip()
        album_name = coll_title
        cover_uri = (res.get("coverUri") or res.get("ogImage") or "").strip()
        if cover_uri:
            if cover_uri.startswith(("http://", "https://")):
                album_cover = cover_uri.replace("%%", "600x600")
            else:
                album_cover = f"https://{cover_uri.replace('%%', '600x600')}"
        for volume in res.get("volumes") or []:
            if isinstance(volume, list):
                raw_tracks.extend(volume)
    else:
        m_user = _YANDEX_USER_PL_RE.search(path)
        if m_user:
            api_url = f"https://api.music.yandex.net/users/{urllib.parse.quote(m_user.group(1))}/playlists/{m_user.group(2)}"
        else:
            m_short = _YANDEX_SHORT_PL_RE.search(path)
            if not m_short:
                return "", []
            api_url = f"https://api.music.yandex.net/playlist/{urllib.parse.quote(m_short.group(1))}"
        data = await _yandex_api_get_json(api_url, timeout_sec=5.0)
        res = (data or {}).get("result") or {}
        coll_title = (res.get("title") or coll_title).strip()
        for item in res.get("tracks") or []:
            tr_obj = item.get("track") if isinstance(item, dict) and "track" in item else item
            if isinstance(tr_obj, dict):
                raw_tracks.append(tr_obj)

    tracks: List[TrackEntry] = []
    for item in raw_tracks[:_MAX_COLLECTION_TRACKS]:
        t_title = (item.get("title") or "").strip()
        if not t_title:
            continue
        artists = [a.get("name") for a in (item.get("artists") or []) if a.get("name")]
        t_artist = ", ".join(artists)
        dur = int(round((item.get("durationMs") or 0) / 1000.0))
        tracks.append(TrackEntry(
            artist=t_artist,
            title=t_title,
            duration=dur,
            source_url_or_query=f"{t_artist} - {t_title}" if t_artist else t_title,
            album=album_name,
            cover_url=album_cover,
        ))
    return coll_title, tracks


def _extract_youtube_playlist_sync(url: str) -> Tuple[str, List[TrackEntry]]:
    """Извлекает плейлист YouTube строго в режиме extract_flat='in_playlist' без резолва потоков."""
    import yt_dlp
    from services.downloader import get_current_youtube_proxy

    opts: Dict[str, Any] = {
        "extract_flat": "in_playlist",
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "playlistend": _MAX_COLLECTION_TRACKS,
        "socket_timeout": 8,
    }
    cookies_info = config.get_cookies_info()
    if cookies_info.get("active"):
        opts["cookiefile"] = cookies_info["path"]
    yt_proxy = get_current_youtube_proxy()
    if yt_proxy:
        opts["proxy"] = yt_proxy

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        return "", []

    coll_title = (info.get("title") or "YouTube Плейлист").strip()
    tracks: List[TrackEntry] = []
    for e in (info.get("entries") or [])[:_MAX_COLLECTION_TRACKS]:
        if not e:
            continue
        raw_title = (e.get("title") or "").strip()
        if not raw_title or raw_title in ("[Deleted video]", "[Private video]"):
            continue
        vid_url = e.get("webpage_url") or e.get("url") or e.get("id") or ""
        if vid_url and not vid_url.startswith("http"):
            vid_url = f"https://www.youtube.com/watch?v={vid_url}"
        uploader = (e.get("uploader") or e.get("channel") or "").replace(" - Topic", "").strip()
        artist = (e.get("artist") or uploader).strip()
        title = raw_title
        for sep in (" — ", " - ", " – "):
            if sep in raw_title:
                p0, p1 = raw_title.split(sep, 1)
                if p0.strip() and p1.strip():
                    artist = p0.strip()
                    title = p1.strip()
                    break
        dur = int(e.get("duration") or 0)
        tracks.append(TrackEntry(
            artist=artist,
            title=title,
            duration=dur,
            source_url_or_query=vid_url or f"{artist} - {title}",
        ))
    return coll_title, tracks


async def extract_collection(url: str) -> Tuple[str, str, List[TrackEntry]]:
    """
    Извлекает список треков из ссылки на альбом или плейлист (до 150 треков).
    Возвращает (kind, title, tracks). Выбрасывает ValueError при небезопасном URL или ошибке.
    """
    detected = detect_collection_url(url)
    if not detected:
        raise ValueError("Ссылка не является альбомом или плейлистом.")

    is_safe, _ = await is_safe_url_async(url)
    if not is_safe:
        raise ValueError("Небезопасная ссылка отклонена.")

    platform, kind = detected
    session = get_shared_session()

    if platform == "spotify":
        title, tracks = await _extract_spotify_collection(url, kind, session)
    elif platform == "apple":
        title, tracks = await _extract_apple_collection(url, kind, session)
    elif platform == "yandex":
        title, tracks = await _extract_yandex_collection(url, kind)
    elif platform == "youtube":
        title, tracks = await asyncio.wait_for(
            asyncio.to_thread(_extract_youtube_playlist_sync, url),
            timeout=15.0,
        )
    else:
        raise ValueError("Платформа коллекции не поддерживается.")

    if not tracks:
        raise ValueError("Не удалось получить треки из альбома или плейлиста. Возможно, он приватный.")

    return kind, title or "Плейлист", tracks
