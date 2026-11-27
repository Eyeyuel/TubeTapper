"""Tests for bot handlers, regex parsing, and workflows in bot.py."""

from unittest.mock import AsyncMock, MagicMock, patch
from pathlib import Path
import pytest

from bot import (
    BOT_COMMANDS,
    ONBOARDING_DESCRIPTION,
    SHORT_DESCRIPTION,
    YOUTUBE_URL_REGEX,
    create_bot_app,
    handle_message,
    handle_playlist,
    handle_single_track,
    help_command,
    on_startup,
    start_command,
    status_command,
)


def test_youtube_url_regex():
    """Test regex matching against various YouTube and non-YouTube URLs."""
    valid_urls = [
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "http://youtube.com/watch?v=dQw4w9WgXcQ&t=10s",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://music.youtube.com/playlist?list=OLAK5uy_12345",
        "https://youtu.be/dQw4w9WgXcQ",
        "https://youtu.be/dQw4w9WgXcQ?si=12345678",
        "https://www.youtube.com/playlist?list=PL1234567890abcdef",
        "https://youtube.com/shorts/abc12345678",
        "https://www.youtube.com/live/dQw4w9WgXcQ",
        "https://www.youtube.com/embed/dQw4w9WgXcQ",
        "https://www.youtube.com/watch?v=hpyn5amYwCY&list=PLx3zFT7knx14i0_n7ou8AZ3h_dh-ARWh6",
        "https://www.youtube.com/watch?v=i_kF4zLNKio&list=RDJzSUgOmP66Q&index=5",
        "Check this out: https://youtu.be/dQw4w9WgXcQ! It is cool.",
    ]
    for text in valid_urls:
        match = YOUTUBE_URL_REGEX.search(text)
        assert match is not None, f"Failed to match valid URL in: {text}"

    invalid_texts = [
        "https://spotify.com/track/123",
        "https://soundcloud.com/artist/track",
        "Just a regular message without links",
        "www.notyoutube.com/video",
    ]
    for text in invalid_texts:
        match = YOUTUBE_URL_REGEX.search(text)
        assert match is None, f"Should not match invalid text: {text}"


def test_create_bot_app_handlers():
    """Test that create_bot_app registers the expected command and message handlers."""
    app = create_bot_app(token="123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ")
    handlers = app.handlers.get(0, [])

    # Verify command handlers are registered
    command_names = set()
    for h in handlers:
        if hasattr(h, "commands") and h.commands:
            command_names.update(h.commands)

    assert "start" in command_names
    assert "help" in command_names
    assert "status" in command_names

    # Verify concurrent updates and non-blocking handler execution
    assert app.concurrent_updates == 256
    for h in handlers:
        assert h.block is False


@pytest.mark.asyncio
async def test_onboarding_descriptions_and_startup():
    """Test Telegram native onboarding description, short description, and menu commands."""
    assert len(ONBOARDING_DESCRIPTION) <= 512, "Telegram description limit is 512 chars"
    assert len(SHORT_DESCRIPTION) <= 120, "Telegram short description limit is 120 chars"
    assert len(BOT_COMMANDS) >= 4

    mock_app = MagicMock()
    mock_app.bot.set_my_description = AsyncMock()
    mock_app.bot.set_my_short_description = AsyncMock()
    mock_app.bot.set_my_commands = AsyncMock()
    mock_app.bot.set_chat_menu_button = AsyncMock()

    with patch("bot.cache_manager.initialize", new_callable=AsyncMock) as mock_init, \
         patch("bot.start_metrics_server"):
        await on_startup(mock_app)
        mock_init.assert_called_once()
        mock_app.bot.set_my_description.assert_called_once_with(description=ONBOARDING_DESCRIPTION)
        mock_app.bot.set_my_short_description.assert_called_once_with(short_description=SHORT_DESCRIPTION)
        assert mock_app.bot.set_my_commands.call_count == 2
        mock_app.bot.set_chat_menu_button.assert_called_once()


