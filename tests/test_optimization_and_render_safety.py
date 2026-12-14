import asyncio
import io
import os
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from PIL import Image

import bot as bot_module
import config
import services.database as db
import services.downloader as downloader
import services.http_client as http_client
import services.identity as identity
import services.search as search
import services.security as security
import services.vless_proxy as vless_proxy
from handlers.tag_editor import _safe_rmtree_edit_dir


def test_sqlite_thread_local_connection_reused_and_closed(tmp_path):
    """Thread-local SQLite connection is reused within a thread and cleanly closed."""
    orig_path = db.DB_PATH
    try:
        db.DB_PATH = tmp_path / "pool_test.db"
        db.init_db()

        conn1 = db.get_db_connection()
        conn2 = db.get_db_connection()
        assert conn1 is conn2

        # Verify PRAGMA settings tuned for Render 512MB
        mode = conn1.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        mmap_size = conn1.execute("PRAGMA mmap_size").fetchone()[0]
        assert int(mmap_size) == 0

        db.close_db_connections()
        conn3 = db.get_db_connection()
        assert conn3 is not conn1
    finally:
        db.close_db_connections()
        db.DB_PATH = orig_path


@pytest.mark.asyncio
async def test_batch_cache_save_and_yandex_vk_keys(tmp_path):
    """Batch save writes multiple keys in one transaction and preserves yandex/vk/soundcloud prefixes."""
    orig_path = db.DB_PATH
    try:
        db.DB_PATH = tmp_path / "batch_test.db"
        db.init_db()

        fid = "CQACAgIAAxkBAAIBatchTestFileId1234567890"
        await db.save_cached_tracks_batch_async([
            ("yandex:123456", fid, "Track Y", "Artist Y", 200, "original"),
            ("vk:111_222", fid, "Track Y", "Artist Y", 200, "original"),
            ("Artist Y - Track Y", fid, "Track Y", "Artist Y", 200, "original"),
        ])

        for q in ("yandex:123456", "vk:111_222", "Artist Y - Track Y"):
            got = await db.get_cached_track_async(q)
            assert got is not None
            assert got["file_id"] == fid

        # Search cached tracks (single unified implementation, respects variant='original')
        found = await db.search_cached_tracks_async("Artist Y Track")
        assert len(found) >= 1
        assert found[0]["file_id"] == fid
    finally:
        db.close_db_connections()
        db.DB_PATH = orig_path


def test_cookies_info_cached_by_stat(tmp_path):
    """get_cookies_info() caches parsed cookies and avoids re-reading disk when file is unchanged."""
    cookie_file = tmp_path / "yt_cookies.txt"
    cookie_file.write_text("# Netscape\n.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tval\n", encoding="utf-8")

    orig_file = config.COOKIES_FILE
    orig_cache = config._COOKIES_INFO_CACHE
    try:
        config.COOKIES_FILE = cookie_file
        config._COOKIES_INFO_CACHE = None

        info1 = config.get_cookies_info()
        assert info1["active"] is True
        assert info1["is_authenticated"] is True

        with patch.object(Path, "read_text", side_effect=AssertionError("Should not re-read unchanged cookies file")):
            info2 = config.get_cookies_info()
            assert info2 == info1
    finally:
        config.COOKIES_FILE = orig_file
        config._COOKIES_INFO_CACHE = orig_cache


def test_security_blocks_ipv4_mapped_ipv6_and_strict_short_domains():
    """SSRF protection blocks IPv4-mapped IPv6 loopback/private IPs and avoids substring short-domain false positives."""
    assert security.is_ip_blocked("::ffff:127.0.0.1") is True
    assert security.is_ip_blocked("::ffff:169.254.169.254") is True
    assert security.is_ip_blocked("::ffff:10.0.0.1") is True
    assert security.is_ip_blocked("8.8.8.8") is False

    assert security._is_short_domain("t.co") is True
    assert security._is_short_domain("sub.ya.cc") is True
    assert security._is_short_domain("not.com") is False
    assert security._is_short_domain("spotify.com") is False


