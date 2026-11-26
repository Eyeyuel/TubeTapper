"""Tests for shared media delivery helpers in helpers/delivery.py."""

from unittest.mock import AsyncMock, MagicMock
import pytest

from helpers.delivery import (
    deliver_cached_media,
    send_upload_action_safe,
    upload_and_cache_media,
)


@pytest.mark.asyncio
async def test_send_upload_action_safe():
    """Verify upload action sends video or voice chat action without raising on error."""
    mock_bot = MagicMock()
    mock_bot.send_chat_action = AsyncMock()

    await send_upload_action_safe(mock_bot, 123, is_video=True)
    mock_bot.send_chat_action.assert_called_once()
    _, kwargs = mock_bot.send_chat_action.call_args
    assert kwargs["action"] == "upload_video"

    mock_bot.send_chat_action.side_effect = RuntimeError("Network glitch")
    # Should swallow non-fatal error cleanly
    await send_upload_action_safe(mock_bot, 123, is_video=False)


@pytest.mark.asyncio
async def test_deliver_cached_media_video_and_audio():
    """Verify deliver_cached_media routes mp4_* to send_video and mp3_* to send_audio."""
    mock_bot = MagicMock()
    mock_bot.send_video = AsyncMock()
    mock_bot.send_audio = AsyncMock()

    cached = {
        "file_id": "FILE_XYZ",
        "title": "Cool Track",
        "artist": "Cool Artist",
        "duration": 195,
    }

    await deliver_cached_media(mock_bot, 1001, cached, "mp4_720", reply_to_message_id=55)
    mock_bot.send_video.assert_called_once()
    _, v_kwargs = mock_bot.send_video.call_args
    assert v_kwargs["video"] == "FILE_XYZ"
    assert v_kwargs["caption"] == "Cool Track - Cool Artist"
    assert v_kwargs["reply_to_message_id"] == 55

    await deliver_cached_media(mock_bot, 1001, cached, "mp3_320")
    mock_bot.send_audio.assert_called_once()
    _, a_kwargs = mock_bot.send_audio.call_args
    assert a_kwargs["audio"] == "FILE_XYZ"
    assert a_kwargs["title"] == "Cool Track"
    assert a_kwargs["performer"] == "Cool Artist"
    assert "reply_to_message_id" not in a_kwargs


@pytest.mark.asyncio
async def test_upload_and_cache_media_persists_file_id(tmp_path):
    """Verify upload_and_cache_media uploads media + thumb and saves file_id to cache."""
    media_file = tmp_path / "clip.mp4"
    thumb_file = tmp_path / "thumb.jpg"
    media_file.write_bytes(b"MP4DATA")
    thumb_file.write_bytes(b"JPGDATA")

    mock_msg = MagicMock()
    mock_msg.video = MagicMock(file_id="VID_FILE_ID_777")
    mock_msg.audio = None

    mock_bot = MagicMock()
    mock_bot.send_video = AsyncMock(return_value=mock_msg)

    mock_cache = MagicMock()
    mock_cache.set = AsyncMock()

    track_data = {
        "file_path": str(media_file),
        "thumbnail_path": str(thumb_file),
        "title": "Short Clip",
        "artist": "Creator",
        "duration": 42,
        "filesize": 7,
    }

    result = await upload_and_cache_media(
        bot=mock_bot,
        chat_id=2002,
        track_data=track_data,
        format_id="mp4_720",
        video_id="vid_short_1",
        cache_mgr=mock_cache,
    )

    assert result is mock_msg
    mock_bot.send_video.assert_called_once()
    _, kwargs = mock_bot.send_video.call_args
    assert "thumbnail" in kwargs
    mock_cache.set.assert_called_once_with(
        video_id="vid_short_1",
        file_id="VID_FILE_ID_777",
        title="Short Clip",
        artist="Creator",
        duration=42,
        format_id="mp4_720",
        file_size=7,
    )