@pytest.mark.asyncio
async def test_start_command():
    """Test /start command sends a markdown welcome message."""
    mock_update = MagicMock()
    mock_update.effective_message.reply_text = AsyncMock()
    mock_context = MagicMock()

    await start_command(mock_update, mock_context)
    mock_update.effective_message.reply_text.assert_called_once()
    args, kwargs = mock_update.effective_message.reply_text.call_args
    assert "Welcome" in args[0]
    assert kwargs.get("parse_mode") == "Markdown"


@pytest.mark.asyncio
async def test_help_command():
    """Test /help command sends instructions and limits."""
    mock_update = MagicMock()
    mock_update.effective_message.reply_text = AsyncMock()
    mock_context = MagicMock()

    await help_command(mock_update, mock_context)
    mock_update.effective_message.reply_text.assert_called_once()
    args, _ = mock_update.effective_message.reply_text.call_args
    assert "How to Use" in args[0]


@pytest.mark.asyncio
async def test_status_command():
    """Test /status command reports online status and cache/concurrency stats."""
    mock_update = MagicMock()
    mock_update.effective_message.reply_text = AsyncMock()
    mock_context = MagicMock()

    mock_update.effective_user.id = 12345 # non-admin

    await status_command(mock_update, mock_context)
    mock_update.effective_message.reply_text.assert_called_once()
    args, _ = mock_update.effective_message.reply_text.call_args
    assert "TubeTapper is Online!" in args[0]
    assert "Active Downloads" in args[0]


@pytest.mark.asyncio
async def test_handle_single_track_flow(tmp_path):
    """Test single track workflow downloads audio, calls send_audio, and cleans up."""
    fake_mp3 = tmp_path / "song.mp3"
    fake_mp3.write_bytes(b"TEST_AUDIO")

    mock_track_data = {
        "file_path": str(fake_mp3),
        "title": "Song Title",
        "artist": "Artist Name",
        "duration": 200,
        "thumbnail_path": None,
        "filesize": 1024,
        "exceeds_limit": False,
    }

    mock_update = MagicMock()
    mock_update.effective_chat.id = 12345
    mock_update.effective_message.message_id = 99
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()

    mock_context = MagicMock()
    mock_context.bot.send_audio = AsyncMock(
        return_value=MagicMock(audio=MagicMock(file_id="CQACAgQAAxkBAAIC123"))
    )

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "uncached_test_id"
    mock_downloader.download_audio.return_value = mock_track_data

    with patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None):
        await handle_single_track(
            "https://music.youtube.com/watch?v=uncached_test_id",
            mock_update,
            mock_context,
            mock_status,
            mock_downloader,
        )

    # Verify send_audio was called with correct parameters
    mock_context.bot.send_audio.assert_called_once()
    _, kwargs = mock_context.bot.send_audio.call_args
    assert kwargs["chat_id"] == 12345
    assert kwargs["title"] == "Song Title"
    assert kwargs["performer"] == "Artist Name"
    assert kwargs["duration"] == 200

    # Verify cleanup was invoked
    mock_downloader.cleanup_files.assert_called_once_with(str(fake_mp3), None)


@pytest.mark.asyncio
async def test_handle_single_track_cache_hit_flow():
    """Test single track cache hit delivers audio instantly without downloading."""
    from helpers.cache import cache_manager

    # Prime cache with a known track
    await cache_manager.set(
        video_id="cached_vid_99",
        file_id="FILE_ID_CACHED",
        title="Cached Song",
        artist="Cached Artist",
        duration=150,
    )

    mock_update = MagicMock()
    mock_update.effective_chat.id = 12345
    mock_update.effective_message.message_id = 99
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()

    mock_context = MagicMock()
    mock_context.bot.send_audio = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "cached_vid_99"

    await handle_single_track(
        "https://music.youtube.com/watch?v=cached_vid_99",
        mock_update,
        mock_context,
        mock_status,
        mock_downloader,
    )

    # Verify download_audio was NEVER invoked because it hit the cache
    mock_downloader.download_audio.assert_not_called()

    # Verify send_audio was called immediately with the cached file_id
    mock_context.bot.send_audio.assert_called_once()
    _, kwargs = mock_context.bot.send_audio.call_args
    assert kwargs["audio"] == "FILE_ID_CACHED"
    assert kwargs["title"] == "Cached Song"


