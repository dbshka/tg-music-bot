import os
from pathlib import Path
from typing import Optional
from dotenv import load_dotenv

# Загрузка переменных из .env
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
    # Разрешаем запуск без токена только для проверочных скриптов
    pass

BASE_DIR = Path(__file__).resolve().parent
DOWNLOADS_DIR = BASE_DIR / "downloads"
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

# Максимальный размер файла для Telegram Bot API (50 МБ)
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024

# Битрейт аудио по умолчанию (кбит/с)
DEFAULT_AUDIO_BITRATE = os.getenv("AUDIO_BITRATE", "192")
BOT_VERSION = "3.1.1"
AUTO_ANNOUNCE_UPDATE = os.getenv("AUTO_ANNOUNCE_UPDATE", "1").strip().lower() not in ("0", "false", "no", "off")

# Настройки прокси или зеркала Telegram Bot API (актуально при блокировках провайдером)
PROXY = os.getenv("PROXY")
# Отдельный прокси для YouTube и иностранных сервисов (поддерживает HTTP/HTTPS/SOCKS5), с fallback на общий PROXY
YOUTUBE_PROXY = os.getenv("YOUTUBE_PROXY") or PROXY
# Российский прокси для региональных сервисов (Яндекс Музыка, ВКонтакте)
RUSSIAN_PROXY = os.getenv("RUSSIAN_PROXY")
# VLESS / Happ VPN ссылка или подписка для автоматического локального SOCKS5-прокси через sing-box
VLESS_URL = os.getenv("VLESS_URL") or os.getenv("YOUTUBE_VLESS_URL")
VLESS_RU_URL = os.getenv("VLESS_RU_URL") or os.getenv("RUSSIAN_VLESS_URL")

# Токены авторизации для расширенного доступа к региональным сервисам
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN")
VK_TOKEN = os.getenv("VK_TOKEN")


def get_sanitized_proxy_info(proxy_url: Optional[str]) -> str:
    """Возвращает безопасную строку описания прокси без учетных данных (логина и пароля)."""
    if not proxy_url:
        return "none"
    try:
        import urllib.parse
        parsed = urllib.parse.urlparse(proxy_url)
        scheme = parsed.scheme or "http"
        host = parsed.hostname or "unknown"
        port = f":{parsed.port}" if parsed.port else ""
        auth_note = " (authenticated)" if (parsed.username or parsed.password) else ""
        return f"{scheme}://{host}{port}{auth_note}"
    except Exception:
        return "configured (sanitized)"


CUSTOM_API_SERVER = os.getenv("CUSTOM_API_SERVER")
if CUSTOM_API_SERVER:
    CUSTOM_API_SERVER = CUSTOM_API_SERVER.rstrip("/")

# ID администратора для просмотра статистики, управления и авто-алертов
ADMIN_ID = int(os.getenv("ADMIN_ID", "6874119454"))
_raw_admin_ids = os.getenv("ADMIN_IDS", "").strip()
ADMIN_IDS: list[int] = [ADMIN_ID]
if _raw_admin_ids:
    for _aid in _raw_admin_ids.split(","):
        _aid = _aid.strip()
        if _aid.lstrip("-").isdigit():
            _parsed_aid = int(_aid)
            if _parsed_aid not in ADMIN_IDS:
                ADMIN_IDS.append(_parsed_aid)

# Настройки авто-алертов и пакетной загрузки (Render Free)
ALERT_FAILURE_THRESHOLD = max(1, int(os.getenv("ALERT_FAILURE_THRESHOLD", "3")))
ALERT_COOLDOWN_SECONDS = max(60, int(os.getenv("ALERT_COOLDOWN_SECONDS", "1800")))
MAX_BATCH_TRACKS = max(1, int(os.getenv("MAX_BATCH_TRACKS", "30")))
_raw_storage = os.getenv("STORAGE_CHANNEL_ID", "").strip().strip("'\"")
if _raw_storage:
    try:
        STORAGE_CHANNEL_ID = int(_raw_storage)
    except ValueError:
        STORAGE_CHANNEL_ID = _raw_storage
else:
    STORAGE_CHANNEL_ID = None
_custom_db = os.getenv("DB_PATH")
if _custom_db:
    DB_PATH = Path(_custom_db)
else:
    DB_PATH = BASE_DIR / "bot_database.db"

