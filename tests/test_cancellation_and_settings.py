"""Tests for playlist cancellation, audio settings, callback queries, and progress rendering."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from bot import (
    ACTIVE_PLAYLIST_CANCELLATIONS,
    build_cancel_keyboard,
    build_settings_keyboard,
    handle_callback_query,
    settings_command,
    get_user_audio_format,
    get_user_preferences,
)
from helpers.progress import render_progress_bar
from helpers.cache import cache_manager


def test_render_progress_bar():
    """Test progress bar strings across various percentages."""
    bar_0 = render_progress_bar(0)
    assert "[░░░░░░░░░░] 0%" in bar_0

    bar_50 = render_progress_bar(50)
    assert "[█████░░░░░] 50%" in bar_50

    bar_100 = render_progress_bar(100)
    assert "[██████████] 100%" in bar_100

    bar_over = render_progress_bar(150)
    assert "[██████████] 100%" in bar_over


def test_build_settings_keyboard():
    """Test settings keyboard styles active preferences with style='success' across all 3 sections."""
    # Test audio preference styles (Row 2)
    kb_192 = build_settings_keyboard("auto", "mp3_192", "mp4_720")
    assert kb_192.inline_keyboard[2][0].style == "success"
    assert kb_192.inline_keyboard[2][1].style is None

    kb_320 = build_settings_keyboard("auto", "mp3_320", "mp4_720")
    assert kb_320.inline_keyboard[2][1].style == "success"

    kb_m4a = build_settings_keyboard("auto", "m4a", "mp4_720")
    assert kb_m4a.inline_keyboard[2][2].style == "success"

    # Test mode preference styles (Row 0 & 1)
    kb_ask = build_settings_keyboard("ask", "mp3_320", "mp4_720")
    assert kb_ask.inline_keyboard[0][1].style == "success"
    assert kb_ask.inline_keyboard[0][0].style is None

    # Test video quality styles (Row 3)
    kb_1080 = build_settings_keyboard("auto", "mp3_320", "mp4_1080")
    assert kb_1080.inline_keyboard[3][2].style == "success"
    assert kb_1080.inline_keyboard[3][0].style is None


def test_build_cancel_keyboard():
    """Test playlist cancel keyboard has danger red style."""
    kb = build_cancel_keyboard(9988)
    assert len(kb.inline_keyboard) == 1
    assert kb.inline_keyboard[0][0].callback_data == "cancel_pl:9988"
    assert kb.inline_keyboard[0][0].style == "danger"
    assert "Cancel" in kb.inline_keyboard[0][0].text


@pytest.mark.asyncio
async def test_settings_command_renders_options():
    """Test /settings command retrieves preference and replies with options."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 555
    mock_update.effective_message.reply_text = AsyncMock()
    mock_context = MagicMock()

    await settings_command(mock_update, mock_context)
    mock_update.effective_message.reply_text.assert_called_once()
    call_args = mock_update.effective_message.reply_text.call_args
    assert "Download Settings" in call_args[0][0]
    assert call_args[1].get("reply_markup") is not None


