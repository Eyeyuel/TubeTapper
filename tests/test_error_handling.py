"""Tests for user-friendly error formatting and download resilience in downloader.py."""

import pytest
from config import AppConfig
from downloader import AudioDownloader, format_download_error, get_short_error_reason


def test_format_download_error_http_500():
    """Test HTTP Error 500 maps to friendly server issue message without raw logs."""
    raw_error = "ERROR: [download] Got error: HTTP Error 500: Internal Server Error"
    msg = format_download_error(raw_error)

    assert "YouTube Server Issue" in msg
    assert "ERROR: [download]" not in msg
    assert "500" in msg
    assert "💡 *Tip:*" in msg


def test_format_download_error_network_unreachable():
    """Test network unreachable / socket drop maps to connection timeout without raw errno."""
    raw_error = "ERROR: [download] Got error: [Errno 101] Network is unreachable"
    msg = format_download_error(raw_error)

    assert "Connection Timeout" in msg
    assert "Errno 101" not in msg
    assert "ERROR: [download]" not in msg


def test_format_download_error_bot_verification():
    """Test YouTube bot verification notice is user-friendly."""
    raw_error = "Sign in to confirm you’re not a bot. This helps protect our community."
    msg = format_download_error(raw_error)

    assert "Download Blocked by YouTube" in msg
    assert "protect our community" not in msg


def test_format_download_error_age_restricted():
    """Test age restricted notice."""
    raw_error = "Sign in to confirm your age. This video may be inappropriate for some users."
    msg = format_download_error(raw_error)

    assert "Age-Restricted Track" in msg
    assert "account authentication" in msg


def test_format_download_error_private_video():
    """Test private or removed video notice."""
    raw_error = "ERROR: [youtube] Private video. Sign in if you've been granted access."
    msg = format_download_error(raw_error)

    assert "Video Unavailable" in msg
    assert "ERROR: [youtube]" not in msg


def test_format_download_error_members_only():
    """Test members-only content notice."""
    raw_error = "Join this channel to get access to members-only content like this video."
    msg = format_download_error(raw_error)

    assert "Members-Only Content" in msg


def test_format_download_error_region_blocked():
    """Test region and copyright restriction notice."""
    raw_error = "The uploader has not made this video available in your country on copyright grounds."
    msg = format_download_error(raw_error)

    assert "Region Restricted" in msg


def test_format_download_error_format_unavailable():
    """Test format unavailable notice suggests alternative qualities."""
    raw_error = "ERROR: [youtube] Requested format is not available. Use --list-formats for a list."
    msg = format_download_error(raw_error)

    assert "Format Unavailable" in msg
    assert "--list-formats" not in msg
    assert "💡 *Tip:*" in msg


def test_format_download_error_unexpected_fallback():
    """Test completely unknown/internal exception produces a polite message without exposing code traces."""
    raw_error = "RuntimeError: Internal core dump at memory address 0x7ffd98b0 inside libavcodec.so"
    msg = format_download_error(raw_error)

    assert "Download Failed" in msg
    assert "0x7ffd98b0" not in msg
    assert "libavcodec.so" not in msg
    assert "💡 *Tip:*" in msg


def test_get_short_error_reason():
    """Test get_short_error_reason returns concise descriptions for playlist status updates."""
    assert get_short_error_reason("HTTP Error 500: Internal Server Error") == "YouTube server error"
    assert get_short_error_reason("[Errno 101] Network is unreachable") == "Connection timeout"
    assert get_short_error_reason("Sign in to confirm your age") == "Age-restricted"
    assert get_short_error_reason("Private video") == "Video unavailable"
    assert get_short_error_reason("Join this channel") == "Members-only"
    assert get_short_error_reason("Not available in your country") == "Region-blocked"
    assert get_short_error_reason("Requested format is not available") == "Format unavailable"
    assert get_short_error_reason("Unknown crash") == "Download error"


def test_network_options_registers_node_runtime(tmp_path):
    """Test _apply_network_options registers node in js_runtimes."""
    cfg = AppConfig(
        bot_token="mock_token",
        allowed_users=set(),
        download_dir=tmp_path / "test_downloads",
    )
    dl = AudioDownloader(config=cfg)

    opts = dl._apply_network_options({})
    assert "js_runtimes" in opts
    assert "node" in opts["js_runtimes"]


def test_ytdlp_cookies_footer_does_not_hijack_specific_errors():
    """yt-dlp's default --cookies hint must not mask deleted 404, 429, members-only, or geo-blocked errors."""
    cookies_footer = (
        " Use --cookies-from-browser or --cookies for the authentication. "
        "See  https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp  for how to manually pass cookies."
    )

    deleted_x = format_download_error("ERROR: [twitter] No status found with that ID." + cookies_footer, platform="twitter")
    assert "Post or Video Unavailable" in deleted_x
    assert "Login Required" not in deleted_x
    assert "cookies" not in deleted_x.lower()

    rate_limited = format_download_error("ERROR: HTTP Error 429: Too Many Requests." + cookies_footer, platform="instagram")
    assert "Too Many Requests" in rate_limited
    assert "Login Required" not in rate_limited

    members = format_download_error("Join this channel to get access to members-only content." + cookies_footer, platform="youtube")
    assert "Members-Only Content" in members
    assert "Login Required" not in members

    geo = format_download_error("Video is not available in your country." + cookies_footer, platform="youtube")
    assert "Region Restricted" in geo
    assert "Login Required" not in geo


