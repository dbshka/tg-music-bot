import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

import config
import handlers.browse as browse_handler
import handlers.music as music_handler
import services.database as db
import services.lyrics as lyrics_svc
import services.scheduler as scheduler_svc
import services.tracklist as tracklist_svc
from handlers.tag_editor import get_audio_edit_keyboard
from services.downloader import DownloadedAudio


# ============================================================================
# 1. DOWNLOAD SCHEDULER (Priority Queue, FIFO, Cancellation, Concurrency)
# ============================================================================

@pytest.mark.asyncio
async def test_download_scheduler_high_overtakes_low_and_preserves_fifo():
    sched = scheduler_svc.DownloadScheduler(max_concurrent=1)
    order = []

    await sched.acquire(scheduler_svc.HIGH_PRIORITY)
    assert sched._value == 0

    async def worker(name, prio):
        async with sched.slot(priority=prio):
            order.append(name)
            await asyncio.sleep(0.01)

    t_low1 = asyncio.create_task(worker("low1", scheduler_svc.LOW_PRIORITY))
    t_low2 = asyncio.create_task(worker("low2", scheduler_svc.LOW_PRIORITY))
    await asyncio.sleep(0.01)
    t_high1 = asyncio.create_task(worker("high1", scheduler_svc.HIGH_PRIORITY))
    t_high2 = asyncio.create_task(worker("high2", scheduler_svc.HIGH_PRIORITY))
    await asyncio.sleep(0.01)

    sched.release()
    await asyncio.gather(t_low1, t_low2, t_high1, t_high2)

    assert order == ["high1", "high2", "low1", "low2"]
    assert sched._value == 1


@pytest.mark.asyncio
async def test_download_scheduler_cancellation_does_not_leak_slot():
    sched = scheduler_svc.DownloadScheduler(max_concurrent=1)
    await sched.acquire(scheduler_svc.HIGH_PRIORITY)

    waiter = asyncio.create_task(sched.acquire(scheduler_svc.LOW_PRIORITY))
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    sched.release()
    assert sched._value == 1

    # Next waiter still acquires immediately
    async with sched.slot(scheduler_svc.HIGH_PRIORITY):
        assert sched._value == 0
    assert sched._value == 1


# ============================================================================
# 2. SINGLE-FLIGHT DEDUPLICATION
# ============================================================================

@pytest.mark.asyncio
async def test_single_flight_deduplicates_concurrent_downloads():
    sf = scheduler_svc.SingleFlight()
    key = ("youtube:abc123", "original", "m4a", "192")
    download_calls = 0

    async def run_request():
        nonlocal download_calls
        is_leader, fut = await sf.acquire(key)
        if not is_leader:
            return await fut
        try:
            download_calls += 1
            await asyncio.sleep(0.05)
            res = {"file_id": "CQACAgIAAxkBAAISharedFileId1234567890"}
            sf.complete(key, res)
            return res
        except Exception as exc:
            sf.fail(key, exc)
            raise

    r1, r2 = await asyncio.gather(run_request(), run_request())
    assert download_calls == 1
    assert r1["file_id"] == r2["file_id"]
    assert sf.active_count() == 0


@pytest.mark.asyncio
async def test_single_flight_releases_waiter_on_leader_error():
    sf = scheduler_svc.SingleFlight()
    key = ("spotify:err123", "original", "m4a", "192")

    is_leader1, fut1 = await sf.acquire(key)
    is_leader2, fut2 = await sf.acquire(key)
    assert is_leader1 is True
    assert is_leader2 is False
    assert fut1 is fut2

    sf.fail(key, RuntimeError("network failed"))
    with pytest.raises(RuntimeError, match="network failed"):
        await fut2
    assert sf.active_count() == 0


# ============================================================================
# 3. ADMIN FAILURE ALERTS (Threshold, Cooldown, Recovery, Secret Sanitization)
# ============================================================================

@pytest.mark.asyncio
async def test_failure_alert_tracker_threshold_cooldown_recovery_and_sanitization():
    tracker = scheduler_svc.FailureAlertTracker(threshold=3, cooldown_seconds=1800)
    mock_bot = MagicMock()
    mock_bot.send_message = AsyncMock()

    secret_err = RuntimeError(
        "socks5://admin:supersecret@127.0.0.1:10808 failed vless://uuid@host:443?pbk=abc "
        "token 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefgh"
    )
    assert await tracker.record_failure(mock_bot, secret_err, context="test1") is False
    assert await tracker.record_failure(mock_bot, secret_err, context="test2") is False
    assert mock_bot.send_message.await_count == 0

    # 3rd consecutive failure triggers alert
    assert await tracker.record_failure(mock_bot, secret_err, context="test3") is True
    assert mock_bot.send_message.await_count == len(config.ADMIN_IDS)
    sent_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "VLESS / sing-box" in sent_text
    assert "supersecret" not in sent_text
    assert "uuid@host" not in sent_text
    assert "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefgh" not in sent_text

    # 4th failure during cooldown does NOT spam
    assert await tracker.record_failure(mock_bot, secret_err, context="test4") is False
    assert mock_bot.send_message.await_count == len(config.ADMIN_IDS)

    # Recovery resets counter and notifies admin
    assert await tracker.record_success(mock_bot) is True
    assert tracker.consecutive_failures == 0
    assert tracker.alert_active is False
    recovery_text = mock_bot.send_message.call_args.kwargs["text"]
    assert "Загрузки снова работают" in recovery_text

    # Subsequent success does NOT re-send recovery
    assert await tracker.record_success(mock_bot) is False