@pytest.mark.asyncio
async def test_callback_set_format():
    """Test callback query for changing audio format."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 777
    mock_query = MagicMock()
    mock_query.data = "set_fmt:mp3_320"
    mock_query.answer = AsyncMock()
    mock_query.edit_message_reply_markup = AsyncMock()
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    await handle_callback_query(mock_update, mock_context)

    # Format updated
    fmt, bitrate = await get_user_audio_format(777)
    assert fmt == "mp3"
    assert bitrate == 320
    mock_query.answer.assert_called_once()


@pytest.mark.asyncio
async def test_callback_cancel_playlist():
    """Test callback query triggers active cancellation event."""
    chat_id = 443322
    cancel_event = asyncio.Event()
    ACTIVE_PLAYLIST_CANCELLATIONS[chat_id] = cancel_event

    try:
        assert not cancel_event.is_set()

        mock_update = MagicMock()
        mock_query = MagicMock()
        mock_query.data = f"cancel_pl:{chat_id}"
        mock_query.answer = AsyncMock()
        mock_update.callback_query = mock_query
        mock_context = MagicMock()

        await handle_callback_query(mock_update, mock_context)

        assert cancel_event.is_set()
        mock_query.answer.assert_called_once()
    finally:
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(chat_id, None)


@pytest.mark.asyncio
async def test_callback_download_track():
    """Test callback query dl:<video_id> initiates download."""
    mock_update = MagicMock()
    mock_query = MagicMock()
    mock_query.data = "dl:test_vid_xyz"
    mock_query.answer = AsyncMock()
    mock_status_msg = MagicMock()
    mock_query.message.reply_text = AsyncMock(return_value=mock_status_msg)
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    with patch("bot.handle_single_track", new_callable=AsyncMock) as mock_handle:
        await handle_callback_query(mock_update, mock_context)

        mock_query.answer.assert_called_once()
        mock_handle.assert_called_once()
        args = mock_handle.call_args[0]
        assert "test_vid_xyz" in args[0]


def test_build_format_picker_and_delivery_switch_keyboards():
    """Test 6-button format picker and 1-tap delivery quick switch keyboards."""
    from bot import build_format_picker_keyboard, build_delivery_switch_keyboard

    # Format picker for single track (fmt: prefix + Cancel row)
    single_kb = build_format_picker_keyboard("vid_123", is_playlist=False)
    assert len(single_kb.inline_keyboard) == 3
    assert "fmt:mp3_320:vid_123" in single_kb.inline_keyboard[0][1].callback_data
    assert "fmt:mp4_720:vid_123" in single_kb.inline_keyboard[1][1].callback_data
    assert single_kb.inline_keyboard[2][0].callback_data == "cb:dismiss"
    assert "Cancel" in single_kb.inline_keyboard[2][0].text

    # Format picker for playlist (plfmt: prefix)
    pl_kb = build_format_picker_keyboard("pl_abc", is_playlist=True)
    assert "plfmt:mp3_320:pl_abc" in pl_kb.inline_keyboard[0][1].callback_data
    assert "plfmt:mp4_1080:pl_abc" in pl_kb.inline_keyboard[1][2].callback_data

    # Delivery switch when delivered as video -> offers audio extraction with primary style
    vid_delivered_kb = build_delivery_switch_keyboard("vid_123", current_format="mp4_720")
    assert "fmt:mp3_320:vid_123" in vid_delivered_kb.inline_keyboard[0][0].callback_data
    assert "Extract" in vid_delivered_kb.inline_keyboard[0][0].text
    assert vid_delivered_kb.inline_keyboard[0][0].style == "primary"

    # Delivery switch when delivered as audio -> offers video download with primary style
    aud_delivered_kb = build_delivery_switch_keyboard("vid_123", current_format="mp3_320")
    assert "fmt:mp4_720:vid_123" in aud_delivered_kb.inline_keyboard[0][0].callback_data
    assert "Video" in aud_delivered_kb.inline_keyboard[0][0].text
    assert aud_delivered_kb.inline_keyboard[0][0].style == "primary"


@pytest.mark.asyncio
async def test_callback_mode_and_quality_updates():
    """Test callback queries for set_mode and set_vid."""
    from bot import get_user_preferences

    mock_update = MagicMock()
    mock_update.effective_user.id = 888
    mock_query = MagicMock()
    mock_query.answer = AsyncMock()
    mock_query.edit_message_reply_markup = AsyncMock()
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    # Test set_mode
    mock_query.data = "set_mode:ask"
    await handle_callback_query(mock_update, mock_context)
    mode, _, _ = await get_user_preferences(888)
    assert mode == "ask"

    # Test set_vid
    mock_query.data = "set_vid:mp4_1080"
    await handle_callback_query(mock_update, mock_context)
    _, _, vid = await get_user_preferences(888)
    assert vid == "mp4_1080"


@pytest.mark.asyncio
async def test_legacy_format_migration_and_video_quality_persistence():
    """Verify that old mp4 stored in audio_format is cleaned up and does not overwrite video_quality."""
    user_id = 999111
    # Simulate legacy state: audio_format has mp4_1080, and video_quality was just chosen as mp4_480
    await cache_manager.set_user_setting(user_id, "audio_format", "mp4_1080")
    await cache_manager.set_user_setting(user_id, "video_quality", "mp4_480")

    mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
    assert vid_fmt == "mp4_480", "Explicit video_quality must NOT be overwritten by old audio_format"
    assert audio_fmt == "mp3_320", "Legacy audio_format must be normalized to mp3_320"

    # Verify settings keyboard renders green on 480p
    kb = build_settings_keyboard(mode, audio_fmt, vid_fmt)
    assert kb.inline_keyboard[3][0].style == "success"  # 480p is green
    assert kb.inline_keyboard[3][2].style is None       # 1080p is unselected


@pytest.mark.asyncio
async def test_callback_dismiss_deletes_prompt_message():
    """Verify cb:dismiss deletes the picker/search prompt cleanly."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 12345
    mock_query = MagicMock()
    mock_query.data = "cb:dismiss"
    mock_query.answer = AsyncMock()
    mock_query.message.delete = AsyncMock()
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    await handle_callback_query(mock_update, mock_context)
    mock_query.answer.assert_called_once()
    mock_query.message.delete.assert_called_once()


