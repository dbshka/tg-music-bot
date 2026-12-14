import atexit
import sqlite3
import datetime
import re
import time
import threading
import urllib.parse
import asyncio
import logging
from collections import OrderedDict
from pathlib import Path
from typing import Optional, List, Dict, Any, Sequence, Tuple
from config import DB_PATH
from services.identity import clean_unicode_text

logger = logging.getLogger(__name__)

_SPOTIFY_TRACK_RE = re.compile(r'track/([a-zA-Z0-9]+)')
_APPLE_PATH_RE = re.compile(r'/(?:id|song|album)(?:/[^/\s?]+)*/(\d+)')
_APPLE_ID_RE = re.compile(r'/id(\d+)')
_APPLE_DIGITS_RE = re.compile(r'/(\d+)(?:[?]|$)')
_YANDEX_TRACK_RE = re.compile(r'/track/(\d+)')
_VK_AUDIO_RE = re.compile(r'audio(-?\d+)_(\d+)')
_NON_WORD_RE = re.compile(r'[\W_]+')


class LRUMemoryCache:
    """
    Потокобезопасный двухуровневый L1 RAM кэш с ограничением размера и TTL.
    Обеспечивает субмиллисекундный доступ (< 0.05 мс) без обращения к диску.
    """
    def __init__(self, maxsize: int = 1000, ttl_seconds: int = 86400):
        self.maxsize = maxsize
        self.ttl_seconds = ttl_seconds
        self._cache: OrderedDict[str, tuple[Dict[str, Any], float]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if key not in self._cache:
                return None
            val, expire_at = self._cache[key]
            if time.time() > expire_at:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            return dict(val)

    def set(self, key: str, value: Dict[str, Any]):
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
            self._cache[key] = (dict(value), time.time() + self.ttl_seconds)
            if len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._cache.pop(key, None) is not None

    def pop(self, key: str, default=None) -> Any:
        with self._lock:
            val = self._cache.pop(key, None)
            return dict(val[0]) if val else default

    def size(self) -> int:
        with self._lock:
            return len(self._cache)

    def evict_file_id(self, file_id: str) -> int:
        count = 0
        with self._lock:
            keys_to_del = [k for k, v in self._cache.items() if v[0].get("file_id") == file_id]
            for k in keys_to_del:
                del self._cache[k]
                count += 1
        return count


# Глобальный L1 RAM кэш (потребляет < 1 МБ RAM на 1000 записей)
_L1_CACHE = LRUMemoryCache(maxsize=1000, ttl_seconds=86400)

# Потоколокальный пул соединений SQLite: исключает утечки FD и повторные PRAGMA на каждый запрос
_db_local = threading.local()
_db_conns_lock = threading.Lock()
_db_open_conns: List[sqlite3.Connection] = []
_db_generation = 0
_inline_write_counter = 0


class _ManagedConnection(sqlite3.Connection):
    """sqlite3.Connection с per-connection lock для безопасного close() из главного потока."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._op_lock = threading.RLock()

    def __enter__(self):
        self._op_lock.acquire()
        try:
            return super().__enter__()
        except Exception:
            self._op_lock.release()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self._op_lock.release()


def close_db_connections():
    """Закрывает все открытые соединения SQLite во всех потоках (при остановке или смене БД)."""
    global _db_generation
    with _db_conns_lock:
        _db_generation += 1
        conns = list(_db_open_conns)
        _db_open_conns.clear()
    for conn in conns:
        try:
            lock = getattr(conn, "_op_lock", None)
            if lock is not None:
                with lock:
                    conn.close()
            else:
                conn.close()
        except Exception:
            pass
    _db_local.conn = None
    _db_local.db_path = None
    _db_local.gen = -1


atexit.register(close_db_connections)


def get_db_connection() -> sqlite3.Connection:
    """
    Возвращает потоколокальное соединение с SQLite, настроенное на WAL и
    экономичное потребление памяти (под Render Free 512 МБ RAM).
    Автоматически переоткрывает соединение при смене DB_PATH или init_db().
    """
    target_path = str(DB_PATH)
    conn = getattr(_db_local, "conn", None)
    if (
        conn is not None
        and getattr(_db_local, "db_path", None) == target_path
        and getattr(_db_local, "gen", -1) == _db_generation
    ):
        return conn

    if conn is not None:
        try:
            lock = getattr(conn, "_op_lock", None)
            if lock is not None:
                with lock:
                    conn.close()
            else:
                conn.close()
        except Exception:
            pass

    conn = sqlite3.connect(target_path, timeout=5.0, check_same_thread=False, factory=_ManagedConnection)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA cache_size = -1000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA mmap_size = 0")
    conn.row_factory = sqlite3.Row

    _db_local.conn = conn
    _db_local.db_path = target_path
    _db_local.gen = _db_generation
    with _db_conns_lock:
        _db_open_conns.append(conn)
    return conn


def init_db():
    """Инициализирует таблицы базы данных SQLite, индексы, миграции и прогревает L1 RAM кэш."""
    close_db_connections()
    try:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                username TEXT,
                full_name TEXT,
                first_seen TIMESTAMP,
                last_seen TIMESTAMP,
                downloads_count INTEGER DEFAULT 0,
                tags_edited_count INTEGER DEFAULT 0
            )
        """)
        # Миграция: проверяем наличие колонки chat_id в users
        try:
            cursor.execute("PRAGMA table_info(users)")
            user_columns = [col[1] for col in cursor.fetchall()]
            if "chat_id" not in user_columns:
                cursor.execute("ALTER TABLE users ADD COLUMN chat_id INTEGER")
                cursor.execute("UPDATE users SET chat_id = user_id WHERE chat_id IS NULL")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS tracks_cache (
                query_key TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                title TEXT,
                artist TEXT,
                duration INTEGER,
                created_at TIMESTAMP,
                variant TEXT DEFAULT 'original'
            )
        """)
        # Миграция: проверяем наличие колонки variant
        try:
            cursor.execute("PRAGMA table_info(tracks_cache)")
            columns = [col[1] for col in cursor.fetchall()]
            if "variant" not in columns:
                cursor.execute("ALTER TABLE tracks_cache ADD COLUMN variant TEXT DEFAULT 'original'")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS inline_candidates (
                id TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT,
                duration INTEGER,
                thumbnail_url TEXT,
                created_at TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                duration INTEGER DEFAULT 0,
                created_at TIMESTAMP NOT NULL
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        # Создаем индексы для ускорения
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_chat_id ON users(chat_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_first_seen ON users(first_seen DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users(last_seen)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_downloads ON users(downloads_count DESC, tags_edited_count DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tracks_file_id ON tracks_cache(file_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_inline_cand_created ON inline_candidates(created_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_user_history_user_created ON user_history(user_id, created_at DESC)")
        # Очистка устаревших inline-кандидатов (> 24 ч) для контроля размера SQLite
        try:
            cutoff = datetime.datetime.now() - datetime.timedelta(hours=24)
            cursor.execute("DELETE FROM inline_candidates WHERE created_at < ?", (cutoff,))
        except Exception:
            pass
        conn.commit()

        # Прогрев L1 RAM кэша последними 200 записями
        try:
            cursor.execute("SELECT query_key, file_id, title, artist, duration, variant FROM tracks_cache ORDER BY created_at DESC LIMIT 200")
            for row in cursor.fetchall():
                _L1_CACHE.set(row["query_key"], dict(row))
        except Exception:
            pass


def normalize_cache_key(query: str) -> str:
    """
    Нормализует поисковый запрос или URL для точного кэширования:
    - Извлекает уникальные идентификаторы треков с сохранением регистра (Base62 Spotify ID, YouTube ID)
    - Очищает лишние GET-параметры отслеживания
    - Для текстовых запросов: удаляет zero-width символы, нормализует дефисы и пробелы
    """
    q = clean_unicode_text(query.strip())
    if q.startswith("http://") or q.startswith("https://"):
        try:
            parsed = urllib.parse.urlparse(q)
            netloc = parsed.netloc.lower()

            # YouTube ID (сохраняем регистр 11-символьного ID!)
            if "youtube.com" in netloc:
                qs = urllib.parse.parse_qs(parsed.query)
                if "v" in qs and qs["v"]:
                    return f"youtube:{qs['v'][0]}"
                if parsed.path.startswith("/shorts/"):
                    parts = [p for p in parsed.path.split('/') if p]
                    if len(parts) >= 2:
                        return f"youtube:{parts[1]}"
                if parsed.path.startswith("/embed/"):
                    parts = [p for p in parsed.path.split('/') if p]
                    if len(parts) >= 2:
                        return f"youtube:{parts[1]}"
            elif "youtu.be" in netloc:
                vid = parsed.path.strip("/").split("/")[0]
                if vid:
                    return f"youtube:{vid}"

            # Spotify track ID (регистрозависимый Base62!)
            elif "spotify.com" in netloc:
                sp_match = _SPOTIFY_TRACK_RE.search(parsed.path)
                if sp_match:
                    return f"spotify:{sp_match.group(1)}"

            # Apple Music track ID
            elif "apple.com" in netloc:
                qs = urllib.parse.parse_qs(parsed.query)
                if "i" in qs and qs["i"]:
                    return f"applemusic:{qs['i'][0]}"
                m_path = _APPLE_PATH_RE.search(parsed.path)
                if m_path:
                    return f"applemusic:{m_path.group(1)}"
                m_id = _APPLE_ID_RE.search(parsed.path)
                if m_id:
                    return f"applemusic:{m_id.group(1)}"
                m_digits = _APPLE_DIGITS_RE.search(parsed.path)
                if m_digits:
                    return f"applemusic:{m_digits.group(1)}"

            # Yandex Music track ID
            elif "music.yandex." in netloc or "yandex." in netloc:
                m_track = _YANDEX_TRACK_RE.search(parsed.path)
                if m_track:
                    return f"yandex:{m_track.group(1)}"
                qs = urllib.parse.parse_qs(parsed.query)
                if "track" in qs and qs["track"]:
                    return f"yandex:{qs['track'][0]}"

            # VK Music audio ID
            elif "vk.com" in netloc or "vk.ru" in netloc:
                m_vk = _VK_AUDIO_RE.search(parsed.path + "?" + parsed.query)
                if m_vk:
                    return f"vk:{m_vk.group(1)}_{m_vk.group(2)}"

            # Общий случай для URL: scheme и host в lowercase, путь с сохранением регистра
            clean_url = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{parsed.path}".rstrip("/")
            return clean_url
        except Exception:
            return q.split("?")[0].rstrip("/")

    # Для текстовых запросов: нормализация символов, длинных тире и пробелов
    q = q.replace("—", "-").replace("–", "-").replace("−", "-").replace("_", " ")
    q = " ".join(q.split()).lower()
    return q


def build_variant_cache_key(base_key: str, variant: str = "original") -> str:
    """Формирует ключ кэша с изолированным суффиксом варианта/модификатора."""
    if "#var=" in base_key:
        return base_key
    norm_var = variant.strip().lower() if variant else "original"
    if norm_var and norm_var != "original":
        return f"{base_key}#var={norm_var}"
    return base_key


def _get_cached_track_l2(key: str) -> Optional[Dict[str, Any]]:
    """Прямой поиск по предварительно нормализованному ключу в L2 SQLite."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT file_id, title, artist, duration, variant FROM tracks_cache WHERE query_key = ?",
                (key,)
            )
            row = cursor.fetchone()
            if row:
                res = dict(row)
                _L1_CACHE.set(key, res)
                return res
    except Exception:
        pass
    return None