# ============================================================================
# 4. ARTIST SEARCH, DEDUPLICATION, PAGINATION & CALLBACK_DATA <= 64 BYTES
# ============================================================================

def test_artist_heuristic_and_deduplication():
    assert tracklist_svc.is_probable_artist_query("Sewerslvt") is True
    assert tracklist_svc.is_probable_artist_query("вышел покурить") is True
    assert tracklist_svc.is_probable_artist_query("Серега Пират") is True

    # Must reject URLs, separators, modifiers, long strings
    assert tracklist_svc.is_probable_artist_query("https://open.spotify.com/track/123") is False
    assert tracklist_svc.is_probable_artist_query("Radiohead — Creep") is False
    assert tracklist_svc.is_probable_artist_query("Artist - Song") is False
    assert tracklist_svc.is_probable_artist_query("Sewerslvt slowed") is False
    assert tracklist_svc.is_probable_artist_query("Song by Artist") is False

    # Confident artist match rejects song titles that don't match artist name
    assert tracklist_svc._is_confident_artist_match("Sewerslvt", "Sewerslvt") is True
    assert tracklist_svc._is_confident_artist_match("Serega Pirat", "Серега Пират") is True
    assert tracklist_svc._is_confident_artist_match("Shape of You", "Ed Sheeran") is False
    assert tracklist_svc._is_confident_artist_match("Белая ночь", "Виктор Салтыков") is False

    # Deduplication keeps popularity order and strips remaster/single duplicates
    raw = [
        tracklist_svc.TrackEntry("Sewerslvt", "Pretty Cvnt", 160),
        tracklist_svc.TrackEntry("Sewerslvt", "Pretty Cvnt (Remastered 2023)", 161),
        tracklist_svc.TrackEntry("Sewerslvt", "Mr. Kill Myself", 210),
        tracklist_svc.TrackEntry("Sewerslvt", "Mr. Kill Myself (Explicit)", 210),
    ]
    deduped = tracklist_svc.deduplicate_tracks(raw)
    assert [t.title for t in deduped] == ["Pretty Cvnt", "Mr. Kill Myself"]


def test_tracklist_pagination_and_callback_data_size():
    tracks = [
        tracklist_svc.TrackEntry("Artist Very Long Name", f"Track With Very Long Title {i}", 180 + i)
        for i in range(1, 26)
    ]
    sess_artist = tracklist_svc.TRACKLIST_SESSIONS.create(
        owner_user_id=42, title="Artist Very Long Name", kind="artist", raw_query="Artist Very Long Name", tracks=tracks
    )
    text_p0, kb_p0 = tracklist_svc.render_tracklist_page(sess_artist, page=0)
    assert "1–10 из 25" in text_p0
    assert "1 / 3" in str(kb_p0)
    assert not any("Искать как название трека" in b.text for row in kb_p0.inline_keyboard for b in row)

    text_p1, kb_p1 = tracklist_svc.render_tracklist_page(sess_artist, page=1)
    assert "11–20 из 25" in text_p1
    p1_nums = [b.text for row in kb_p1.inline_keyboard[:2] for b in row]
    assert p1_nums == [str(i) for i in range(11, 21)]

    text_p2, kb_p2 = tracklist_svc.render_tracklist_page(sess_artist, page=2)
    assert "21–25 из 25" in text_p2
    p2_nums = [b.text for row in kb_p2.inline_keyboard[:1] for b in row]
    assert p2_nums == ["21", "22", "23", "24", "25"]

    # Verify ALL callback_data strictly <= 64 bytes
    for kb in (kb_p0, kb_p1, kb_p2):
        for row in kb.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode("utf-8")) <= 64

    # Single-page album hides nav row and shows batch buttons
    sess_album = tracklist_svc.TRACKLIST_SESSIONS.create(
        owner_user_id=42, title="Mini EP", kind="album", raw_query="https://open.spotify.com/album/123", tracks=tracks[:4]
    )
    text_ep, kb_ep = tracklist_svc.render_tracklist_page(sess_album, page=0)
    assert "1–4 из 4" in text_ep
    btn_texts = [b.text for row in kb_ep.inline_keyboard for b in row]
    assert "⬅️" not in btn_texts
    assert "📥 Скачать страницу" in btn_texts
    assert "📥 Скачать все" in btn_texts


