"""Concurrency, stampede, admission-control, anti-bot, and SSRF resilience tests."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import yt_dlp

from bot import handle_message, handle_single_track
from config import AppConfig
from downloader import AudioDownloader
from helpers.antibot import CookiePoolManager, DomainAntiBotGuard
from helpers.cache import AudioCacheManager
from helpers.delivery import deliver_cached_media, deliver_gallery_files
from helpers.platforms import resolve_and_validate_redirect
from helpers.rate_limiter import UserRateLimiter
from worker import ArqRetry, process_download_job


@pytest.mark.asyncio
async def test_zero_sqlite_reads_for_default_users_when_redis_active(tmp_path):
    """Default users trigger zero SQLite opens on hot path when Redis is active."""
    cache = AudioCacheManager(redis_url="redis://fake:6379/0", cache_dir=tmp_path)
    mock_redis = MagicMock()
    mock_redis.hgetall = AsyncMock(return_value={})
    mock_redis.hset = AsyncMock(return_value=1)
    mock_redis.expire = AsyncMock(return_value=True)
    cache._redis_client = mock_redis
    cache._is_redis_active = True

    with patch.object(cache, "_read_user_prefs_sqlite") as mock_sqlite_read:
        for uid in range(10001, 10201):
            prefs = await cache.get_user_preferences_bundle(uid)
            assert prefs == {}
            # Repeat call hits fast in-memory TTL LRU
            prefs_again = await cache.get_user_preferences_bundle(uid)
            assert prefs_again == {}

    mock_sqlite_read.assert_not_called()
    assert mock_redis.hgetall.call_count == 200


@pytest.mark.asyncio
async def test_atomic_lua_lock_release_preserves_other_owner(tmp_path):
    """acquire_lock uses unique UUID lock token and Lua compare-and-delete without raw delete."""
    cache = AudioCacheManager(redis_url="redis://fake:6379/0", cache_dir=tmp_path)
    mock_redis = MagicMock()
    mock_redis.set = AsyncMock(return_value=True)
    mock_redis.eval = AsyncMock(return_value=1)
    mock_redis.delete = AsyncMock()
    cache._redis_client = mock_redis
    cache._is_redis_active = True

    async with cache.acquire_lock("viral_vid", format_id="mp4_720") as acquired:
        assert acquired is True

    _, lock_token = mock_redis.set.call_args.args
    assert isinstance(lock_token, str) and len(lock_token) == 32
    mock_redis.eval.assert_called_once()
    eval_args = mock_redis.eval.call_args.args
    assert eval_args[1] == 1
    assert eval_args[2] == "tubetapper:lock:audio:viral_vid_mp4_720"
    assert eval_args[3] == lock_token
    mock_redis.delete.assert_not_called()


@pytest.mark.asyncio
async def test_500_way_viral_stampede_single_download(tmp_path):
    """500 concurrent requests for the same viral URL perform only 1 download and deliver to all 500."""
    fake_mp3 = tmp_path / "viral.mp3"
    fake_mp3.write_bytes(b"VIRAL_MP3_BYTES")

    local_cache = AudioCacheManager(redis_url="", cache_dir=tmp_path)
    await local_cache.initialize()

    dl_calls = {"count": 0}

    def fake_download(url, out_dir=None, audio_format=None, bitrate=None):
        dl_calls["count"] += 1
        return {
            "id": "viral500id",
            "file_path": str(fake_mp3),
            "title": "Viral Song",
            "artist": "Pop Star",
            "duration": 180,
            "thumbnail_path": None,
            "filesize": 15,
            "exceeds_limit": False,
            "format": "mp3",
        }

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "viral500id"
    mock_downloader.download_audio.side_effect = fake_download

    mock_context = MagicMock()
    mock_context.bot.send_audio = AsyncMock(
        return_value=MagicMock(audio=MagicMock(file_id="CACHED_VIRAL_FILE_ID"))
    )

    async def single_user_request(idx: int):
        upd = MagicMock()
        upd.effective_chat.id = 50000 + idx
        upd.effective_user.id = 50000 + idx
        upd.effective_message.message_id = idx + 1
        upd.callback_query = None
        status = MagicMock()
        status.edit_text = AsyncMock()
        status.delete = AsyncMock()
        await handle_single_track(
            "https://youtu.be/viral500id",
            upd,
            mock_context,
            status,
            mock_downloader,
            requested_format="mp3_320",
        )

    with patch("bot.cache_manager", local_cache), \
         patch("helpers.delivery.default_cache_manager", local_cache):
        await asyncio.gather(*(single_user_request(i) for i in range(500)))

    assert dl_calls["count"] == 1
    assert mock_context.bot.send_audio.call_count == 500


@pytest.mark.asyncio
async def test_queue_admission_cap_sheds_uncached_allows_cached(monkeypatch):
    """Uncached jobs shed gracefully at queue_depth >= max_queue_depth while cached hits bypass."""
    test_cfg = AppConfig(bot_token="test", worker_mode=True, max_queue_depth=50)
    monkeypatch.setattr("bot.config", test_cfg)

    mock_update = MagicMock()
    mock_update.effective_chat.id = 900
    mock_update.effective_user.id = 900
    mock_update.effective_message.message_id = 10
    mock_update.callback_query = None
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()

    mock_pool = MagicMock()
    mock_pool.zcard = AsyncMock(return_value=50)
    mock_pool.enqueue_job = AsyncMock()
    mock_context = MagicMock()
    mock_context.application.bot_data = {"arq_pool": mock_pool}
    mock_context.bot.send_audio = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "busy_vid_1"

    # 1. Uncached -> shed gracefully
    with patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager._is_redis_active", True):
        await handle_single_track(
            "https://music.youtube.com/watch?v=busy_vid_1",
            mock_update,
            mock_context,
            mock_status,
            mock_downloader,
        )

    mock_pool.enqueue_job.assert_not_called()
    assert "High Traffic" in mock_status.edit_text.call_args.args[0]

    # 2. Cached -> bypass queue cap and deliver immediately
    cached_rec = {"file_id": "INSTANT_OK", "title": "Instant", "artist": "Artist", "duration": 100}
    with patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=cached_rec), \
         patch("bot.cache_manager._is_redis_active", True):
        await handle_single_track(
            "https://music.youtube.com/watch?v=busy_vid_1",
            mock_update,
            mock_context,
            mock_status,
            mock_downloader,
        )
    mock_context.bot.send_audio.assert_called_once()


@pytest.mark.asyncio
async def test_worker_defers_non_blockingly_on_platform_cooldown():
    """Worker raises ArqRetry(defer=...) immediately when platform has distributed cooldown."""
    if ArqRetry is None:
        pytest.skip("arq not installed")

    mock_bot = MagicMock()
    mock_bot.edit_message_text = AsyncMock()
    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = None
    mock_downloader.get_media_cache_key.return_value = "m_1234567890abcdef"

    job_data = {
        "chat_id": 123,
        "url": "https://www.instagram.com/reel/ABC/",
        "audio_format": "mp4_720",
        "status_message_id": 55,
    }

    with patch("worker.AudioDownloader", return_value=mock_downloader), \
         patch("worker.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("worker.proxy_manager._proxies", []), \
         patch("worker.domain_guard.get_distributed_cooldown", new_callable=AsyncMock, return_value=18.0):
        with pytest.raises(ArqRetry):
            await process_download_job({"bot": mock_bot, "job_try": 1}, job_data)

    mock_downloader.download_audio.assert_not_called()


def test_cookie_pool_rotation_and_secondary_impersonation(tmp_path):
    """CookiePoolManager rotates past cooled cookies; downloader falls back to secondary impersonate."""
    c1 = tmp_path / "ig_1.txt"
    c2 = tmp_path / "ig_2.txt"
    c1.write_text("# Netscape\n")
    c2.write_text("# Netscape\n")

    cfg = AppConfig(
        bot_token="test",
        download_dir=tmp_path,
        instagram_cookies_files=f"{c1},{c2}",
        domain_min_interval_sec=0.0,
    )
    pool = CookiePoolManager(cooldown_seconds=120)
    first = pool.get_cookie("instagram", cfg)
    pool.report_failure("instagram", first)
    second = pool.get_cookie("instagram", cfg)
    assert second != first
    assert second in (str(c1), str(c2))

    # Secondary TLS impersonation fallback on HTTP 403 / Cloudflare
    dl = AudioDownloader(config=cfg)
    calls = {"n": 0}

    def fake_extract(url, download=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("HTTP Error 403: Forbidden Cloudflare challenge")
        return {"id": "tt_ok", "title": "Clip", "duration": 10}

    with patch("downloader.proxy_manager._proxies", []), \
         patch.object(yt_dlp.YoutubeDL, "extract_info", side_effect=fake_extract):
        info = dl.get_video_info("https://www.tiktok.com/@user/video/999")

    assert info["id"] == "tt_ok"
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_shortlink_redirect_ssrf_blocked():
    """Malicious shortlink redirecting to link-local metadata IP is rejected cleanly."""
    mock_resp = MagicMock()
    mock_resp.status_code = 302
    mock_resp.headers = {"location": "http://169.254.169.254/latest/meta-data/"}

    mock_client = MagicMock()
    mock_client.head = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client):
        with pytest.raises(ValueError, match="Unsafe redirect target blocked"):
            await resolve_and_validate_redirect("https://vm.tiktok.com/ZMevil/")

    mock_update = MagicMock()
    mock_update.effective_user.id = 44
    mock_update.effective_chat.id = 44
    mock_update.callback_query = None
    mock_update.effective_message.text = "https://vm.tiktok.com/ZMevil/"
    mock_update.effective_message.reply_text = AsyncMock()
    mock_context = MagicMock()

    with patch("bot.rate_limiter.is_allowed", return_value=True), \
         patch("bot.resolve_and_validate_redirect", side_effect=ValueError("Unsafe redirect target blocked")):
        await handle_message(mock_update, mock_context)

    mock_update.effective_message.reply_text.assert_called_once()
    assert "Blocked Unsafe Redirect" in mock_update.effective_message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_single_image_gallery_cache_hit(tmp_path):
    """Single-image gallery delivery caches photo file_id and deliver_cached_media reuses it."""
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"JPEGDATA")

    cache = AudioCacheManager(redis_url="", cache_dir=tmp_path)
    await cache.initialize()

    mock_bot = MagicMock()
    mock_bot.send_photo = AsyncMock(
        return_value=MagicMock(photo=[MagicMock(file_id="PHOTO_FILE_123")])
    )

    await deliver_gallery_files(
        mock_bot,
        chat_id=10,
        media_paths=[str(img)],
        reply_to_message_id=5,
        video_id="m_imgkey123",
        cache_mgr=cache,
    )
    cached = await cache.get("m_imgkey123", format_id="img_single")
    assert cached is not None and cached["file_id"] == "PHOTO_FILE_123"

    mock_bot.send_photo.reset_mock()
    await deliver_cached_media(mock_bot, chat_id=11, cached=cached, format_id="img_single", reply_to_message_id=6)
    mock_bot.send_photo.assert_called_once_with(chat_id=11, photo="PHOTO_FILE_123", reply_to_message_id=6)


@pytest.mark.asyncio
async def test_distributed_redis_rate_limiter():
    """is_allowed_async evaluates Redis Lua script when Redis active and falls back safely."""
    rl = UserRateLimiter(max_requests=2, window_seconds=60)
    mock_cache = MagicMock()
    mock_cache.is_redis_active = True
    mock_cache._redis_client = MagicMock()
    mock_cache._redis_client.eval = AsyncMock(side_effect=[[1, 0], [0, 42000]])

    allowed, retry = await rl.is_allowed_async(123, cache_mgr=mock_cache)
    assert allowed is True and retry == 0.0

    allowed2, retry2 = await rl.is_allowed_async(123, cache_mgr=mock_cache)
    assert allowed2 is False and retry2 == pytest.approx(42.0)