def get_cached_track(query: str, variant: str = "original") -> Optional[Dict[str, Any]]:
    """
    Проверяет наличие аудиофайла в двухуровневом кэше:
    L1 (RAM) -> мгновенный возврат (< 0.05 мс)
    L2 (SQLite WAL) -> быстрый поиск по первичному ключу.
    """
    norm = normalize_cache_key(query)
    key = build_variant_cache_key(norm, variant)

    # L1: Проверка в оперативной памяти
    mem_cached = _L1_CACHE.get(key)
    if mem_cached:
        return mem_cached

    # L2: Проверка в SQLite
    return _get_cached_track_l2(key)


async def get_cached_track_async(query: str, variant: str = "original") -> Optional[Dict[str, Any]]:
    """Асинхронная версия проверки кэша: L1 в RAM (синхронно), L2 в отдельном потоке без повторной нормализации."""
    norm = normalize_cache_key(query)
    key = build_variant_cache_key(norm, variant)
    mem_cached = _L1_CACHE.get(key)
    if mem_cached:
        return mem_cached
    return await asyncio.to_thread(_get_cached_track_l2, key)


def _prepare_cache_row(query: str, file_id: str, title: str, artist: str, duration: int, variant: str = "original") -> Optional[Tuple[str, Dict[str, Any]]]:
    norm_key = normalize_cache_key(query)
    is_url = norm_key.startswith(("http://", "https://", "youtube:", "spotify:", "applemusic:", "yandex:", "vk:", "soundcloud:"))

    # Запрет загрязнения кэша неоднозначными однословными запросами без артиста
    if not is_url and "-" not in norm_key and len(norm_key.split()) <= 1:
        if artist and title:
            canonical_q = f"{artist} - {title}"
            norm_key = normalize_cache_key(canonical_q)
        else:
            return None

    key = build_variant_cache_key(norm_key, variant)
    item = {
        "file_id": file_id,
        "title": title,
        "artist": artist,
        "duration": duration,
        "variant": variant
    }
    return key, item