@pytest.mark.asyncio
async def test_handle_playlist_flow(tmp_path):
    """Test playlist workflow processes each item and delivers tracks."""
    fake_mp3_1 = tmp_path / "p1.mp3"
    fake_mp3_2 = tmp_path / "p2.mp3"
    fake_mp3_1.write_bytes(b"P1")
    fake_mp3_2.write_bytes(b"P2")

    mock_update = MagicMock()
    mock_update.effective_chat.id = 12345
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()

    mock_context = MagicMock()
    mock_context.bot.send_audio = AsyncMock()
    mock_context.bot.send_message = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.get_playlist_info.return_value = {
        "title": "Test Playlist",
        "total_tracks": 2,
    }

    # Simulate generator yielding 2 tracks
    async def mock_stream(url, *args, **kwargs):
        yield (
            1,
            2,
            {
                "file_path": str(fake_mp3_1),
                "title": "Track 1",
                "artist": "Artist 1",
                "duration": 100,
                "thumbnail_path": None,
                "exceeds_limit": False,
            },
            None,
        )
        yield (
            2,
            2,
            {
                "file_path": str(fake_mp3_2),
                "title": "Track 2",
                "artist": "Artist 2",
                "duration": 120,
                "thumbnail_path": None,
                "exceeds_limit": False,
            },
            None,
        )

    mock_downloader.stream_playlist_tracks = mock_stream

    await handle_playlist(
        "https://www.youtube.com/playlist?list=PL_test",
        mock_update,
        mock_context,
        mock_status,
        mock_downloader,
    )

    # Verify send_audio was called twice
    assert mock_context.bot.send_audio.call_count == 2
    assert mock_downloader.cleanup_files.call_count == 2
    # Verify status message was reposted to trail below uploaded tracks
    assert mock_context.bot.send_message.call_count >= 2


@pytest.mark.asyncio
async def test_pending_playlist_url_lru_bounding():
    """Verify pending playlist URL store caps size and resolves URLs accurately."""
    from bot import (
        MAX_PENDING_PLAYLIST_URLS,
        PENDING_PLAYLIST_URLS,
        resolve_pending_playlist_url,
        store_pending_playlist_url,
    )

    PENDING_PLAYLIST_URLS.clear()
    for i in range(MAX_PENDING_PLAYLIST_URLS + 5):
        await store_pending_playlist_url(f"key_{i}", f"https://www.youtube.com/playlist?list=PL_{i}")

    assert len(PENDING_PLAYLIST_URLS) == MAX_PENDING_PLAYLIST_URLS
    # Oldest 5 entries should have been evicted
    assert "key_0" not in PENDING_PLAYLIST_URLS
    assert await resolve_pending_playlist_url("key_5") == "https://www.youtube.com/playlist?list=PL_5"
    # Missing key falls back to canonical YouTube URL
    assert await resolve_pending_playlist_url("PL_unknown") == "https://www.youtube.com/playlist?list=PL_unknown"


@pytest.mark.asyncio
async def test_handle_playlist_cached_video_sends_video_chat_action():
    """Verify cached playlist video delivery sends UPLOAD_VIDEO chat action."""
    mock_update = MagicMock()
    mock_update.effective_chat.id = 54321
    mock_update.effective_user.id = 54321
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()

    mock_context = MagicMock()
    mock_context.bot.send_video = AsyncMock()
    mock_context.bot.send_chat_action = AsyncMock()
    mock_context.bot.send_message = AsyncMock()

    mock_downloader = MagicMock()
    mock_downloader.get_playlist_info.return_value = {
        "title": "Video Playlist",
        "total_tracks": 1,
    }

    async def mock_stream(url, *args, **kwargs):
        yield (
            1,
            1,
            {
                "id": "vid1",
                "is_cached": True,
                "file_id": "CACHED_VID_1",
                "title": "Clip 1",
                "artist": "Creator 1",
                "duration": 30,
            },
            None,
        )

    mock_downloader.stream_playlist_tracks = mock_stream

    await handle_playlist(
        "https://www.youtube.com/playlist?list=PL_vid",
        mock_update,
        mock_context,
        mock_status,
        mock_downloader,
        requested_format="mp4_720",
    )

    mock_context.bot.send_chat_action.assert_called_with(chat_id=54321, action="upload_video")
    mock_context.bot.send_video.assert_called_once()