@pytest.mark.asyncio
async def test_artist_switch_to_track_search_callback():
    tracks = [tracklist_svc.TrackEntry("Artist", "Hit 1", 180)]
    sess = tracklist_svc.TRACKLIST_SESSIONS.create(
        owner_user_id=100, title="Artist", kind="artist", raw_query="Artist", tracks=tracks
    )
    cb = MagicMock()
    cb.data = f"tl:t:{sess.session_id}"
    cb.from_user = SimpleNamespace(id=100)
    cb.message = MagicMock()
    cb.answer = AsyncMock()

    with patch.object(music_handler, "_execute_download_and_send", new=AsyncMock()) as mock_exec:
        await browse_handler.cb_tracklist_search_as_track(cb)
        mock_exec.assert_awaited_once()
        assert mock_exec.call_args.kwargs["raw_query"] == "Artist"


# ============================================================================
# 5. ALBUMS & PLAYLISTS (URL Detection, extract_flat, Fair Batch Download)
# ============================================================================

def test_detect_collection_url_distinguishes_tracks_vs_collections():
    # Collections
    assert tracklist_svc.detect_collection_url("https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy") == ("spotify", "album")
    assert tracklist_svc.detect_collection_url("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M") == ("spotify", "playlist")
    assert tracklist_svc.detect_collection_url("https://music.apple.com/us/album/midnights/1649434004") == ("apple", "album")
    assert tracklist_svc.detect_collection_url("https://music.apple.com/us/playlist/top-100/pl.u-123") == ("apple", "playlist")
    assert tracklist_svc.detect_collection_url("https://music.yandex.ru/album/123456") == ("yandex", "album")
    assert tracklist_svc.detect_collection_url("https://music.yandex.ru/users/yamusic/playlists/1000") == ("yandex", "playlist")
    assert tracklist_svc.detect_collection_url("https://www.youtube.com/playlist?list=PL12345") == ("youtube", "playlist")

    # Single tracks MUST return None!
    assert tracklist_svc.detect_collection_url("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT") is None
    assert tracklist_svc.detect_collection_url("https://music.apple.com/us/album/midnights/1649434004?i=1649434005") is None
    assert tracklist_svc.detect_collection_url("https://music.yandex.ru/album/123456/track/789") is None
    assert tracklist_svc.detect_collection_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL12345") is None


def test_youtube_playlist_uses_extract_flat_in_playlist():
    captured_opts = {}

    class FakeYDL:
        def __init__(self, opts):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            assert download is False
            return {
                "title": "My YT Playlist",
                "entries": [
                    {"id": "vid1", "title": "Artist A - Song 1", "duration": 200},
                    {"id": "vid2", "title": "[Deleted video]", "duration": 0},
                    {"id": "vid3", "title": "Artist B - Song 2", "duration": 185},
                ],
            }

    with patch("yt_dlp.YoutubeDL", FakeYDL):
        title, tracks = tracklist_svc._extract_youtube_playlist_sync("https://www.youtube.com/playlist?list=PLtest")

    assert captured_opts["extract_flat"] == "in_playlist"
    assert title == "My YT Playlist"
    assert len(tracks) == 2
    assert tracks[0].artist == "Artist A"
    assert tracks[0].title == "Song 1"