@pytest.mark.asyncio
async def test_fmt_callback_morphs_text_picker_and_preserves_delivered_media():
    """Verify fmt: morphs text format pickers in-place while preserving delivered audio/video."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 222
    mock_context = MagicMock()

    # Case 1: Clicked from a text format picker -> edits picker in-place (zero reply/delete flash)
    q_picker = MagicMock()
    q_picker.data = "fmt:mp3_320:vid_1"
    q_picker.answer = AsyncMock()
    q_picker.message.chat_id = 222
    q_picker.message.audio = None
    q_picker.message.video = None
    q_picker.message.edit_text = AsyncMock()
    q_picker.message.reply_text = AsyncMock()
    q_picker.message.delete = AsyncMock()
    mock_update.callback_query = q_picker

    with patch("bot.handle_single_track", new_callable=AsyncMock) as mock_single:
        await handle_callback_query(mock_update, mock_context)
    q_picker.message.edit_text.assert_called_once()
    q_picker.message.reply_text.assert_not_called()
    q_picker.message.delete.assert_not_called()
    assert mock_single.call_args[0][3] is q_picker.message

    # Case 2: Clicked from 1-tap switch button on delivered MP3 -> MP3 stays intact, new status posted
    q_media = MagicMock()
    q_media.data = "fmt:mp4_720:vid_1"
    q_media.answer = AsyncMock()
    q_media.message.audio = MagicMock(file_id="AUDIO_1")
    q_media.message.video = None
    q_media.message.edit_text = AsyncMock()
    q_media.message.reply_text = AsyncMock(return_value=MagicMock())
    q_media.message.delete = AsyncMock()
    mock_update.callback_query = q_media

    with patch("bot.handle_single_track", new_callable=AsyncMock):
        await handle_callback_query(mock_update, mock_context)
    q_media.message.reply_text.assert_called_once()
    q_media.message.edit_text.assert_not_called()
    q_media.message.delete.assert_not_called()


@pytest.mark.asyncio
async def test_dl_and_plfmt_morph_in_place_and_invalid_cancel_is_safe():
    """Verify dl: and plfmt: edit query.message in-place, and malformed cancel_pl: never crashes."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 333
    mock_context = MagicMock()

    # dl: morphs search list in-place
    q_dl = MagicMock()
    q_dl.data = "dl:vid_abc"
    q_dl.answer = AsyncMock()
    q_dl.message.chat_id = 333
    q_dl.message.edit_text = AsyncMock()
    q_dl.message.reply_text = AsyncMock()
    q_dl.message.delete = AsyncMock()
    mock_update.callback_query = q_dl

    with patch("bot.handle_single_track", new_callable=AsyncMock) as mock_single:
        await handle_callback_query(mock_update, mock_context)
    q_dl.message.edit_text.assert_called_once()
    q_dl.message.reply_text.assert_not_called()
    q_dl.message.delete.assert_not_called()
    assert mock_single.call_args[0][3] is q_dl.message

    # plfmt: morphs playlist format picker in-place
    q_pl = MagicMock()
    q_pl.data = "plfmt:mp3_320:pl_hash"
    q_pl.answer = AsyncMock()
    q_pl.message.chat_id = 333
    q_pl.message.edit_text = AsyncMock()
    q_pl.message.reply_text = AsyncMock()
    q_pl.message.delete = AsyncMock()
    mock_update.callback_query = q_pl

    with patch("bot.handle_playlist", new_callable=AsyncMock) as mock_pl:
        await handle_callback_query(mock_update, mock_context)
    q_pl.message.edit_text.assert_called_once()
    q_pl.message.reply_text.assert_not_called()
    q_pl.message.delete.assert_not_called()
    assert mock_pl.call_args[0][3] is q_pl.message

    # Malformed cancel_pl: should handle ValueError gracefully
    q_bad = MagicMock()
    q_bad.data = "cancel_pl:not_an_int"
    q_bad.answer = AsyncMock()
    mock_update.callback_query = q_bad
    await handle_callback_query(mock_update, mock_context)
    q_bad.answer.assert_called_once()