@pytest.mark.asyncio
async def test_worker_mode_dispatch_skips_bot_side_lock(monkeypatch):
    """Verify bot.py enqueues ARQ job directly without prematurely holding/releasing stampede lock."""
    from config import AppConfig

    test_cfg = AppConfig(bot_token="test", worker_mode=True)
    monkeypatch.setattr("bot.config", test_cfg)

    mock_update = MagicMock()
    mock_update.effective_chat.id = 111
    mock_update.effective_user.id = 111
    mock_update.effective_message.message_id = 22
    mock_status = MagicMock()
    mock_status.message_id = 33
    mock_status.edit_text = AsyncMock()

    mock_pool = MagicMock()
    mock_pool.enqueue_job = AsyncMock()
    mock_context = MagicMock()
    mock_context.application.bot_data = {"arq_pool": mock_pool}

    mock_downloader = MagicMock()
    mock_downloader.extract_video_id.return_value = "vid_worker_q"

    with patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager._is_redis_active", True), \
         patch("bot.cache_manager.acquire_lock") as mock_lock:
        await handle_single_track(
            "https://music.youtube.com/watch?v=vid_worker_q",
            mock_update,
            mock_context,
            mock_status,
            mock_downloader,
        )

    mock_lock.assert_not_called()
    mock_pool.enqueue_job.assert_called_once()


@pytest.mark.asyncio
async def test_on_shutdown_cancels_active_playlists_and_closes_pools():
    """Verify on_shutdown signals active playlist cancellation events and closes cache/ARQ."""
    import asyncio
    from bot import ACTIVE_PLAYLIST_CANCELLATIONS, on_shutdown

    cancel_ev = asyncio.Event()
    ACTIVE_PLAYLIST_CANCELLATIONS[98765] = cancel_ev

    mock_pool = MagicMock()
    mock_pool.close = AsyncMock()
    mock_app = MagicMock()
    mock_app.bot_data = {"arq_pool": mock_pool}

    # Clear entry shortly after cancel_ev is set to simulate playlist loop exiting
    async def clear_soon():
        while not cancel_ev.is_set():
            await asyncio.sleep(0.01)
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(98765, None)

    cleaner_task = asyncio.create_task(clear_soon())
    try:
        with patch("bot.cache_manager.close", new_callable=AsyncMock) as mock_cache_close:
            await on_shutdown(mock_app)
            assert cancel_ev.is_set()
            mock_cache_close.assert_called_once()
            mock_pool.close.assert_called_once()
    finally:
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(98765, None)
        if not cleaner_task.done():
            cleaner_task.cancel()