def test_non_technical_guidance_for_no_media_security_blocks_and_unsupported_links():
    """Regular users receive polite, security-clean guidance asking for valid public media links."""
    no_video = format_download_error("There is no video in this post", platform="tiktok")
    assert "No Downloadable Media Found" in no_video
    assert "public tiktok video" in no_video.lower()
    assert "Download Failed" not in no_video

    empty_ig = format_download_error("Instagram sent an empty media response", platform="instagram")
    assert "No Downloadable Media Found" in empty_ig

    sec_block = format_download_error("Blocked by network security. Please try again later.", platform="reddit")
    assert "Download Blocked by Reddit" in sec_block

    for err_sample, plat in (
        ("No status found with that ID", "twitter"),
        ("There is no video in this post", "tiktok"),
        ("Unsupported URL: https://reddit.com/r/python/wiki", "reddit"),
        ("Blocked by network security", "reddit"),
        ("HTTP Error 429: Too Many Requests", "instagram"),
        ("RuntimeError: /home/user/.venv/lib/python3.12/boom.py", "youtube"),
    ):
        rendered = format_download_error(err_sample, platform=plat)
        assert "💡 *Tip:*" in rendered
        for leaked in ("cookies", "traceback", "/home/", ".venv", "https://", "http://", "--list-formats"):
            assert leaked not in rendered.lower()


@pytest.mark.asyncio
async def test_gallery_fallback_propagates_secondary_error_through_probe_meta(tmp_path):
    """When gallery fallback fails after generic yt-dlp failure, real secondary reason surfaces."""
    from unittest.mock import AsyncMock, MagicMock, patch
    from bot import _try_gallery_fallback_and_deliver
    from downloader import select_most_informative_error

    probe_meta = {}
    fake_bot = MagicMock()
    fake_status = MagicMock()

    with patch("bot.extract_gallery_or_carousel", new_callable=AsyncMock, side_effect=RuntimeError("HTTP Error 404: Not Found")), \
         patch("bot.update_status_message", new_callable=AsyncMock):
        ok = await _try_gallery_fallback_and_deliver(
            url="https://www.instagram.com/p/deleted123/",
            platform="instagram",
            chat_id=123,
            bot=fake_bot,
            status_msg=fake_status,
            reply_to=None,
            video_id="m_test",
            probe_meta=probe_meta,
        )

    assert ok is False
    assert isinstance(probe_meta.get("last_error"), RuntimeError)

    chosen = select_most_informative_error(
        RuntimeError("There is no video in this post"),
        probe_meta["last_error"],
        platform="instagram",
    )
    assert "Post or Video Unavailable" in format_download_error(chosen, platform="instagram")

    # Conversely, do not overwrite a specific primary 429 error with a generic secondary error
    kept_primary = select_most_informative_error(
        RuntimeError("HTTP Error 429: Too Many Requests"),
        RuntimeError("Unsupported URL"),
        platform="instagram",
    )
    assert "Too Many Requests" in format_download_error(kept_primary, platform="instagram")


def test_platform_tailored_error_wording_and_search_upload_sanitization():
    """Platform-specific guidance avoids mismatched media nouns and search/upload errors never leak internals."""
    from downloader import format_search_error, format_upload_error

    yt_blocked = format_download_error("Sign in to confirm you're not a bot", platform="youtube")
    assert "public Reel" not in yt_blocked
    assert "YouTube" in yt_blocked

    rd_unsupported = format_download_error("Unsupported URL", platform="reddit")
    assert "public Reel" not in rd_unsupported
    assert "Reddit" in rd_unsupported

    sc_unavail = format_download_error("HTTP Error 404: Not Found", platform="soundcloud")
    assert "SoundCloud" in sc_unavail
    assert "public Reel" not in sc_unavail

    ig_private_acct = format_download_error("This account is private", platform="instagram")
    assert "Login Required on Instagram" in ig_private_acct

    rd_private_sub = format_download_error("This is a private subreddit", platform="reddit")
    assert "Restricted Reddit Subreddit" in rd_private_sub

    cf_block = format_download_error("Cloudflare Just a moment verify you are human", platform="tiktok")
    assert "Download Blocked by TikTok" in cf_block

    search_err = format_search_error("Traceback: /app/.venv/yt_dlp/extractor/youtube.py SSL EOF")
    assert "Search Unavailable" in search_err
    assert "/app/" not in search_err
    assert ".venv" not in search_err

    upload_large = format_upload_error("telegram.error.BadRequest: Request Entity Too Large (413) /tmp/downloads/abc.mp4")
    assert "Too Large" in upload_large
    assert "/tmp/" not in upload_large

    upload_generic = format_upload_error("FileNotFoundError: /home/eyuel/downloads/secret_123.mp3")
    assert "Upload Failed" in upload_generic
    assert "/home/" not in upload_generic
    assert "secret_123" not in upload_generic