def save_cached_track(query: str, file_id: str, title: str, artist: str, duration: int, variant: str = "original"):
    """
    Сохраняет Telegram file_id скачанного трека в L1 RAM и L2 SQLite.
    Защита от кэширования single-word non-authoritative запросов (например 'creep').
    """
    prepared = _prepare_cache_row(query, file_id, title, artist, duration, variant)
    if not prepared:
        return
    key, item = prepared
    now = datetime.datetime.now()
    _L1_CACHE.set(key, item)

    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO tracks_cache (query_key, file_id, title, artist, duration, created_at, variant)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (key, file_id, title, artist, duration, now, variant))
            conn.commit()
    except Exception:
        pass


def save_cached_tracks_batch(entries: Sequence[Tuple[str, str, str, str, int, str]]):
    """Сохраняет пачку ключей кэша в L1 RAM и в одной транзакции SQLite."""
    rows = []
    now = datetime.datetime.now()
    seen_keys = set()
    for query, file_id, title, artist, duration, variant in entries:
        prepared = _prepare_cache_row(query, file_id, title, artist, duration, variant)
        if not prepared:
            continue
        key, item = prepared
        if key in seen_keys:
            continue
        seen_keys.add(key)
        _L1_CACHE.set(key, item)
        rows.append((key, file_id, title, artist, duration, now, variant))

    if not rows:
        return

    try:
        with get_db_connection() as conn:
            conn.executemany("""
                INSERT OR REPLACE INTO tracks_cache (query_key, file_id, title, artist, duration, created_at, variant)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, rows)
            conn.commit()
    except Exception:
        pass


async def save_cached_track_async(query: str, file_id: str, title: str, artist: str, duration: int, variant: str = "original"):
    """Асинхронное сохранение трека в кэш без блокировки event loop."""
    await asyncio.to_thread(save_cached_track, query, file_id, title, artist, duration, variant)


async def save_cached_tracks_batch_async(entries: Sequence[Tuple[str, str, str, str, int, str]]):
    """Асинхронное пакетное сохранение нескольких ключей кэша одной транзакцией."""
    await asyncio.to_thread(save_cached_tracks_batch, entries)


def delete_cached_track(query: str, variant: str = "original"):
    """Удаляет трек из L1 (RAM) и L2 (SQLite) кэша при обнаружении несоответствия."""
    norm_key = normalize_cache_key(query)
    key = build_variant_cache_key(norm_key, variant)
    _L1_CACHE.pop(key, None)
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM tracks_cache WHERE query_key = ?", (key,))
            conn.commit()
    except Exception:
        pass


async def delete_cached_track_async(query: str, variant: str = "original"):
    """Асинхронное удаление трека из кэша без блокировки event loop."""
    await asyncio.to_thread(delete_cached_track, query, variant)


def invalidate_cached_file_id(file_id: str) -> int:
    """Удаляет из L1 и L2 кэша все записи с данным file_id при ошибке Telegram (expired/invalid file_id)."""
    _L1_CACHE.evict_file_id(file_id)
    count = 0
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM tracks_cache WHERE file_id = ?", (file_id,))
            count = cursor.rowcount
            conn.commit()
    except Exception:
        pass
    return count


async def invalidate_cached_file_id_async(file_id: str) -> int:
    """Асинхронная инвалидация file_id."""
    return await asyncio.to_thread(invalidate_cached_file_id, file_id)


def search_cached_tracks(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """
    Поиск треков в кэше по частичному совпадению названия или исполнителя.
    Используется для быстрого ответа в Telegram Inline Mode.
    """
    clean_q = _NON_WORD_RE.sub(' ', query.lower()).strip()
    if not clean_q:
        return []
    words = clean_q.split()
    conditions = []
    params: List[Any] = []
    for w in words:
        pat = f"%{w}%"
        conditions.append("(LOWER(title) LIKE ? OR LOWER(artist) LIKE ? OR LOWER(query_key) LIKE ?)")
        params.extend([pat, pat, pat])

    where_clause = " AND ".join(conditions)
    params.append(limit)

    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT file_id, title, artist, duration, variant, query_key "
                f"FROM tracks_cache WHERE ({where_clause}) AND variant = 'original' "
                f"ORDER BY created_at DESC LIMIT ?",
                tuple(params)
            )
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logger.warning("Ошибка поиска в tracks_cache: %s", e)
        return []


async def search_cached_tracks_async(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Асинхронный поиск треков в кэше для Inline Mode."""
    return await asyncio.to_thread(search_cached_tracks, query, limit)


def register_user(
    user_id: int,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    full_name: Optional[str] = None
) -> bool:
    """
    Регистрирует нового пользователя или обновляет chat_id/метаданные существующего.
    Вызывается ТОЛЬКО при команде /start.
    Гарантирует немедленную атомарную запись в SQLite до ответа пользователю.
    Возвращает True, если зарегистрирован новый пользователь, False если пользователь уже был в базе.
    """
    if chat_id is None:
        chat_id = user_id
    now = datetime.datetime.now()
    is_new = False
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
            if row:
                cursor.execute("""
                    UPDATE users
                    SET chat_id = COALESCE(?, chat_id),
                        last_seen = ?,
                        username = COALESCE(?, username),
                        full_name = COALESCE(?, full_name)
                    WHERE user_id = ?
                """, (chat_id, now, username, full_name, user_id))
            else:
                try:
                    cursor.execute("""
                        INSERT INTO users (user_id, chat_id, username, full_name, first_seen, last_seen, downloads_count, tags_edited_count)
                        VALUES (?, ?, ?, ?, ?, ?, 0, 0)
                    """, (user_id, chat_id, username, full_name, now, now))
                    is_new = True
                except sqlite3.IntegrityError:
                    cursor.execute("""
                        UPDATE users
                        SET chat_id = COALESCE(?, chat_id),
                            last_seen = ?,
                            username = COALESCE(?, username),
                            full_name = COALESCE(?, full_name)
                        WHERE user_id = ?
                    """, (chat_id, now, username, full_name, user_id))
                    is_new = False
            conn.commit()
    except Exception as e:
        logger.error("Ошибка при регистрации пользователя %s: %s", user_id, e)
    return is_new


async def register_user_async(
    user_id: int,
    chat_id: Optional[int] = None,
    username: Optional[str] = None,
    full_name: Optional[str] = None
) -> bool:
    """Асинхронная обёртка для немедленной регистрации пользователя."""
    return await asyncio.to_thread(register_user, user_id, chat_id, username, full_name)


def is_user_registered(user_id: int) -> bool:
    """Проверяет, зарегистрирован ли пользователь в таблице users."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM users WHERE user_id = ?", (user_id,))
            return cursor.fetchone() is not None
    except Exception:
        return False


async def is_user_registered_async(user_id: int) -> bool:
    """Асинхронная проверка регистрации пользователя."""
    return await asyncio.to_thread(is_user_registered, user_id)


def log_user_activity(user_id: int, username: Optional[str] = None, full_name: Optional[str] = None):
    """
    Обновляет время последней активности (last_seen) существующего зарегистрированного пользователя.
    НЕ создаёт новую запись в users, если пользователь не был зарегистрирован через /start.
    """
    now = datetime.datetime.now()
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                UPDATE users
                SET last_seen = ?,
                    username = COALESCE(?, username),
                    full_name = COALESCE(?, full_name)
                WHERE user_id = ?
            """, (now, username, full_name, user_id))
            conn.commit()
    except Exception as e:
        logger.warning("Ошибка обновления активности пользователя %s: %s", user_id, e)