def test_resolve_origin_reply_id_preserves_user_request_context():
    """Verify _resolve_origin_reply_id points delivered media at user's original link/query."""
    from bot import _resolve_origin_reply_id

    # 1. Direct message -> replies to user's message
    direct_update = MagicMock()
    direct_update.callback_query = None
    direct_update.effective_message.message_id = 100
    assert _resolve_origin_reply_id(direct_update) == 100

    # 2. Callback from search/format picker replying to user's query (id=50) -> replies to 50
    cb_picker = MagicMock()
    cb_picker.callback_query.data = "dl:vid1"
    cb_picker.callback_query.message.reply_to_message.message_id = 50
    assert _resolve_origin_reply_id(cb_picker) == 50

    # 3. Callback from delivered media without reply_to_message -> replies to delivered media (id=77)
    cb_media = MagicMock()
    cb_media.callback_query.data = "fmt:mp4_720:vid1"
    cb_media.callback_query.message.reply_to_message = None
    cb_media.callback_query.message.audio = MagicMock()
    cb_media.callback_query.message.video = None
    cb_media.callback_query.message.message_id = 77
    assert _resolve_origin_reply_id(cb_media) == 77

    # 4. Callback from standalone bot prompt (e.g. after /search cmd deleted) -> None (not deleted prompt)
    cb_orphan = MagicMock()
    cb_orphan.callback_query.data = "dl:vid1"
    cb_orphan.callback_query.message.reply_to_message = None
    cb_orphan.callback_query.message.audio = None
    cb_orphan.callback_query.message.video = None
    cb_orphan.callback_query.message.message_id = 88
    assert _resolve_origin_reply_id(cb_orphan) is None


@pytest.mark.asyncio
async def test_single_active_menu_and_private_command_cleanup():
    """Verify _send_clean_menu deletes stale menus and private typed commands, while sparing groups."""
    from bot import ACTIVE_MENU_MESSAGES, handle_callback_query, settings_command

    ACTIVE_MENU_MESSAGES.clear()
    chat_id = 551122

    # 1. Private DM: /start deletes typed /start command and tracks menu message id=10
    mock_context = MagicMock()
    mock_context.bot.delete_message = AsyncMock()

    dm_update_1 = MagicMock()
    dm_update_1.effective_chat.id = chat_id
    dm_update_1.effective_chat.type = "private"
    dm_update_1.effective_user.id = 551122
    dm_update_1.effective_message.delete = AsyncMock()
    dm_update_1.effective_message.reply_text = AsyncMock(return_value=MagicMock(message_id=10))

    await start_command(dm_update_1, mock_context)
    dm_update_1.effective_message.delete.assert_called_once()
    assert ACTIVE_MENU_MESSAGES[chat_id] == 10

    # 2. Private DM: /settings deletes previous menu (id=10), deletes typed /settings, tracks id=20
    dm_update_2 = MagicMock()
    dm_update_2.effective_chat.id = chat_id
    dm_update_2.effective_chat.type = "private"
    dm_update_2.effective_user.id = 551122
    dm_update_2.effective_message.delete = AsyncMock()
    dm_update_2.effective_message.reply_text = AsyncMock(return_value=MagicMock(message_id=20))

    await settings_command(dm_update_2, mock_context)
    mock_context.bot.delete_message.assert_called_once_with(chat_id=chat_id, message_id=10)
    dm_update_2.effective_message.delete.assert_called_once()
    assert ACTIVE_MENU_MESSAGES[chat_id] == 20

    # 3. Dismiss clears chat_id from ACTIVE_MENU_MESSAGES
    q_dismiss = MagicMock()
    q_dismiss.data = "cb:dismiss"
    q_dismiss.answer = AsyncMock()
    q_dismiss.message.chat_id = chat_id
    q_dismiss.message.message_id = 20
    q_dismiss.message.delete = AsyncMock()
    cb_update = MagicMock()
    cb_update.effective_user.id = 551122
    cb_update.callback_query = q_dismiss
    await handle_callback_query(cb_update, mock_context)
    assert chat_id not in ACTIVE_MENU_MESSAGES

    # 4. Group chat: typed /help command is NOT deleted
    group_chat_id = -100999
    grp_update = MagicMock()
    grp_update.effective_chat.id = group_chat_id
    grp_update.effective_chat.type = "group"
    grp_update.effective_user.id = 551122
    grp_update.effective_message.delete = AsyncMock()
    grp_update.effective_message.reply_text = AsyncMock(return_value=MagicMock(message_id=30))

    await help_command(grp_update, mock_context)
    grp_update.effective_message.delete.assert_not_called()
    assert ACTIVE_MENU_MESSAGES[group_chat_id] == 30
    ACTIVE_MENU_MESSAGES.clear()