@pytest.mark.asyncio
async def test_batch_download_fairness_cancellation_and_cleanup(tmp_path):
    """
    Verifies batch download:
    - releases scheduler slot between tracks so HIGH_PRIORITY overtakes next batch track
    - cleans up temp folder immediately after each track
    - cancels cleanly on Stop without crashing
    """
    orig_db = db.DB_PATH
    orig_delay = browse_handler.BATCH_INTER_TRACK_DELAY
    try:
        db.DB_PATH = tmp_path / "batch_ux.db"
        db.init_db()
        browse_handler.BATCH_INTER_TRACK_DELAY = 0.05

        cleaned_dirs = []
        download_order = []
        track1_started = asyncio.Event()

        async def fake_download_track(query_or_url, **kwargs):
            download_order.append(f"batch:{kwargs.get('custom_title')}")
            if len(download_order) == 1:
                track1_started.set()
            fdir = tmp_path / f"dl_{len(download_order)}"
            fdir.mkdir(exist_ok=True)
            fpath = fdir / "audio.m4a"
            fpath.write_bytes(b"fake_audio")
            da = DownloadedAudio(
                file_path=fpath,
                title=kwargs.get("custom_title") or "T",
                artist=kwargs.get("custom_artist") or "A",
                duration=180,
                thumbnail_path=None,
                filesize=10,
                folder_path=fdir,
            )
            orig_cleanup = da.cleanup

            def tracked_cleanup():
                cleaned_dirs.append(fdir.name)
                orig_cleanup()

            da.cleanup = tracked_cleanup
            await asyncio.sleep(0.03)
            return da

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        msg = MagicMock()
        msg.bot = MagicMock()
        msg.answer = AsyncMock(return_value=status_msg)
        msg.answer_audio = AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="CQACAgIAAxkBAAIBatchTrackFileId123456"))
        )
        msg.answer_media_group = AsyncMock(
            side_effect=lambda media: [
                SimpleNamespace(audio=SimpleNamespace(file_id=f"CQACAgIAAxkBAAIGrpFileId{idx:05d}ABC"))
                for idx in range(len(media))
            ]
        )

        tracks = [
            tracklist_svc.TrackEntry("Artist", f"Track {i}", 180, f"Artist - Track {i}")
            for i in range(1, 4)
        ]

        with patch.object(browse_handler, "get_effective_storage_channel_id", return_value=None), \
             patch.object(browse_handler, "download_track", side_effect=fake_download_track):
            batch_task = asyncio.create_task(
                browse_handler._run_batch_download("b1", 777, msg, "Test Album", tracks)
            )
            await asyncio.wait_for(track1_started.wait(), timeout=2.0)

            # High priority single track arrives while Track 1 is downloading -> must run BEFORE Track 2!
            async def high_priority_user():
                async with browse_handler.DOWNLOAD_SCHEDULER.slot(priority=scheduler_svc.HIGH_PRIORITY):
                    download_order.append("HIGH_USER")

            await high_priority_user()
            await batch_task

        assert download_order[0] == "batch:Track 1"
        assert download_order[1] == "HIGH_USER"
        assert len(cleaned_dirs) == 3
        msg.answer_media_group.assert_awaited_once()
        assert len(msg.answer_media_group.call_args.kwargs["media"]) == 3
        assert browse_handler.DOWNLOAD_SCHEDULER._value == 1
    finally:
        browse_handler.BATCH_INTER_TRACK_DELAY = orig_delay
        db.close_db_connections()
        db.DB_PATH = orig_db


# ============================================================================
# 6. LRCLIB LYRICS (plainLyrics, syncedLyrics, chunking, 404)
# ============================================================================

def test_lyrics_timestamp_stripping_and_chunking():
    synced = "[00:12.34] Hello world\n[01:05.9] Second line\nPlain line"
    assert lyrics_svc.strip_synced_timestamps(synced) == "Hello world\nSecond line\nPlain line"

    long_text = "\n".join(f"Line {i:03d}: " + ("a" * 80) for i in range(70))
    chunks = lyrics_svc.split_lyrics_chunks(long_text, max_len=1000)
    assert len(chunks) > 1
    assert all(len(c) <= 1000 for c in chunks)
    assert "\n".join(chunks) == long_text

    # Keyboard lyrics callback_data <= 64 bytes
    lkey = lyrics_svc.register_lyrics_target("Very Long Artist Name", "Very Long Track Title", 245)
    kb = get_audio_edit_keyboard(123456, lyrics_key=lkey)
    for row in kb.inline_keyboard:
        for btn in row:
            assert len(btn.callback_data.encode("utf-8")) <= 64


@pytest.mark.asyncio
async def test_lyrics_fetch_plain_fallback_and_404():
    lyrics_svc._LYRICS_CACHE._cache.clear()

    class FakeResp:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        async def json(self, content_type=None):
            return self._payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSess:
        def __init__(self, responses):
            self._responses = list(responses)

        def get(self, url, **kwargs):
            return self._responses.pop(0)

    # 1. /api/get returns syncedLyrics only -> timestamps stripped
    s1 = FakeSess([FakeResp(200, {"plainLyrics": "", "syncedLyrics": "[00:01.00] First\n[00:05.20] Second"})])
    res1 = await lyrics_svc.fetch_lyrics_async("Artist1", "Title1", 180, session=s1)
    assert res1 == "First\nSecond"

    # 2. /api/get 404 -> fallback /api/search returns plainLyrics
    s2 = FakeSess([FakeResp(404, {}), FakeResp(200, [{"plainLyrics": "Found via search"}])])
    res2 = await lyrics_svc.fetch_lyrics_async("Artist2", "Title2", 200, session=s2)
    assert res2 == "Found via search"

    # 3. Both 404 / empty -> returns None
    s3 = FakeSess([FakeResp(404, {}), FakeResp(200, [])])
    res3 = await lyrics_svc.fetch_lyrics_async("NoArtist", "NoTitle", 100, session=s3)
    assert res3 is None


# ============================================================================
# 7. PERSONAL HISTORY (/history: trim to 20, instant file_id resend)
# ============================================================================