async def log_user_activity_async(user_id: int, username: Optional[str] = None, full_name: Optional[str] = None):
    """Асинхронное логирование активности пользователя."""
    await asyncio.to_thread(log_user_activity, user_id, username, full_name)


def increment_user_download(user_id: int):
    """Увеличивает счетчик скачанных треков у пользователя."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET downloads_count = downloads_count + 1 WHERE user_id = ?", (user_id,))
            conn.commit()
    except Exception:
        pass


async def increment_user_download_async(user_id: int):
    """Асинхронное инкрементирование счетчика скачиваний."""
    await asyncio.to_thread(increment_user_download, user_id)


def increment_user_tag_edit(user_id: int):
    """Увеличивает счетчик отредактированных тегов у пользователя."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("UPDATE users SET tags_edited_count = tags_edited_count + 1 WHERE user_id = ?", (user_id,))
            conn.commit()
    except Exception:
        pass


async def increment_user_tag_edit_async(user_id: int):
    """Асинхронное инкрементирование счетчика тегов."""
    await asyncio.to_thread(increment_user_tag_edit, user_id)


def get_bot_stats() -> Dict[str, Any]:
    """Возвращает сводную статистику по пользователям и активности."""
    now = datetime.datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - datetime.timedelta(days=7)

    with get_db_connection() as conn:
        cursor = conn.cursor()

        # 1. Общее количество зарегистрированных пользователей
        cursor.execute("SELECT COUNT(*) FROM users")
        total_users = cursor.fetchone()[0]

        # 2. Активные сегодня (использует индекс idx_users_last_seen)
        cursor.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (today_start,))
        active_today = cursor.fetchone()[0]

        # 3. Активные за 7 дней
        cursor.execute("SELECT COUNT(*) FROM users WHERE last_seen >= ?", (week_start,))
        active_week = cursor.fetchone()[0]

        # 4. Всего скачано треков
        cursor.execute("SELECT SUM(downloads_count), SUM(tags_edited_count) FROM users")
        row = cursor.fetchone()
        total_downloads = row[0] or 0
        total_tags_edited = row[1] or 0

        # 5. Топ 5 активных по скачиваниям (не фильтруется по времени активности, сохраняет историю)
        cursor.execute("""
            SELECT user_id, chat_id, username, full_name, downloads_count, tags_edited_count, last_seen
            FROM users
            WHERE downloads_count > 0 OR tags_edited_count > 0
            ORDER BY downloads_count DESC, tags_edited_count DESC
            LIMIT 5
        """)
        top_users = [dict(r) for r in cursor.fetchall()]

        # 6. Последние 5 зарегистрированных (строго по дате регистрации first_seen DESC)
        cursor.execute("""
            SELECT user_id, chat_id, username, full_name, first_seen, downloads_count
            FROM users
            ORDER BY first_seen DESC
            LIMIT 5
        """)
        recent_users = [dict(r) for r in cursor.fetchall()]

        return {
            "total_users": total_users,
            "active_today": active_today,
            "active_week": active_week,
            "total_downloads": total_downloads,
            "total_tags_edited": total_tags_edited,
            "top_users": top_users,
            "recent_users": recent_users
        }


