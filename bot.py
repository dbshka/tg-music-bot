import asyncio
import logging
import socket
import sys
import time
import shutil
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import BotCommand

from aiogram.fsm.storage.memory import MemoryStorage

from config import (
    BOT_TOKEN,
    PROXY,
    CUSTOM_API_SERVER,
    DOWNLOADS_DIR,
    BOT_VERSION,
    get_cookies_info,
    get_sanitized_proxy_info,
)
from services.changelog import announce_update_if_needed
from services.database import init_db, close_db_connections
from services.http_client import close_shared_session
from services.vless_proxy import start_vless_proxy, stop_vless_proxy
from handlers.admin import router as admin_router
from handlers.browse import router as browse_router
from handlers.music import router as music_router
from handlers.tag_editor import router as tag_editor_router
from handlers.inline import router as inline_router
from handlers.donate import router as donate_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger(__name__)


class IPv4AiohttpSession(AiohttpSession):
    """
    Кастомная сессия aiohttp, принудительно использующая IPv4.
    Предотвращает зависание и ошибку 'Превышен таймаут семафора' (WinError 121) в Windows.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._connector_init["family"] = socket.AF_INET


async def start_healthcheck_server(port: int = 7860):
    """
    Легковесный веб-сервер для Hugging Face / Render / Koyeb.
    Позволяет пинговать бота внешними сервисами (UptimeRobot, cron-job.org),
    чтобы бесплатный хостинг не усыплял контейнер.
    """
    from aiohttp import web
    import os

    async def handle_ping(request):
        return web.Response(text="Сервис работает.", content_type="text/plain")


    app = web.Application()
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)

    runner = web.AppRunner(app)
    await runner.setup()
    server_port = int(os.getenv("PORT", port))
    try:
        site = web.TCPSite(runner, "0.0.0.0", server_port)
        await site.start()
        logger.info("Веб-сервер healthcheck запущен на порту %s", server_port)
        return runner
    except Exception as e:
        logger.warning("Не удалось запустить веб-сервер healthcheck: %s", e)
        return None



async def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        logger.error(
            "Токен бота не задан!\n"
            "Пожалуйста, откройте файл .env и укажите токен от @BotFather в строке BOT_TOKEN=..."
        )
        return

    # Настройка сессии (IPv4 + поддержка Proxy / Custom API Server)
    api_server = TelegramAPIServer.from_base(CUSTOM_API_SERVER) if CUSTOM_API_SERVER else TelegramAPIServer.from_base("https://api.telegram.org")
    
    session_kwargs = {
        "api": api_server
    }
    if PROXY:
        logger.info("Используется прокси: %s", get_sanitized_proxy_info(PROXY))
        session_kwargs["proxy"] = PROXY

    session = IPv4AiohttpSession(**session_kwargs)

    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(storage=MemoryStorage())

    # Инициализация базы данных SQLite
    init_db()

    # Регистрация обработчиков (admin_router, tag_editor_router, inline_router, donate_router, browse_router перед music_router)
    dp.include_router(admin_router)
    dp.include_router(tag_editor_router)
    dp.include_router(inline_router)
    dp.include_router(donate_router)
    dp.include_router(browse_router)
    dp.include_router(music_router)

    logger.info(f"Бот запускается (v{BOT_VERSION})...")

    # Проверка статуса cookies для YouTube
    cookie_info = get_cookies_info()
    if cookie_info["active"]:
        if cookie_info.get("is_authenticated"):
            logger.info(
                "🍪 Cookies активны и авторизованы: %s (%d байт, %d кук)",
                cookie_info["path"],
                cookie_info["size"],
                cookie_info["cookie_count"]
            )
        else:
            logger.warning(
                "⚠️ Cookies активны (%d байт, %d кук), но в них НЕТ сессии авторизации Google (отсутствует LOGIN_INFO / SAPISID). "
                "Это гостевой экспорт! На серверных IP (Render/AWS) YouTube требует вход под аккаунтом Google. "
                "Экспортируйте cookies.txt из браузера с активным входом в YouTube.",
                cookie_info["size"],
                cookie_info["cookie_count"]
            )
    else:
        logger.warning(
            "⚠️ Cookies НЕ обнаружены! На сервере Render YouTube может требовать авторизацию (Sign in to confirm you're not a bot). "
            "Рекомендуется добавить Secret File 'cookies.txt' в панели Render (Environment -> Secret Files)."
        )

    # Очистка папки downloads от старых временных файлов (старше 30 минут)
    try:
        now_ts = time.time()
        for item in DOWNLOADS_DIR.iterdir():
            try:
                if now_ts - item.stat().st_mtime > 1800:
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass

    # Запуск фонового веб-сервера ДО инициализации прокси/Telegram, чтобы Render healthcheck отвечал мгновенно
    runner = await start_healthcheck_server()

    # Запуск VLESS / Happ VPN прокси в отдельном потоке (если задана переменная VLESS_URL)
    vless_proc = await asyncio.to_thread(start_vless_proxy)

    try:
        # Сброс висящих обновлений
        await bot.delete_webhook(drop_pending_updates=True)
        bot_user = await bot.get_me()
        logger.info("✅ Бот успешно подключен к Telegram как @%s!", bot_user.username)

        try:
            bot_description = (
                "Поиск и загрузка музыки в MP3.\n\n"
                "Отправьте ссылку на трек или напишите:\n"
                "Исполнитель — Название\n\n"
                "Если исполнителей несколько, укажите их через запятую:\n"
                "Исполнитель 1, Исполнитель 2 — Название\n\n"
                "Поддерживаемые платформы:\n"
                "• Spotify\n"
                "• Apple Music\n"
                "• YouTube\n"
                "• SoundCloud\n"
                "• Яндекс Музыка\n\n"
                "Формат аудио: MP3."
            )
            await asyncio.gather(
                bot.set_my_commands([
                    BotCommand(command="start", description="Главное меню"),
                    BotCommand(command="search", description="Поиск трека"),
                    BotCommand(command="history", description="История треков"),
                    BotCommand(command="whatsnew", description="Что нового"),
                    BotCommand(command="donate", description="Поддержать проект"),
                    BotCommand(command="cancel", description="Отменить действие"),
                    BotCommand(command="help", description="Как пользоваться"),
                ]),
                bot.set_my_description(description=bot_description),
                bot.set_my_short_description(
                    short_description="Поиск и загрузка треков из Spotify, Apple Music, YouTube, SoundCloud и Яндекс Музыки в MP3."
                ),
                return_exceptions=True,
            )
        except Exception as e:
            logger.debug("Не удалось обновить меню команд и описание: %s", e)

        announce_task = asyncio.create_task(announce_update_if_needed(bot, delay_sec=2.0))
        try:
            await dp.start_polling(bot)
        finally:
            if not announce_task.done():
                announce_task.cancel()
                try:
                    await announce_task
                except (asyncio.CancelledError, Exception):
                    pass

    except TelegramNetworkError as e:
        logger.error(
            "\n" + "=" * 65 + "\n"
            "❌ ОШИБКА СЕТИ: Не удалось подключиться к серверам Telegram (api.telegram.org)!\n\n"
            "Причина: Ваш интернет-провайдер блокирует прямые запросы к Telegram Bot API\n"
            "(ошибка соединения / таймаут семафора WinError 121).\n\n"
            "КАК РЕШИТЬ (выберите удобный вариант):\n"
            "1. Включите любой рабочий VPN на компьютере.\n"
            "2. Либо настройте локальный прокси в файле .env:\n"
            "   PROXY=socks5://127.0.0.1:10808   (или порт вашего клиента)\n"
            "   PROXY=http://127.0.0.1:10809\n"
            "3. Либо укажите зеркало / обратный прокси Telegram API в файле .env:\n"
            "   CUSTOM_API_SERVER=https://ваш-реверс-прокси\n"
            "=" * 65
        )
    except Exception as e:
        logger.exception("Непредвиденная ошибка при работе бота: %s", e)
    finally:
        stop_vless_proxy()
        close_db_connections()
        if runner:
            await runner.cleanup()
        await close_shared_session()
        await bot.session.close()



if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Бот остановлен.")