@pytest.mark.asyncio
async def test_user_history_trims_to_20_and_resends_via_file_id(tmp_path):
    orig_db = db.DB_PATH
    try:
        db.DB_PATH = tmp_path / "hist_test.db"
        db.init_db()

        for i in range(25):
            await db.save_user_history_async(
                user_id=999,
                file_id=f"CQACAgIAAxkBAAIHistFileId{i:05d}ABCDEF",
                title=f"Song {i}",
                artist=f"Artist {i}",
                duration=200 + i,
            )

        all_items = await db.get_user_history_async(999, limit=50)
        assert len(all_items) == 20
        assert all_items[0]["title"] == "Song 24"

        top10 = await db.get_user_history_async(999, limit=10)
        assert len(top10) == 10

        # Instant resend via callback without touching downloader
        cb = MagicMock()
        cb.data = f"hist:{top10[0]['id']}"
        cb.from_user = SimpleNamespace(id=999)
        cb.message = MagicMock()
        cb.message.answer_audio = AsyncMock()
        cb.answer = AsyncMock()

        await browse_handler.cb_history_resend(cb)
        cb.message.answer_audio.assert_awaited_once()
        assert cb.message.answer_audio.call_args.kwargs["audio"] == top10[0]["file_id"]
    finally:
        db.close_db_connections()
        db.DB_PATH = orig_db


@pytest.mark.asyncio
async def test_yandex_api_uses_aiohttp_socks_proxy_connector_for_socks5():
    """Verifies _yandex_api_get_json uses aiohttp_socks.ProxyConnector for socks5:// (never aiohttp proxy=)."""
    captured = {}

    class FakeResp:
        status = 200

        async def json(self, content_type=None):
            return {"result": {"ok": True}}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeClientSession:
        def __init__(self, connector=None):
            captured["connector"] = connector

        def get(self, url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            return FakeResp()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    import sys
    fake_connector = object()
    mock_from_url = MagicMock(return_value=fake_connector)
    fake_aiohttp_socks = SimpleNamespace(ProxyConnector=SimpleNamespace(from_url=mock_from_url))

    with patch.object(tracklist_svc, "get_proxy_for_source", return_value="socks5://127.0.0.1:10809"), \
         patch.dict(sys.modules, {"aiohttp_socks": fake_aiohttp_socks}), \
         patch("aiohttp.ClientSession", FakeClientSession):
        res = await tracklist_svc._yandex_api_get_json("https://api.music.yandex.net/albums/123/with-tracks")

    assert res == {"result": {"ok": True}}
    mock_from_url.assert_called_once_with("socks5://127.0.0.1:10809")
    assert captured["connector"] is fake_connector
    assert "proxy" not in captured["kwargs"]


# ============================================================================
# 8. ALBUM UNIFIED COVER & TAG + MEDIA GROUP CHUNKING (10 + 1) & STOP FLUSH
# ============================================================================

@pytest.mark.asyncio
async def test_album_extracts_unified_cover_and_album_tag_while_playlist_does_not():
    import json

    # Spotify album vs playlist
    spotify_payload = {
        "props": {"pageProps": {"state": {"data": {"entity": {
            "name": "OK Computer",
            "coverArt": {"sources": [
                {"url": "https://i.scdn.co/image/small", "width": 300},
                {"url": "https://i.scdn.co/image/large", "width": 640},
            ]},
            "trackList": [
                {"title": "Airbag", "subtitle": "Radiohead", "duration": 284000, "uri": "spotify:track:1"},
            ],
        }}}}}
    }
    html_body = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(spotify_payload)}</script>'

    class FakeResp:
        status = 200
        def __init__(self, text_val=None, json_val=None):
            self._t = text_val
            self._j = json_val
        async def text(self):
            return self._t
        async def json(self, content_type=None):
            return self._j
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    class FakeSess:
        def __init__(self, resp):
            self._r = resp
        def get(self, url, **kwargs):
            return self._r

    _, sp_album_tracks = await tracklist_svc._extract_spotify_collection(
        "https://open.spotify.com/album/abc123", "album", FakeSess(FakeResp(text_val=html_body))
    )
    assert sp_album_tracks[0].album == "OK Computer"
    assert sp_album_tracks[0].cover_url == "https://i.scdn.co/image/large"

    _, sp_pl_tracks = await tracklist_svc._extract_spotify_collection(
        "https://open.spotify.com/playlist/xyz999", "playlist", FakeSess(FakeResp(text_val=html_body))
    )
    assert sp_pl_tracks[0].album is None
    assert sp_pl_tracks[0].cover_url is None

    # Apple Music album artwork 100x100bb -> 600x600bb
    apple_json = {
        "results": [
            {"wrapperType": "collection", "collectionName": "Midnights", "artworkUrl100": "https://is1.mzstatic.com/image/100x100bb.jpg"},
            {"wrapperType": "track", "trackName": "Lavender Haze", "artistName": "Taylor Swift", "trackTimeMillis": 202000},
        ]
    }
    _, ap_tracks = await tracklist_svc._extract_apple_collection(
        "https://music.apple.com/us/album/midnights/1649434004", "album", FakeSess(FakeResp(json_val=apple_json))
    )
    assert ap_tracks[0].album == "Midnights"
    assert ap_tracks[0].cover_url == "https://is1.mzstatic.com/image/600x600bb.jpg"

    # Yandex album coverUri %% -> 600x600
    yandex_json = {
        "result": {
            "title": "Группа крови",
            "coverUri": "avatars.yandex.net/get-music-content/123/abc/%%",
            "volumes": [[{"title": "Группа крови", "artists": [{"name": "Кино"}], "durationMs": 285000}]],
        }
    }
    with patch.object(tracklist_svc, "_yandex_api_get_json", new=AsyncMock(return_value=yandex_json)):
        _, ym_tracks = await tracklist_svc._extract_yandex_collection("https://music.yandex.ru/album/12345", "album")
    assert ym_tracks[0].album == "Группа крови"
    assert ym_tracks[0].cover_url == "https://avatars.yandex.net/get-music-content/123/abc/600x600"