# Настройки постоянного хранилища и кэша Cloudflare D1
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_D1_DATABASE_ID = os.getenv("CLOUDFLARE_D1_DATABASE_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
SEARCH_CACHE_TTL_SECONDS = int(os.getenv("SEARCH_CACHE_TTL_SECONDS", "43200"))

# Настройки cookies для YouTube (обход блокировок хостинга)
import base64
import tempfile

COOKIES_FILE = Path(tempfile.gettempdir()) / "yt_cookies.txt"

def _setup_cookies() -> Path:
    """
    Ищет cookies во всех возможных источниках:
    1. Каталог Secret Files на Render (/etc/secrets)
    2. Файл cookies.txt в корне проекта
    3. Переменные окружения YOUTUBE_COOKIES_BASE64 и YOUTUBE_COOKIES
    Копирует найденные куки в гарантированно доступный для записи каталог (/tmp),
    чтобы избежать ошибок Read-only file system на Render.
    """
    dest = Path(tempfile.gettempdir()) / "yt_cookies.txt"
    
    # 1. Поиск в Secret Files Render (/etc/secrets)
    secrets_dir = Path("/etc/secrets")
    if secrets_dir.exists():
        print(f"[COOKIES] Обнаружена системная папка Secret Files: {secrets_dir}", flush=True)
        try:
            for item in secrets_dir.iterdir():
                print(f"[COOKIES] Найден секретный файл: {item.name} ({item.stat().st_size} байт)", flush=True)
                if item.is_file() and item.stat().st_size > 30:
                    text = item.read_text(encoding="utf-8", errors="ignore")
                    dest.write_text(text, encoding="utf-8")
                    print(f"[COOKIES] Успешно скопирован {item} -> {dest} ({dest.stat().st_size} байт)", flush=True)
                    return dest
        except Exception as e:
            print(f"[COOKIES] Ошибка при чтении /etc/secrets: {e}", flush=True)

    # 2. Поиск локального cookies.txt в папке проекта
    for name in ["cookies.txt", "cookies"]:
        local_candidate = BASE_DIR / name
        if local_candidate.exists() and local_candidate.stat().st_size > 30:
            try:
                text = local_candidate.read_text(encoding="utf-8", errors="ignore")
                dest.write_text(text, encoding="utf-8")
                print(f"[COOKIES] Скопирован локальный файл {local_candidate} -> {dest} ({dest.stat().st_size} байт)", flush=True)
                return dest
            except Exception as e:
                print(f"[COOKIES] Ошибка при копировании {local_candidate}: {e}", flush=True)

    # 3. Переменная YOUTUBE_COOKIES_BASE64
    raw_b64 = os.getenv("YOUTUBE_COOKIES_BASE64")
    if raw_b64:
        try:
            decoded = base64.b64decode(raw_b64.strip()).decode("utf-8")
            dest.write_text(decoded.strip(), encoding="utf-8")
            print(f"[COOKIES] Успешно загружены cookies из YOUTUBE_COOKIES_BASE64 ({dest.stat().st_size} байт)", flush=True)
            return dest
        except Exception as e:
            print(f"[COOKIES] Ошибка декодирования YOUTUBE_COOKIES_BASE64: {e}", flush=True)

    # 4. Переменная YOUTUBE_COOKIES
    raw_env = os.getenv("YOUTUBE_COOKIES")
    if raw_env:
        try:
            cleaned = raw_env.replace("\\n", "\n").replace("\\t", "\t").strip()
            if cleaned.startswith("IyBOZXRzY2FwZQ") or (len(cleaned) > 100 and " " not in cleaned and "\n" not in cleaned):
                try:
                    cleaned = base64.b64decode(cleaned).decode("utf-8")
                except Exception:
                    pass
            dest.write_text(cleaned, encoding="utf-8")
            print(f"[COOKIES] Успешно загружены cookies из YOUTUBE_COOKIES ({dest.stat().st_size} байт)", flush=True)
            return dest
        except Exception as e:
            print(f"[COOKIES] Ошибка записи YOUTUBE_COOKIES: {e}", flush=True)

    print("[COOKIES] Файл cookies не найден ни в одном из источников.", flush=True)
    return dest

COOKIES_FILE = _setup_cookies()

_COOKIES_INFO_CACHE: Optional[tuple] = None


def get_cookies_info() -> dict:
    """Возвращает актуальную информацию о cookies с кэшированием по (path, mtime_ns, size)."""
    global _COOKIES_INFO_CACHE
    target = COOKIES_FILE
    try:
        st = target.stat()
    except OSError:
        st = None

    # Если в первый раз не нашлось, повторно проверим
    if st is None or st.st_size < 30:
        target = _setup_cookies()
        try:
            st = target.stat()
        except OSError:
            st = None

    if st is not None and st.st_size > 30:
        cache_sig = (str(target), st.st_mtime_ns, st.st_size)
        if _COOKIES_INFO_CACHE is not None and _COOKIES_INFO_CACHE[0] == cache_sig:
            return dict(_COOKIES_INFO_CACHE[1])
        try:
            content = target.read_text(encoding="utf-8", errors="ignore")
            lines = [l for l in content.splitlines() if l.strip() and not l.startswith("#")]
            has_auth = any(token in content for token in ("LOGIN_INFO", "SAPISID", "__Secure-1PSID", "__Secure-3PSID"))
            info = {
                "active": True,
                "path": str(target),
                "size": st.st_size,
                "cookie_count": len(lines),
                "is_authenticated": has_auth
            }
            _COOKIES_INFO_CACHE = (cache_sig, info)
            return dict(info)
        except Exception:
            pass
    _COOKIES_INFO_CACHE = None
    return {
        "active": False,
        "path": str(target),
        "size": 0,
        "cookie_count": 0,
        "is_authenticated": False
    }