async def get_bot_stats_async() -> Dict[str, Any]:
    """Асинхронное получение статистики."""
    return await asyncio.to_thread(get_bot_stats)


def get_all_broadcast_chat_ids() -> List[int]:
    """
    Возвращает список chat_id всех зарегистрированных пользователей из таблицы users для рассылки.
    Если chat_id не заполнен (старые записи), используется user_id.
    """
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COALESCE(chat_id, user_id) FROM users")
        return [row[0] for row in cursor.fetchall() if row[0] is not None]


async def get_all_broadcast_chat_ids_async() -> List[int]:
    """Асинхронное получение списка chat_id для рассылки."""
    return await asyncio.to_thread(get_all_broadcast_chat_ids)


def get_all_user_ids() -> List[int]:
    """Возвращает список ID всех зарегистрированных пользователей (chat_id для рассылки)."""
    return get_all_broadcast_chat_ids()


async def get_all_user_ids_async() -> List[int]:
    """Асинхронное получение ID всех зарегистрированных пользователей."""
    return await asyncio.to_thread(get_all_user_ids)


_INLINE_MEM_CACHE = LRUMemoryCache(maxsize=1000, ttl_seconds=86400)


def save_inline_candidate(
    cand_id: str,
    target: str,
    title: str,
    artist: str,
    album: Optional[str],
    duration: int,
    thumbnail_url: Optional[str]
):
    """Сохраняет метаданные кандидата inline-поиска в RAM и SQLite."""
    data = {
        "id": cand_id,
        "target": target,
        "title": title,
        "artist": artist,
        "album": album,
        "duration": duration,
        "thumbnail_url": thumbnail_url,
    }
    _INLINE_MEM_CACHE.set(cand_id, data)
    global _inline_write_counter
    try:
        now = datetime.datetime.now()
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT OR REPLACE INTO inline_candidates (id, target, title, artist, album, duration, thumbnail_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (cand_id, target, title, artist, album, duration, thumbnail_url, now))
            _inline_write_counter += 1
            if _inline_write_counter % 100 == 0:
                cutoff = now - datetime.timedelta(hours=24)
                cursor.execute("DELETE FROM inline_candidates WHERE created_at < ?", (cutoff,))
            conn.commit()
    except Exception as e:
        logger.warning("Не удалось сохранить inline-кандидата в SQLite: %s", e)