@pytest.mark.asyncio
async def test_batch_media_group_11_tracks_splits_10_plus_1_and_passes_album_cover(tmp_path):
    """11 tracks -> 1 media group of 10 + 1 single answer_audio; passes album cover & tag; cleans up all files."""
    orig_db = db.DB_PATH
    orig_delay = browse_handler.BATCH_INTER_TRACK_DELAY
    try:
        db.DB_PATH = tmp_path / "grp11.db"
        db._L1_CACHE._cache.clear()
        db.init_db()
        browse_handler.BATCH_INTER_TRACK_DELAY = 0.0

        seen_dl_kwargs = []
        cleaned = []

        async def fake_dl(query_or_url, **kwargs):
            seen_dl_kwargs.append(kwargs)
            idx = len(seen_dl_kwargs)
            fdir = tmp_path / f"g_{idx}"
            fdir.mkdir(exist_ok=True)
            fpath = fdir / "audio.m4a"
            fpath.write_bytes(b"data")
            da = DownloadedAudio(
                file_path=fpath,
                title=kwargs.get("custom_title") or f"T{idx}",
                artist=kwargs.get("custom_artist") or "Artist",
                duration=180,
                thumbnail_path=None,
                filesize=4,
                folder_path=fdir,
            )
            da.cleanup = lambda d=fdir: cleaned.append(d.name)
            return da

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        msg = MagicMock()
        msg.bot = MagicMock()
        msg.bot.send_audio = AsyncMock(
            side_effect=lambda **kw: SimpleNamespace(audio=SimpleNamespace(file_id=f"CQACAgIAAxkBAAISt{kw['title']}1234567890"))
        )
        msg.answer = AsyncMock(return_value=status_msg)
        msg.answer_media_group = AsyncMock(
            side_effect=lambda media: [SimpleNamespace(audio=SimpleNamespace(file_id=m.media)) for m in media]
        )
        msg.answer_audio = AsyncMock(
            return_value=SimpleNamespace(audio=SimpleNamespace(file_id="CQACAgIAAxkBAAISingleLast1234567890"))
        )

        tracks = [
            tracklist_svc.TrackEntry(
                "Radiohead", f"Track{i}", 180, f"Radiohead - Track{i}",
                album="OK Computer", cover_url="https://i.scdn.co/image/large"
            )
            for i in range(1, 12)
        ]

        with patch.object(browse_handler, "get_effective_storage_channel_id", return_value=-100123456), \
             patch.object(browse_handler, "download_track", side_effect=fake_dl):
            await browse_handler._run_batch_download("b11", 555, msg, "OK Computer", tracks)

        # 10 sent via answer_media_group + 1 remainder via answer_audio
        assert msg.answer_media_group.await_count == 1
        assert len(msg.answer_media_group.call_args.kwargs["media"]) == 10
        assert msg.answer_audio.await_count == 1
        # Storage channel received all 11 uploads and cleaned up immediately
        assert msg.bot.send_audio.await_count == 11
        assert len(cleaned) == 11
        # Album tag & cover passed to every download
        assert all(kw["custom_album"] == "OK Computer" for kw in seen_dl_kwargs)
        assert all(kw["thumbnail_url"] == "https://i.scdn.co/image/large" for kw in seen_dl_kwargs)
    finally:
        browse_handler.BATCH_INTER_TRACK_DELAY = orig_delay
        db.close_db_connections()
        db.DB_PATH = orig_db


