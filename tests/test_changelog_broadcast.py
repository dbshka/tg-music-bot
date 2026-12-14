from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

import config
import handlers.browse as browse_handler
import services.changelog as changelog_svc
import services.database as db
import services.persistent_cache as pcache


@pytest.mark.asyncio
async def test_changelog_broadcast_sends_once_per_version_and_skips_restart(tmp_path):
    """Broadcasts on new version to SQLite + D1 users, skips on second start with same version."""
    orig_db = db.DB_PATH
    orig_delay = changelog_svc.BROADCAST_DELAY_SECONDS
    try:
        db.DB_PATH = tmp_path / "changelog.db"
        db.init_db()
        changelog_svc.BROADCAST_DELAY_SECONDS = 0.0

        await db.register_user_async(101, 101, "u1", "User 1")
        await db.register_user_async(102, 102, "u2", "User 2")

        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock()

        with patch.object(config, "AUTO_ANNOUNCE_UPDATE", True), \
             patch.object(config, "BOT_VERSION", "3.1.0"), \
             patch.object(config, "ADMIN_IDS", [9999]), \
             patch.object(changelog_svc, "get_persistent_meta_async", new=AsyncMock(return_value=None)), \
             patch.object(changelog_svc, "set_persistent_meta_async", new=AsyncMock(return_value=True)), \
             patch.object(changelog_svc, "get_all_persistent_chat_ids_async", new=AsyncMock(return_value=[102, 103])):

            # 1st deploy start -> sends to unique [101, 102, 103] + summary to admin [9999]
            res1 = await changelog_svc.announce_update_if_needed(mock_bot, delay_sec=0.0)
            assert res1 == {"version": "3.1.0", "total": 3, "delivered": 3, "unavailable": 0}
            assert await db.get_app_meta_async("last_announced_version") == "3.1.0"

            sent_chat_ids = [call.kwargs["chat_id"] for call in mock_bot.send_message.call_args_list]
            assert sent_chat_ids == [101, 102, 103, 9999]
            assert "v3.1.0" in mock_bot.send_message.call_args_list[0].kwargs["text"]
            assert "Авторассылка обновления v3.1.0" in mock_bot.send_message.call_args_list[-1].kwargs["text"]

            # 2nd restart with same version -> skipped!
            mock_bot.send_message.reset_mock()
            res2 = await changelog_svc.announce_update_if_needed(mock_bot, delay_sec=0.0)
            assert res2 is None
            mock_bot.send_message.assert_not_awaited()
    finally:
        changelog_svc.BROADCAST_DELAY_SECONDS = orig_delay
        db.close_db_connections()
        db.DB_PATH = orig_db


@pytest.mark.asyncio
async def test_changelog_broadcast_skips_when_disabled_or_already_in_d1(tmp_path):
    """Respects AUTO_ANNOUNCE_UPDATE=False and skips if D1 already recorded current version."""
    orig_db = db.DB_PATH
    try:
        db.DB_PATH = tmp_path / "changelog_d1.db"
        db.init_db()
        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock()

        # Disabled flag
        with patch.object(config, "AUTO_ANNOUNCE_UPDATE", False):
            assert await changelog_svc.announce_update_if_needed(mock_bot) is None
            mock_bot.send_message.assert_not_awaited()

        # Already announced in D1 (e.g. fresh Render container with wiped SQLite)
        with patch.object(config, "AUTO_ANNOUNCE_UPDATE", True), \
             patch.object(config, "BOT_VERSION", "3.1.0"), \
             patch.object(changelog_svc, "get_persistent_meta_async", new=AsyncMock(return_value="3.1.0")):
            assert await changelog_svc.announce_update_if_needed(mock_bot) is None
            mock_bot.send_message.assert_not_awaited()
            assert await db.get_app_meta_async("last_announced_version") == "3.1.0"
    finally:
        db.close_db_connections()
        db.DB_PATH = orig_db


@pytest.mark.asyncio
async def test_changelog_broadcast_handles_forbidden_bad_request_and_retry_after(tmp_path):
    """Gracefully skips blocked/unavailable users and retries on TelegramRetryAfter."""
    orig_db = db.DB_PATH
    orig_delay = changelog_svc.BROADCAST_DELAY_SECONDS
    try:
        db.DB_PATH = tmp_path / "changelog_err.db"
        db.init_db()
        changelog_svc.BROADCAST_DELAY_SECONDS = 0.0

        for uid in (201, 202, 203, 204):
            await db.register_user_async(uid, uid, f"u{uid}", f"User {uid}")

        retry_seen = {"203": False}

        async def fake_send_message(chat_id, text, parse_mode=None):
            if chat_id == 201:
                raise TelegramForbiddenError(method=MagicMock(), message="Forbidden: bot was blocked by the user")
            if chat_id == 202:
                raise TelegramBadRequest(method=MagicMock(), message="Bad Request: chat not found")
            if chat_id == 203 and not retry_seen["203"]:
                retry_seen["203"] = True
                raise TelegramRetryAfter(method=MagicMock(), message="Flood control", retry_after=0.01)
            return MagicMock()

        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock(side_effect=fake_send_message)

        with patch.object(config, "AUTO_ANNOUNCE_UPDATE", True), \
             patch.object(config, "BOT_VERSION", "3.1.0"), \
             patch.object(config, "ADMIN_IDS", [9999]), \
             patch.object(changelog_svc, "get_persistent_meta_async", new=AsyncMock(return_value=None)), \
             patch.object(changelog_svc, "set_persistent_meta_async", new=AsyncMock(return_value=True)), \
             patch.object(changelog_svc, "get_all_persistent_chat_ids_async", new=AsyncMock(return_value=[])):

            res = await changelog_svc.announce_update_if_needed(mock_bot, delay_sec=0.0)
            assert res == {"version": "3.1.0", "total": 4, "delivered": 2, "unavailable": 2}
            assert retry_seen["203"] is True
    finally:
        changelog_svc.BROADCAST_DELAY_SECONDS = orig_delay
        db.close_db_connections()
        db.DB_PATH = orig_db


@pytest.mark.asyncio
async def test_whatsnew_command_outputs_version_and_features():
    msg = MagicMock()
    msg.answer = AsyncMock()
    await browse_handler.cmd_whatsnew(msg)
    msg.answer.assert_awaited_once()
    text = msg.answer.call_args.args[0]
    assert f"v{config.BOT_VERSION}" in text
    assert "/history" in text
    assert "Текст" in text