async def save_inline_candidate_async(
    cand_id: str,
    target: str,
    title: str,
    artist: str,
    album: Optional[str],
    duration: int,
    thumbnail_url: Optional[str]
):
    """Асинхронное сохранение кандидата inline-поиска."""
    await asyncio.to_thread(save_inline_candidate, cand_id, target, title, artist, album, duration, thumbnail_url)


def get_inline_candidate(cand_id: str) -> Optional[Dict[str, Any]]:
    """Получает метаданные кандидата inline-поиска по ID из RAM или SQLite."""
    cached = _INLINE_MEM_CACHE.get(cand_id)
    if cached:
        return cached
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, target, title, artist, album, duration, thumbnail_url FROM inline_candidates WHERE id = ?",
                (cand_id,)
            )
            row = cursor.fetchone()
            if row:
                res = dict(row)
                _INLINE_MEM_CACHE.set(cand_id, res)
                return res
    except Exception as e:
        logger.warning("Ошибка чтения inline-кандидата из SQLite: %s", e)
    return None


async def get_inline_candidate_async(cand_id: str) -> Optional[Dict[str, Any]]:
    """Асинхронное получение кандидата inline-поиска."""
    cached = _INLINE_MEM_CACHE.get(cand_id)
    if cached:
        return cached
    return await asyncio.to_thread(get_inline_candidate, cand_id)