@pytest.mark.asyncio
async def test_batch_stop_flushes_ready_partial_group_and_cleans_up(tmp_path):
    """Stopping mid-batch sends already downloaded tracks (2 -> media group) and cleans all temp files."""
    orig_db = db.DB_PATH
    orig_delay = browse_handler.BATCH_INTER_TRACK_DELAY
    try:
        db.DB_PATH = tmp_path / "grp_stop.db"
        db._L1_CACHE._cache.clear()
        db.init_db()
        browse_handler.BATCH_INTER_TRACK_DELAY = 0.15

        cleaned = []
        second_done = asyncio.Event()
        count = 0

        async def fake_dl(query_or_url, **kwargs):
            nonlocal count
            count += 1
            fdir = tmp_path / f"st_{count}"
            fdir.mkdir(exist_ok=True)
            fpath = fdir / "audio.m4a"
            fpath.write_bytes(b"data")
            da = DownloadedAudio(
                file_path=fpath,
                title=kwargs.get("custom_title") or f"T{count}",
                artist="Artist",
                duration=180,
                thumbnail_path=None,
                filesize=4,
                folder_path=fdir,
            )
            da.cleanup = lambda d=fdir: cleaned.append(d.name)
            if count == 2:
                second_done.set()
            return da

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        msg = MagicMock()
        msg.bot = MagicMock()
        msg.answer = AsyncMock(return_value=status_msg)
        msg.answer_media_group = AsyncMock(
            side_effect=lambda media: [
                SimpleNamespace(audio=SimpleNamespace(file_id=f"CQACAgIAAxkBAAIPartial{i}1234567890"))
                for i in range(len(media))
            ]
        )
        msg.answer_audio = AsyncMock()

        tracks = [tracklist_svc.TrackEntry("StopArtist", f"StopTrack {i}", 180) for i in range(1, 6)]

        with patch.object(browse_handler, "get_effective_storage_channel_id", return_value=None), \
             patch.object(browse_handler, "download_track", side_effect=fake_dl):
            task = asyncio.create_task(browse_handler._run_batch_download("bstop", 888, msg, "Album", tracks))
            await asyncio.wait_for(second_done.wait(), timeout=2.0)
            await asyncio.sleep(0.01)
            task.cancel()
            await task

        # Ready 2 tracks were flushed as a media group and cleaned up
        msg.answer_media_group.assert_awaited_once()
        assert len(msg.answer_media_group.call_args.kwargs["media"]) == 2
        assert len(cleaned) == 2
        final_text = status_msg.edit_text.call_args.args[0]
        assert "остановлена" in final_text
        assert "2/5" in final_text
    finally:
        browse_handler.BATCH_INTER_TRACK_DELAY = orig_delay
        db.close_db_connections()
        db.DB_PATH = orig_db


# ==============================================================================
# 8. Regression tests: Error 11 (YT Music / on.soundcloud.com) & Error 33 (Yandex)
# ==============================================================================