@pytest.mark.asyncio
async def test_security_is_safe_url_async_uses_loop_dns_and_caches():
    """is_safe_url_async resolves via loop.getaddrinfo without blocking and caches safe host results."""
    security._DNS_SAFETY_CACHE.clear()
    fake_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
    loop = asyncio.get_running_loop()
    with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=fake_addr)) as mock_dns:
        ok1, _ = await security.is_safe_url_async("https://example.org/track/1")
        ok2, _ = await security.is_safe_url_async("https://example.org/track/2")
        assert ok1 is True
        assert ok2 is True
        assert mock_dns.await_count == 1


def test_search_cache_is_bounded():
    """SearchCache enforces maxsize to prevent unbounded RAM growth on Render Free."""
    cache = search.SearchCache(ttl_seconds=3600, maxsize=5)
    ids = [cache.save(f"query {i}", []) for i in range(10)]
    assert len(cache._cache) == 5
    assert cache.get(ids[0]) is None
    assert cache.get(ids[-1]) is not None


def test_identity_precompiled_modifiers_match_overlapping_variants():
    """Precompiled extract_modifiers preserves exact overlapping modifier detection."""
    mods = identity.extract_modifiers("Artist - Track (Super Slowed + Reverb) 0.8x")
    assert "super slowed" in mods
    assert "slowed" in mods
    assert "reverb" in mods
    assert "speed_multiplier" in mods

    live_mods = identity.extract_modifiers("Artist - Song (Live at Madison Square Garden)")
    assert "live" in live_mods


@pytest.mark.asyncio
async def test_download_track_cancels_thumb_task_on_cancellation(tmp_path):
    """download_track cancels in-flight thumbnail task cleanly on CancelledError."""
    thumb_cancelled = asyncio.Event()

    async def slow_thumb(_url, _target):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            thumb_cancelled.set()
            raise

    def slow_sync(*_args, **_kwargs):
        import time
        time.sleep(0.3)
        raise RuntimeError("boom")

    with patch.object(downloader, "DOWNLOADS_DIR", tmp_path), \
         patch.object(downloader, "_download_remote_thumbnail", side_effect=slow_thumb), \
         patch.object(downloader, "_sync_download", side_effect=slow_sync):
        task = asyncio.create_task(
            downloader.download_track(
                query_or_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                thumbnail_url="https://example.com/cover.jpg",
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert thumb_cancelled.is_set()


@pytest.mark.asyncio
async def test_healthcheck_server_routes_and_port_env():
    """Healthcheck server preserves /, /health routes and PORT env var for Render Auto Wake."""
    with patch.dict(os.environ, {"PORT": "0"}):
        runner = await bot_module.start_healthcheck_server(port=0)
        assert runner is not None
        try:
            sites = list(runner.sites)
            assert len(sites) == 1
            sockets = sites[0]._server.sockets
            bound_port = sockets[0].getsockname()[1]

            async with aiohttp.ClientSession() as sess:
                async with sess.get(f"http://127.0.0.1:{bound_port}/") as r1:
                    assert r1.status == 200
                    assert "Сервис работает" in await r1.text()
                async with sess.get(f"http://127.0.0.1:{bound_port}/health") as r2:
                    assert r2.status == 200
                    assert "Сервис работает" in await r2.text()
        finally:
            await runner.cleanup()


def test_tag_editor_safe_rmtree_blocks_outside_downloads(tmp_path):
    """_safe_rmtree_edit_dir refuses to delete paths outside DOWNLOADS_DIR."""
    outside = tmp_path / "important_dir"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("safe", encoding="utf-8")

    _safe_rmtree_edit_dir(str(outside))
    assert marker.exists()


def test_http_client_pool_limits_tuned_for_render():
    """Shared aiohttp session uses bounded TCPConnector limits appropriate for 512MB RAM."""
    async def _check():
        await http_client.close_shared_session()
        sess = http_client.get_shared_session()
        assert sess.connector.limit == 30
        assert sess.connector.limit_per_host == 8
        await http_client.close_shared_session()

    asyncio.run(_check())