# ============================================================================
# ЛИЧНАЯ ИСТОРИЯ ПОЛЬЗОВАТЕЛЯ (/history, максимум 20 записей на пользователя)
# ============================================================================

USER_HISTORY_MAX_ITEMS = 20


def save_user_history(
    user_id: int,
    file_id: str,
    title: str,
    artist: str,
    duration: int = 0,
) -> None:
    """Сохраняет трек в личную историю пользователя и обрезает историю до последних 20 записей."""
    if not user_id or not file_id:
        return
    now = datetime.datetime.now()
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            # Удаляем предыдущий дубликат того же file_id у этого пользователя, чтобы поднять трек наверх
            cursor.execute(
                "DELETE FROM user_history WHERE user_id = ? AND file_id = ?",
                (user_id, file_id),
            )
            cursor.execute(
                """
                INSERT INTO user_history (user_id, file_id, title, artist, duration, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, file_id, title or "Unknown Track", artist or "Unknown Artist", int(duration or 0), now),
            )
            cursor.execute(
                """
                DELETE FROM user_history
                WHERE user_id = ?
                  AND id NOT IN (
                      SELECT id FROM user_history
                      WHERE user_id = ?
                      ORDER BY created_at DESC, id DESC
                      LIMIT ?
                  )
                """,
                (user_id, user_id, USER_HISTORY_MAX_ITEMS),
            )
            conn.commit()
    except Exception as e:
        logger.warning("Ошибка сохранения user_history для %s: %s", user_id, e)


async def save_user_history_async(
    user_id: int,
    file_id: str,
    title: str,
    artist: str,
    duration: int = 0,
) -> None:
    """Асинхронное сохранение записи в личную историю пользователя."""
    await asyncio.to_thread(save_user_history, user_id, file_id, title, artist, duration)


def get_user_history(user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    """Возвращает последние limit треков пользователя (от новых к старым)."""
    if not user_id:
        return []
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, user_id, file_id, title, artist, duration, created_at
                FROM user_history
                WHERE user_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            )
            return [dict(r) for r in cursor.fetchall()]
    except Exception as e:
        logger.warning("Ошибка чтения user_history для %s: %s", user_id, e)
        return []


async def get_user_history_async(user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
    """Асинхронное чтение личной истории пользователя."""
    return await asyncio.to_thread(get_user_history, user_id, limit)


def get_user_history_item(history_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    """Возвращает конкретную запись истории пользователя по id."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, user_id, file_id, title, artist, duration, created_at
                FROM user_history
                WHERE id = ? AND user_id = ?
                """,
                (history_id, user_id),
            )
            row = cursor.fetchone()
            return dict(row) if row else None
    except Exception as e:
        logger.warning("Ошибка чтения записи user_history #%s: %s", history_id, e)
        return None


async def get_user_history_item_async(history_id: int, user_id: int) -> Optional[Dict[str, Any]]:
    """Асинхронное получение одной записи истории."""
    return await asyncio.to_thread(get_user_history_item, history_id, user_id)


def delete_user_history_by_file_id(file_id: str) -> int:
    """Удаляет устаревшие записи истории с протухшим file_id."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM user_history WHERE file_id = ?", (file_id,))
            count = cursor.rowcount
            conn.commit()
            return count
    except Exception:
        return 0


async def delete_user_history_by_file_id_async(file_id: str) -> int:
    return await asyncio.to_thread(delete_user_history_by_file_id, file_id)


# ============================================================================
# СЛУЖЕБНЫЕ МЕТАДАННЫЕ ПРИЛОЖЕНИЯ (app_meta: last_announced_version и др.)
# ============================================================================

def get_app_meta(key: str) -> Optional[str]:
    """Читает строковое значение из таблицы app_meta."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM app_meta WHERE key = ?", (key,))
            row = cursor.fetchone()
            return str(row[0]) if row else None
    except Exception as e:
        logger.debug("Ошибка чтения app_meta[%s]: %s", key, e)
        return None


async def get_app_meta_async(key: str) -> Optional[str]:
    return await asyncio.to_thread(get_app_meta, key)


def set_app_meta(key: str, value: str) -> None:
    """Сохраняет строковое значение в таблицу app_meta."""
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            conn.commit()
    except Exception as e:
        logger.warning("Ошибка записи app_meta[%s]: %s", key, e)


async def set_app_meta_async(key: str, value: str) -> None:
    await asyncio.to_thread(set_app_meta, key, value)