@pytest.mark.asyncio
async def test_safe_unshorten_url_handles_on_soundcloud_head_405_fallback_to_get():
    """on.soundcloud.com must be recognized as a short domain and fall back to GET when HEAD returns 405."""
    from services.security import safe_unshorten_url, _is_short_domain

    assert _is_short_domain("on.soundcloud.com") is True
    assert _is_short_domain("snd.sc") is True

    class _FakeResp:
        def __init__(self, status, location=None):
            self.status = status
            self.headers = {"Location": location} if location else {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    fake_session = MagicMock()
    fake_session.head = MagicMock(return_value=_FakeResp(405))
    fake_session.get = MagicMock(
        return_value=_FakeResp(302, "https://soundcloud.com/artist-name/real-track-slug?si=abc")
    )

    with patch("services.security.is_safe_url_async", new_callable=AsyncMock, return_value=(True, "")):
        resolved = await safe_unshorten_url("https://on.soundcloud.com/WGbyCyAHP6pBeL98z5", fake_session)

    assert resolved == "https://soundcloud.com/artist-name/real-track-slug?si=abc"
    fake_session.head.assert_called_once()
    fake_session.get.assert_called_once()


@pytest.mark.asyncio
async def test_yandex_music_socks5h_and_html_proxy_fallback_on_captcha():
    """Yandex resolver converts socks5:// -> socks5h:// and tries RU proxy HTML when direct returns SmartCaptcha."""
    from services import yandex_vk

    assert yandex_vk._normalize_requests_proxy("socks5://127.0.0.1:10809") == "socks5h://127.0.0.1:10809"
    assert yandex_vk._normalize_requests_proxy("http://1.2.3.4:8080") == "http://1.2.3.4:8080"

    urls = [
        "https://music.yandex.ru/album/18410907/track/92080544?utm_medium=copy_link&ref_id=f7475102-ad72-4b9d-91c8-4cc02cdabdeb",
        "https://music.yandex.ru/album/42930506/track/153337898?ref_id=59e90c68-5f4d-4c99-8dde-200a4b4ab8a3",
    ]
    assert yandex_vk.normalize_yandex_url(urls[0]) == "https://music.yandex.ru/album/18410907/track/92080544"
    assert yandex_vk.normalize_yandex_url(urls[1]) == "https://music.yandex.ru/album/42930506/track/153337898"

    calls = []

    def fake_sync_http(url, headers=None, proxy=None, timeout=8.0):
        calls.append((url, proxy))
        # Simulate JSON API failing (403/timeout) both via proxy and direct
        if "api.music.yandex.net" in url:
            raise RuntimeError("403 Forbidden")
        # HTML via RU proxy returns valid OpenGraph metadata
        if proxy == "socks5://127.0.0.1:10809":
            return SimpleNamespace(
                status_code=200,
                text='<meta content="shadowfiend" property="og:title"/><meta property="og:description" content="shadowraze • Трек • 2020"/>',
            )
        # Direct HTML returns HTTP 200 SmartCaptcha (no og:title)
        return SimpleNamespace(status_code=200, text="<html><title>SmartCaptcha</title></html>")

    with patch.object(yandex_vk, "get_proxy_for_source", return_value="socks5://127.0.0.1:10809"), \
         patch.object(yandex_vk, "_sync_http_request", side_effect=fake_sync_http):
        res = await yandex_vk.resolve_yandex_music_track(urls[0])

    assert res["platform"] == "Yandex Music"
    assert res["artist"] == "shadowraze"
    assert res["title"] == "shadowfiend"
    assert res["track_id"] == "92080544"
    # Verify HTML fallback tried RU proxy first
    html_calls = [c for c in calls if "music.yandex.ru/album/" in c[0]]
    assert html_calls[0][1] == "socks5://127.0.0.1:10809"


def test_youtube_403_retry_switches_to_alternative_player_clients(tmp_path):
    """When YouTube direct URL hits HTTP 403 twice, 3rd retry must switch player_client to android_vr/tv_embedded."""
    from services import downloader as dl_mod

    seen_opts = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = dict(opts)
            seen_opts.append(self.opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=True):
            if len(seen_opts) <= 2:
                raise Exception("ERROR: unable to download video data: HTTP Error 403: Forbidden")
            # 3rd attempt succeeds and writes an m4a file
            out_file = tmp_path / "ok.m4a"
            out_file.write_bytes(b"\x00" * 2048)
            return {"title": "Test Track", "uploader": "Test Artist", "duration": 180}

    with patch("yt_dlp.YoutubeDL", side_effect=FakeYDL), \
         patch.object(dl_mod, "get_current_youtube_proxy", return_value=None), \
         patch.object(dl_mod, "get_cookies_info", return_value={"active": True, "path": str(tmp_path / "c.txt")}), \
         patch.object(dl_mod, "_apply_custom_metadata"), \
         patch("mutagen.File", return_value=SimpleNamespace(info=SimpleNamespace(length=180, sample_rate=44100))):
        audio = dl_mod._sync_download(
            query_or_url="https://www.youtube.com/watch?v=37FNrBMxU2M",
            output_dir=tmp_path,
        )

    assert len(seen_opts) == 3
    assert "cookiefile" in seen_opts[0]
    assert "cookiefile" not in seen_opts[1]
    assert seen_opts[2].get("extractor_args", {}).get("youtube", {}).get("player_client") == [
        "android_vr", "tv_embedded", "web_embedded"
    ]
    assert audio.file_path.exists()


@pytest.mark.asyncio
async def test_direct_youtube_music_bot_check_triggers_oembed_to_soundcloud_fallback(tmp_path):
    """Direct music.youtube.com link hitting bot-check resolves title/artist via oEmbed and falls back to SoundCloud."""
    from services import downloader as dl_mod

    sync_calls = []
    sc_out_file = tmp_path / "sc_fallback.m4a"
    sc_out_file.write_bytes(b"\x00" * 2048)

    def fake_sync_download(query_or_url, output_dir, custom_title=None, custom_artist=None, *args, **kwargs):
        sync_calls.append((query_or_url, custom_artist, custom_title))
        if query_or_url.startswith("scsearch"):
            return DownloadedAudio(
                file_path=sc_out_file,
                title=custom_title or "Test Song",
                artist=custom_artist or "Test Artist",
                duration=190,
                thumbnail_path=None,
                filesize=2048,
                folder_path=tmp_path,
            )
        raise Exception("ERROR: [youtube] DtVR2M5-A-c: Sign in to confirm you’re not a bot.")

    class _FakeOEmbedResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self, content_type=None):
            return {
                "title": "Test Song (Official Audio)",
                "author_name": "Test Artist - Topic",
                "thumbnail_url": "https://i.ytimg.com/vi/DtVR2M5-A-c/hqdefault.jpg",
            }

    fake_http = MagicMock()
    fake_http.get = MagicMock(return_value=_FakeOEmbedResp())

    with patch.object(dl_mod, "_sync_download", side_effect=fake_sync_download), \
         patch.object(dl_mod, "get_shared_session", return_value=fake_http), \
         patch.object(dl_mod, "_finalize_remote_thumbnail", new_callable=AsyncMock):
        audio = await dl_mod.download_track(
            query_or_url="https://music.youtube.com/watch?v=DtVR2M5-A-c&si=test",
            request_id="yt_sc_fb",
        )

    assert len(sync_calls) == 2
    assert sync_calls[0][0].startswith("https://music.youtube.com/watch?v=DtVR2M5-A-c")
    assert sync_calls[1][0].startswith("scsearch5:")
    assert sync_calls[1][1] == "Test Artist"
    assert sync_calls[1][2] == "Test Song"
    assert audio.title == "Test Song"
    assert audio.artist == "Test Artist"