@pytest.mark.asyncio
async def test_settings_active_summary_updates_live():
    """Verify /settings renders active summary and updates text when preference changes."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 333444
    mock_query = MagicMock()
    mock_query.data = "set_mode:always_video"
    mock_query.answer = AsyncMock()
    mock_query.edit_message_text = AsyncMock()
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    await handle_callback_query(mock_update, mock_context)
    mock_query.edit_message_text.assert_called_once()
    kwargs = mock_query.edit_message_text.call_args.kwargs
    assert "Active:" in kwargs["text"]
    assert "Always Video" in kwargs["text"]


@pytest.mark.asyncio
async def test_panel_builders_and_in_place_menu_navigation():
    """Verify Home, Settings, Help, and Status panels navigate in-place without sending new messages."""
    from bot import _build_help_panel, _build_start_panel, _build_status_panel

    # Verify panel keyboards include Home / Close / Refresh buttons
    start_text, start_kb = _build_start_panel()
    assert "Welcome" in start_text
    assert start_kb.inline_keyboard[0][1].callback_data == "cmd_status"
    assert start_kb.inline_keyboard[1][1].callback_data == "cb:dismiss"

    help_text, help_kb = _build_help_panel()
    assert "How to Use" in help_text
    assert help_kb.inline_keyboard[0][0].callback_data == "cmd_start"
    assert help_kb.inline_keyboard[1][0].callback_data == "cb:dismiss"

    status_text, status_kb = _build_status_panel(user_id=99999)
    assert "Online" in status_text
    assert status_kb.inline_keyboard[0][0].callback_data == "cmd_status"
    assert status_kb.inline_keyboard[0][1].callback_data == "cmd_start"
    assert status_kb.inline_keyboard[1][0].callback_data == "cb:dismiss"

    settings_kb = build_settings_keyboard("auto", "mp3_320", "mp4_720")
    assert len(settings_kb.inline_keyboard) == 5
    assert settings_kb.inline_keyboard[4][0].callback_data == "cmd_start"
    assert settings_kb.inline_keyboard[4][1].callback_data == "cb:dismiss"

    # Navigate Start -> Settings -> Help -> Status -> Home via in-place edit_text (never reply_text)
    mock_msg = MagicMock()
    mock_msg.chat_id = 12345
    mock_msg.edit_text = AsyncMock()
    mock_msg.reply_text = AsyncMock()

    mock_query = MagicMock()
    mock_query.message = mock_msg
    mock_query.answer = AsyncMock()

    mock_update = MagicMock()
    mock_update.effective_user.id = 12345
    mock_update.callback_query = mock_query
    mock_context = MagicMock()

    for cb in ("cmd_settings", "cmd_help", "cmd_status", "cmd_start"):
        mock_query.data = cb
        await handle_callback_query(mock_update, mock_context)

    assert mock_msg.edit_text.call_count == 4
    mock_msg.reply_text.assert_not_called()
