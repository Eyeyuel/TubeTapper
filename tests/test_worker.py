"""Tests for distributed worker job processing and local bot API integration."""

import time
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from worker import get_worker_bot, process_download_job
from helpers.cache import cache_manager


def test_get_worker_bot_configuration():
    """Test get_worker_bot respects local Bot API server configuration."""
    mock_cfg = MagicMock()
    mock_cfg.bot_token = "TEST_TOKEN"
    mock_cfg.telegram_api_server_url = "http://localhost:8081/bot"
    mock_cfg.telegram_local_mode = True

    with patch("worker.config", mock_cfg):
        bot = get_worker_bot()
        assert "http://localhost:8081/bot" in bot.base_url
        assert bot.local_mode is True


@pytest.mark.asyncio
async def test_process_download_job_cache_hit():
    """Test worker delivers cached track instantly without downloading."""
    await cache_manager.set(
        video_id="worker_cached_1",
        file_id="WORKER_FILE_ID_123",
        title="Worker Cached Song",
        artist="Worker Artist",
        duration=180,
    )

    mock_bot = MagicMock()
    mock_bot.send_audio = AsyncMock()
    mock_bot.delete_message = AsyncMock()

    job_data = {
        "chat_id": 99999,
        "url": "https://youtu.be/worker_cached_1",
        "reply_to_message_id": 12,
        "status_message_id": 15,
    }

    ctx = {"bot": mock_bot}
    result = await process_download_job(ctx, job_data)

    assert result["status"] == "cached"
    assert result["video_id"] == "worker_cached_1"
    mock_bot.send_audio.assert_called_once()
    _, send_kwargs = mock_bot.send_audio.call_args
    assert send_kwargs.get("reply_markup") is not None
    assert send_kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "fmt:mp4_720:worker_cached_1"
    mock_bot.delete_message.assert_called_once_with(chat_id=99999, message_id=15)


@pytest.mark.asyncio
async def test_process_download_job_fresh_download(tmp_path):
    """Test worker executes download, uploads audio, and caches file_id."""
    fake_audio = tmp_path / "song.mp3"
    fake_audio.write_bytes(b"FAKE_MP3_CONTENT")

    test_vid_id = f"fresh_test_{time.time()}"

    mock_bot = MagicMock()
    mock_audio_msg = MagicMock()
    mock_audio_msg.audio.file_id = "NEW_WORKER_FILE_ID"
    mock_audio_msg.video = None
    mock_bot.send_audio = AsyncMock(return_value=mock_audio_msg)
    mock_bot.delete_message = AsyncMock()
    mock_bot.send_chat_action = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = test_vid_id
    mock_downloader.download_audio.return_value = {
        "file_path": str(fake_audio),
        "title": "Fresh Song",
        "artist": "Fresh Artist",
        "duration": 210,
        "thumbnail_path": None,
        "exceeds_limit": False,
        "filesize": len(fake_audio.read_bytes()),
    }

    job_data = {
        "chat_id": 88888,
        "url": f"https://youtu.be/{test_vid_id}",
        "reply_to_message_id": 101,
        "status_message_id": 102,
        "audio_format": "mp3",
        "bitrate": 192,
    }

    with patch("worker.AudioDownloader", return_value=mock_downloader):
        ctx = {"bot": mock_bot}
        result = await process_download_job(ctx, job_data)

        assert result["status"] == "success"
        assert result["title"] == "Fresh Song"
        mock_bot.send_audio.assert_called_once()
        mock_bot.delete_message.assert_called_once_with(chat_id=88888, message_id=102)

        # Check newly uploaded file was saved to cache
        cached = await cache_manager.get(test_vid_id)
        assert cached is not None
        assert cached["file_id"] == "NEW_WORKER_FILE_ID"


@pytest.mark.asyncio
async def test_process_download_job_post_lock_cache_hit():
    """Verify worker acquires stampede lock and delivers cached file if another worker populated it."""
    from contextlib import asynccontextmanager

    mock_bot = MagicMock()
    mock_bot.send_audio = AsyncMock()
    mock_bot.send_chat_action = AsyncMock()
    mock_bot.delete_message = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "stampede_vid_1"

    cached_record = {
        "file_id": "POST_LOCK_FILE_ID",
        "title": "Viral Track",
        "artist": "Pop Star",
        "duration": 185,
    }

    @asynccontextmanager
    async def fake_lock(video_id, format_id="mp3"):
        yield True

    # 1st get (pre-lock) returns None; 2nd get (post-lock) returns cached_record
    with patch("worker.AudioDownloader", return_value=mock_downloader), \
         patch("worker.cache_manager.acquire_lock", side_effect=fake_lock) as mock_lock, \
         patch("worker.cache_manager.get", new_callable=AsyncMock, side_effect=[None, cached_record]):
        result = await process_download_job(
            {"bot": mock_bot},
            {
                "chat_id": 777,
                "url": "https://youtu.be/stampede_vid_1",
                "audio_format": "mp3_320",
                "status_message_id": 44,
            },
        )

    mock_lock.assert_called_once_with("stampede_vid_1", format_id="mp3_320")
    mock_downloader.download_audio.assert_not_called()
    mock_bot.send_audio.assert_called_once()
    mock_bot.delete_message.assert_called_once_with(chat_id=777, message_id=44)
    assert result["status"] == "cached"


@pytest.mark.asyncio
async def test_process_download_job_retries_transient_then_notifies_on_final():
    """Verify transient errors raise on first attempt and notify user on final attempt."""
    mock_bot = MagicMock()
    mock_bot.edit_message_text = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "err_vid_1"
    mock_downloader.download_audio.side_effect = RuntimeError("HTTP Error 500: Internal Server Error")

    job_data = {
        "chat_id": 555,
        "url": "https://youtu.be/err_vid_1",
        "audio_format": "mp3_192",
        "status_message_id": 91,
    }

    with patch("worker.AudioDownloader", return_value=mock_downloader), \
         patch("worker.cache_manager.get", new_callable=AsyncMock, return_value=None):
        # Attempt 1 (< max_tries): informs retry and raises for ARQ
        with pytest.raises(RuntimeError):
            await process_download_job({"bot": mock_bot, "job_try": 1}, job_data)

        assert "retrying" in mock_bot.edit_message_text.call_args.kwargs["text"].lower()

        # Attempt 2 (>= max_tries): formats user-friendly error and returns error dict
        result = await process_download_job({"bot": mock_bot, "job_try": 2}, job_data)
        assert result["status"] == "error"
        assert "YouTube Server Issue" in mock_bot.edit_message_text.call_args.kwargs["text"]


@pytest.mark.asyncio
async def test_on_job_error_notifies_user_on_exhausted_retries():
    """Verify ARQ on_job_error updates user's status message when retries are exhausted."""
    from worker import on_job_error

    mock_bot = MagicMock()
    mock_bot.edit_message_text = AsyncMock()

    job_data = {"chat_id": 321, "status_message_id": 654}
    await on_job_error(
        {"bot": mock_bot, "job_try": 2},
        "process_download_job",
        (job_data,),
        {},
        RuntimeError("Connection reset"),
    )

    mock_bot.edit_message_text.assert_called_once()
    kwargs = mock_bot.edit_message_text.call_args.kwargs
    assert kwargs["chat_id"] == 321
    assert kwargs["message_id"] == 654
    assert "Connection Timeout" in kwargs["text"]
