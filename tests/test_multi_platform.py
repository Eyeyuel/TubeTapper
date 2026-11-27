"""Tests for multi-platform social URL parsing, anti-bot protections, and gallery fallback."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
import yt_dlp

from bot import (
    handle_callback_query,
    handle_message,
    resolve_pending_media_url,
    store_pending_media_url,
)
from config import AppConfig
from downloader import AudioDownloader, format_download_error
from helpers.antibot import (
    DomainAntiBotGuard,
    build_youtube_extractor_args,
    get_impersonate_target,
    resolve_cookies_for_platform,
)
from helpers.delivery import deliver_gallery_files
from helpers.gallery import download_gallery_media, should_try_gallery_fallback
from helpers.platforms import (
    compute_media_key,
    detect_platform,
    extract_supported_url,
    is_audio_first_url,
    normalize_media_url,
)


def test_supported_url_detection_and_ssrf_blocking():
    """Supports major social platforms while blocking SSRF/private URLs and non-URLs."""
    social_urls = [
        ("https://www.tiktok.com/@user/video/7123456789012345678?is_from_webapp=1", "tiktok"),
        ("https://vm.tiktok.com/ZM123456/", "tiktok"),
        ("https://www.instagram.com/reel/Cx12345678/?igsh=abc123", "instagram"),
        ("https://www.facebook.com/reel/1234567890?fbclid=xyz", "facebook"),
        ("https://fb.watch/abcd1234/", "facebook"),
        ("https://x.com/user/status/1234567890?s=20&t=abc", "twitter"),
        ("https://www.reddit.com/r/videos/comments/abc123/cool/", "reddit"),
        ("https://soundcloud.com/artist/song-name", "soundcloud"),
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
    ]
    for url, expected_platform in social_urls:
        extracted = extract_supported_url(f"Check this: {url}!")
        assert extracted == url
        assert detect_platform(extracted) == expected_platform

    unsafe_or_unsupported = [
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data",
        "http://localhost:8000/metrics",
        "https://instagram.com.evil-internal.local/reel/123",
        "just a song title to search",
    ]
    for raw in unsafe_or_unsupported:
        assert extract_supported_url(raw) is None


def test_url_normalization_and_compact_callback_key():
    """Tracking params are stripped so multi-user shares share cache keys and fit in 64B."""
    url1 = "https://www.instagram.com/reel/Cx999/?igsh=userA&utm_source=ig_web_copy_link"
    url2 = "https://www.instagram.com/reel/Cx999/?igsh=userB"

    assert normalize_media_url(url1) == normalize_media_url(url2)
    key1 = compute_media_key(url1)
    key2 = compute_media_key(url2)
    assert key1 == key2
    assert key1.startswith("m_")
    assert len(f"fmt:mp4_1080:{key1}".encode("utf-8")) < 64

    # YouTube ID compatibility preserved
    assert compute_media_key("https://youtu.be/dQw4w9WgXcQ", youtube_video_id="dQw4w9WgXcQ") == "dQw4w9WgXcQ"


def test_smart_auto_defaults_by_platform():
    """Audio-first platforms get audio; social reels & Shorts default to video."""
    assert is_audio_first_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is True
    assert is_audio_first_url("https://soundcloud.com/artist/track") is True
    assert is_audio_first_url("https://www.youtube.com/shorts/abc12345") is False
    assert is_audio_first_url("https://www.tiktok.com/@creator/video/12345") is False
    assert is_audio_first_url("https://www.instagram.com/reel/abc123/") is False


def test_antibot_cookie_routing_client_matrix_and_impersonation(tmp_path):
    """Cookies route per platform, YouTube switches clients cleanly, and impersonation works."""
    ig_cookie = tmp_path / "ig_cookies.txt"
    ig_cookie.write_text("# Netscape HTTP Cookie File\n")
    yt_cookie = tmp_path / "yt_cookies.txt"
    yt_cookie.write_text("# Netscape HTTP Cookie File\n")

    cfg = AppConfig(
        bot_token="mock",
        download_dir=tmp_path,
        youtube_cookies_file=str(yt_cookie),
        instagram_cookies_file=str(ig_cookie),
        youtube_po_token="web.gvs+sample_pot",
    )
    assert resolve_cookies_for_platform("instagram", cfg) == str(ig_cookie)
    assert resolve_cookies_for_platform("youtube", cfg) == str(yt_cookie)

    auth_yt = build_youtube_extractor_args(has_cookies=True, is_video=True, po_token="web.gvs+abc")
    assert "web" in auth_yt["player_client"]
    assert "android" not in auth_yt["player_client"]
    assert auth_yt["po_token"] == ["web.gvs+abc"]

    target = get_impersonate_target("tiktok")
    assert target is not None
    assert target.client == "chrome"


def test_domain_antibot_guard_cooldown_and_pacing():
    """DomainAntiBotGuard records blocks with backoff and clears on success."""
    guard = DomainAntiBotGuard(default_min_interval=0.0)
    assert guard.cooldown_remaining("instagram") == 0.0

    backoff = guard.record_block("instagram")
    assert backoff >= 8.0
    assert guard.cooldown_remaining("instagram") > 0.0

    guard.record_success("instagram")
    assert guard.cooldown_remaining("instagram") == 0.0


def test_downloader_rotates_failed_proxy_and_reports_success(tmp_path):
    """On transient proxy 429/bot block, downloader cools failed proxy down and retries healthy one."""
    cfg = AppConfig(
        bot_token="mock",
        download_dir=tmp_path,
        domain_min_interval_sec=0.0,
    )
    dl = AudioDownloader(config=cfg)

    fake_pm = MagicMock()
    fake_pm.total_proxies = 2
    fake_pm.is_active = True
    fake_pm.get_proxy.side_effect = ["http://bad-proxy:8080", "http://good-proxy:8080"]

    attempts = {"count": 0}

    def fake_extract(url, download=False):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        return {"id": "tt_123", "title": "TikTok Clip", "duration": 15}

    with patch("downloader.proxy_manager", fake_pm), \
         patch.object(yt_dlp.YoutubeDL, "extract_info", side_effect=fake_extract):
        info = dl.get_video_info("https://www.tiktok.com/@u/video/123")

    assert info["title"] == "TikTok Clip"
    fake_pm.report_failure.assert_called_once_with("http://bad-proxy:8080")
    fake_pm.report_success.assert_called_once_with("http://good-proxy:8080")


def test_format_download_error_multi_platform():
    """Platform parameter tailors user-facing error cards cleanly."""
    msg = format_download_error("HTTP Error 429: Too Many Requests", platform="instagram")
    assert "Download Blocked by Instagram" in msg

    tt_err = format_download_error("Private video", platform="tiktok")
    assert "TikTok" in tt_err


@pytest.mark.asyncio
async def test_gallery_fallback_and_telegram_album_delivery(tmp_path):
    """Gallery fallback triggers for IG image posts and sends media group cleanly."""
    assert should_try_gallery_fallback("instagram", RuntimeError("There is no video in this post")) is True
    assert should_try_gallery_fallback("youtube", RuntimeError("There is no video in this post")) is False

    out_dir = tmp_path / "gal"
    out_dir.mkdir(parents=True)
    img1 = out_dir / "slide_1.jpg"
    img2 = out_dir / "slide_2.jpg"
    img1.write_bytes(b"JPG1")
    img2.write_bytes(b"JPG2")

    fake_proc = MagicMock()
    fake_proc.returncode = 0
    fake_proc.communicate = AsyncMock(return_value=(b"", b""))

    with patch("helpers.gallery._find_gallery_dl_bin", return_value="/usr/bin/gallery-dl"), \
         patch("asyncio.create_subprocess_exec", new_callable=AsyncMock, return_value=fake_proc):
        res = await download_gallery_media("https://www.instagram.com/p/ABC123/", out_dir)

    assert len(res["images"]) == 2

    mock_bot = MagicMock()
    mock_bot.send_media_group = AsyncMock()
    await deliver_gallery_files(mock_bot, chat_id=42, media_paths=res["media_paths"], reply_to_message_id=7)
    mock_bot.send_media_group.assert_called_once()
    kwargs = mock_bot.send_media_group.call_args.kwargs
    assert kwargs["chat_id"] == 42
    assert kwargs["reply_to_message_id"] == 7
    assert len(kwargs["media"]) == 2


@pytest.mark.asyncio
async def test_bot_handles_social_media_url_and_hash_callback():
    """handle_message intercepts TikTok URLs and fmt: resolves stored compact media keys."""
    mock_update = MagicMock()
    mock_update.effective_user.id = 999
    mock_update.effective_chat.id = 555
    mock_update.effective_message.text = "Look at https://www.tiktok.com/@creator/video/777"
    mock_status = MagicMock()
    mock_update.effective_message.reply_text = AsyncMock(return_value=mock_status)
    mock_context = MagicMock()

    with patch("bot.rate_limiter.is_allowed", return_value=True), \
         patch("bot.handle_single_track", new_callable=AsyncMock) as mock_single:
        await handle_message(mock_update, mock_context)
        mock_update.effective_message.reply_text.assert_called_once()
        assert "TikTok" in mock_update.effective_message.reply_text.call_args.args[0]
        mock_single.assert_called_once()
        assert mock_single.call_args.args[0] == "https://www.tiktok.com/@creator/video/777"

    # Verify compact key resolution for fmt: callback
    await store_pending_media_url("m_deadbeef12345678", "https://www.instagram.com/reel/XYZ/")
    assert await resolve_pending_media_url("m_deadbeef12345678") == "https://www.instagram.com/reel/XYZ/"

    cb_update = MagicMock()
    cb_update.effective_user.id = 999
    cb_update.effective_chat.id = 555
    cb_update.callback_query.data = "fmt:mp4_720:m_deadbeef12345678"
    cb_update.callback_query.answer = AsyncMock()
    cb_update.callback_query.message.audio = None
    cb_update.callback_query.message.video = None
    cb_update.callback_query.message.chat_id = 555
    cb_update.callback_query.message.edit_text = AsyncMock(return_value=MagicMock())

    with patch("bot.handle_single_track", new_callable=AsyncMock) as mock_cb_single:
        await handle_callback_query(cb_update, mock_context)
        mock_cb_single.assert_called_once()
        assert mock_cb_single.call_args.args[0] == "https://www.instagram.com/reel/XYZ/"
        assert mock_cb_single.call_args.kwargs["requested_format"] == "mp4_720"


def test_isolated_job_dir_remuxer_live_guard_and_multi_item_carousel(tmp_path):
    """Per-job isolated folders, MP4 remuxing, live rejection, and carousel signal all work."""
    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)

    # 1. Isolated job dir + FFmpegVideoRemuxer configured for MP4
    captured_opts = {}

    class FakeYDL:
        def __init__(self, opts):
            captured_opts.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            out_dir = Path(captured_opts["outtmpl"]).parent
            (out_dir / "tt_vid.mp4").write_bytes(b"MP4BYTES")
            return {"id": "tt_vid", "title": "Social Clip", "duration": 12}

    with patch("yt_dlp.YoutubeDL", FakeYDL):
        res = dl.download_audio("https://www.tiktok.com/@u/video/123", audio_format="mp4_720")

    assert res["job_dir"] is not None
    assert "job_" in Path(res["job_dir"]).name
    assert any(pp.get("key") == "FFmpegVideoRemuxer" and pp.get("preferedformat") == "mp4" for pp in captured_opts["postprocessors"])

    # 2. Live stream rejection
    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value={"id": "live1", "is_live": True}):
        with pytest.raises(ValueError, match="LIVE_STREAM_UNSUPPORTED"):
            dl.download_audio("https://www.twitch.tv/streamer", audio_format="mp4_720")
    assert "Live Streams Not Supported" in format_download_error("LIVE_STREAM_UNSUPPORTED", platform="twitch")

    # 3. Multi-item carousel triggers gallery-dl fallback cleanly
    multi_info = {"_type": "playlist", "entries": [{"id": "s1"}, {"id": "s2"}]}
    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=multi_info):
        with pytest.raises(ValueError, match="MULTI_ITEM_CAROUSEL"):
            dl.download_audio("https://www.instagram.com/p/Carousel123/", audio_format="mp4_720")
    assert should_try_gallery_fallback("instagram", ValueError("MULTI_ITEM_CAROUSEL")) is True


@pytest.mark.asyncio
async def test_ask_mode_photo_post_delivers_directly_and_mixed_carousel(tmp_path):
    """Ask mode auto-delivers IG photo posts directly and send_media_group supports mixed photo+video."""
    from bot import handle_single_track
    from telegram import InputMediaPhoto, InputMediaVideo

    photo = tmp_path / "slide1.jpg"
    video = tmp_path / "slide2.mp4"
    photo.write_bytes(b"IMG")
    video.write_bytes(b"VID")

    mock_bot = MagicMock()
    mock_bot.send_media_group = AsyncMock()
    await deliver_gallery_files(mock_bot, chat_id=88, media_paths=[str(photo), str(video)])
    media_arg = mock_bot.send_media_group.call_args.kwargs["media"]
    assert isinstance(media_arg[0], InputMediaPhoto)
    assert isinstance(media_arg[1], InputMediaVideo)

    # Ask mode receiving an IG photo-only post bypasses audio/video picker and sends photos directly
    mock_update = MagicMock()
    mock_update.effective_chat.id = 88
    mock_update.effective_user.id = 88
    mock_update.effective_message.message_id = 12
    mock_update.callback_query = None
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()
    mock_context = MagicMock()

    mock_dl = MagicMock()
    mock_dl.extract_video_id.return_value = None
    mock_dl.get_media_cache_key.return_value = "m_igphotopost000001"
    mock_dl.get_video_info.side_effect = RuntimeError("There is no video in this post")

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("ask", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager.get_metadata_cache", new_callable=AsyncMock, return_value=None), \
         patch("bot._try_gallery_fallback_and_deliver", new_callable=AsyncMock, return_value=True) as mock_gallery:
        await handle_single_track(
            "https://www.instagram.com/p/PhotoOnly123/",
            mock_update,
            mock_context,
            mock_status,
            mock_dl,
        )
    mock_gallery.assert_called_once()


def test_platform_quality_options_captions_and_artwork_routing(tmp_path):
    """Fixed-res platforms get Original HD buttons; MP3/M4A artwork & caption truncation behave properly."""
    from bot import build_format_picker_keyboard
    from helpers.delivery import _build_media_payload, build_delivery_switch_keyboard
    from helpers.platforms import supports_resolution_selection

    assert supports_resolution_selection("youtube") is True
    assert supports_resolution_selection("facebook") is True
    assert supports_resolution_selection("twitter") is True
    assert supports_resolution_selection("tiktok") is False
    assert supports_resolution_selection("instagram") is False

    # Fixed-resolution platforms (TikTok/IG) render single Original HD video button instead of fake 480/720/1080
    fixed_kb = build_format_picker_keyboard("m_1234567890abcdef", is_playlist=False, single_video_quality=True)
    assert len(fixed_kb.inline_keyboard[1]) == 1
    assert fixed_kb.inline_keyboard[1][0].callback_data == "fmt:mp4_hd:m_1234567890abcdef"
    assert "Original HD" in fixed_kb.inline_keyboard[1][0].text

    switch_fixed = build_delivery_switch_keyboard(
        "m_1234567890abcdef", current_format="mp3_320", single_video_quality=True
    )
    assert switch_fixed.inline_keyboard[0][0].callback_data == "fmt:mp4_hd:m_1234567890abcdef"
    assert "Original HD" in switch_fixed.inline_keyboard[0][0].text

    # Long social caption is safely truncated <= 1000 chars for Telegram send_video
    payload = _build_media_payload(
        chat_id=1,
        media="VID",
        title="A" * 1200,
        artist="Creator",
        duration=15,
        is_video=True,
    )
    assert len(payload["caption"]) <= 1000
    assert payload["caption"].endswith("...")
    assert payload["supports_streaming"] is True

    # Social MP3 without official `track` disables iTunes/Deezer DB search; with `track`, enables it
    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)
    (tmp_path / "tt_1.mp3").write_bytes(b"MP3")
    (tmp_path / "tt_2.m4a").write_bytes(b"M4A")
    (tmp_path / "tt_2.jpg").write_bytes(b"JPG")

    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value={"id": "tt_1", "title": "Meme #fyp", "uploader": "@u"}), \
         patch("downloader.resolve_album_art", return_value=None) as mock_art, \
         patch("downloader.embed_metadata_and_artwork_to_mp3"):
        dl.download_audio("https://www.tiktok.com/@u/video/1", output_dir=tmp_path, audio_format="mp3_320")
        assert mock_art.call_args.kwargs["allow_music_db"] is False

    with patch.object(
        yt_dlp.YoutubeDL,
        "extract_info",
        return_value={"id": "tt_2", "title": "Dancing #fyp", "track": "Blinding Lights", "artist": "The Weeknd"},
    ), \
         patch("downloader.resolve_album_art", return_value=str(tmp_path / "tt_2.jpg")) as mock_art2, \
         patch("downloader.embed_metadata_and_artwork_to_m4a") as mock_m4a_tag:
        dl.download_audio("https://www.tiktok.com/@u/video/2", output_dir=tmp_path, audio_format="m4a")
        assert mock_art2.call_args.kwargs["allow_music_db"] is True
        mock_m4a_tag.assert_called_once()


@pytest.mark.asyncio
async def test_instagram_and_social_share_link_redirect_resolution():
    """Share URLs (IG /share/, TikTok /t/, FB /share/) resolve via HEAD or GET fallback without landing on login pages."""
    from helpers.platforms import is_shortlink_url, resolve_and_validate_redirect

    assert is_shortlink_url("https://www.instagram.com/share/reel/BAxyz123/") is True
    assert is_shortlink_url("https://www.tiktok.com/t/ZT8abc/") is True
    assert is_shortlink_url("https://www.facebook.com/share/r/12345/") is True
    assert is_shortlink_url("https://www.instagram.com/reel/Cxyz123/") is False

    # HEAD returns 405 -> GET returns 302 to canonical /reel/...
    head_405 = MagicMock(status_code=405, headers={})
    get_302 = MagicMock(status_code=302, headers={"location": "https://www.instagram.com/reel/CANONICAL1/"})
    done_200 = MagicMock(status_code=200, headers={})

    mock_client = MagicMock()
    mock_client.head = AsyncMock(side_effect=[head_405, done_200])
    mock_client.get = AsyncMock(side_effect=[get_302, done_200])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client):
        resolved = await resolve_and_validate_redirect("https://www.instagram.com/share/reel/BAxyz123/")
    assert resolved == "https://www.instagram.com/reel/CANONICAL1/"

    # Login wall redirect stops safely instead of replacing URL with /accounts/login/
    login_302 = MagicMock(status_code=302, headers={"location": "https://www.instagram.com/accounts/login/?next=/reel/X/"})
    mock_client_login = MagicMock()
    mock_client_login.head = AsyncMock(return_value=login_302)
    mock_client_login.get = AsyncMock()
    mock_client_login.__aenter__ = AsyncMock(return_value=mock_client_login)
    mock_client_login.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client_login):
        kept = await resolve_and_validate_redirect("https://www.instagram.com/share/reel/BAxyz123/")
    assert kept == "https://www.instagram.com/share/reel/BAxyz123/"


def test_instagram_duration_carousel_unwrap_and_ffprobe_fallback(tmp_path):
    """get_video_info unwraps carousel entries and probes stream duration when IG omits video_duration."""
    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)

    # 1. Single-entry carousel wrapper gives real duration from entries[0]
    carousel_info = {
        "_type": "playlist",
        "title": "Post by creator",
        "entries": [
            {
                "id": "ig_1",
                "duration": 22.4,
                "thumbnails": [{"url": "https://cdn.example.com/thumb.jpg"}],
                "formats": [{"url": "https://cdn.example.com/reel.mp4", "ext": "mp4"}],
            }
        ],
    }
    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=carousel_info):
        meta = dl.get_video_info("https://www.instagram.com/reel/ABC123/")
    assert meta["duration"] == 22
    assert meta["thumbnail_url"] == "https://cdn.example.com/thumb.jpg"

    # 2. Omitted video_duration on Instagram falls back to ffprobe stream probe; YouTube never triggers it
    no_dur_ig = {
        "id": "ig_2",
        "title": "Video by user",
        "duration": None,
        "formats": [{"url": "https://cdn.example.com/video.mp4", "ext": "mp4"}],
    }
    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=no_dur_ig), \
         patch("downloader.probe_media_duration", return_value=18) as mock_probe:
        meta2 = dl.get_video_info("https://www.instagram.com/reel/XYZ999/")
    assert meta2["duration"] == 18
    mock_probe.assert_called_once()

    no_dur_yt = {"id": "dQw4w9WgXcQ", "title": "YT", "duration": 0, "formats": [{"url": "https://cdn.example.com/v.mp4", "ext": "mp4"}]}
    with patch.object(dl, "fetch_youtube_oembed", return_value=None), \
         patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=no_dur_yt), \
         patch("downloader.probe_media_duration", return_value=99) as mock_probe_yt:
        meta_yt = dl.get_video_info("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    assert meta_yt["duration"] == 0
    mock_probe_yt.assert_not_called()

    # 3. download_audio probes local file duration when yt-dlp omitted duration
    (tmp_path / "ig_3.mp4").write_bytes(b"MP4")
    with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value={"id": "ig_3", "title": "Reel", "duration": None}), \
         patch("downloader.probe_media_duration", return_value=14) as mock_local_probe:
        res = dl.download_audio("https://www.instagram.com/reel/LOC123/", output_dir=tmp_path, audio_format="mp4_hd")
    assert res["duration"] == 14
    mock_local_probe.assert_called_once()


@pytest.mark.asyncio
async def test_ask_mode_preserves_picker_for_single_video_gallery_fallback(tmp_path):
    """Ask mode shows format picker (and hides Unknown duration) when gallery-dl finds a single video."""
    from bot import _try_gallery_fallback_and_deliver, handle_single_track

    single_vid = tmp_path / "reel.mp4"
    single_vid.write_bytes(b"MP4DATA")

    # _try_gallery_fallback_and_deliver with allow_single_video=False probes duration and does NOT upload
    mock_bot = MagicMock()
    mock_bot.send_video = AsyncMock()
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()
    probe_meta = {}

    with patch(
        "bot.download_gallery_media",
        new_callable=AsyncMock,
        return_value={"media_paths": [str(single_vid)], "images": [], "videos": [str(single_vid)]},
    ), patch("bot.probe_media_duration", return_value=17):
        delivered = await _try_gallery_fallback_and_deliver(
            url="https://www.instagram.com/reel/VID123/",
            platform="instagram",
            chat_id=99,
            bot=mock_bot,
            status_msg=mock_status,
            reply_to=5,
            video_id="m_igvid000001",
            allow_single_video=False,
            probe_meta=probe_meta,
        )
    assert delivered is False
    assert probe_meta["duration"] == 17
    mock_bot.send_video.assert_not_called()

    # Full Ask mode flow falls through to picker cleanly without "Duration: Unknown" when duration == 0
    mock_update = MagicMock()
    mock_update.effective_chat.id = 99
    mock_update.effective_user.id = 99
    mock_update.effective_message.message_id = 5
    mock_update.callback_query = None
    mock_context = MagicMock()
    mock_dl = MagicMock()
    mock_dl.extract_video_id.return_value = None
    mock_dl.get_media_cache_key.return_value = "m_igvid000002"
    mock_dl.get_video_info.side_effect = TimeoutError("slow")

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("ask", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager.get_metadata_cache", new_callable=AsyncMock, return_value=None):
        await handle_single_track(
            "https://www.instagram.com/reel/VID456/",
            mock_update,
            mock_context,
            mock_status,
            mock_dl,
        )

    picker_text = mock_status.edit_text.call_args.args[0]
    assert "Instagram Reel" in picker_text
    assert "Unknown" not in picker_text
    assert "Choose your download format" in picker_text


def test_download_audio_gallery_single_video_mp3_fallback(tmp_path):
    """When yt-dlp rejects an IG share/reel URL, download_audio converts gallery-dl video to MP3 cleanly."""
    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)

    def fake_gallery_sync(**kwargs):
        out_dir = Path(kwargs["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        vid = out_dir / "reel_src.mp4"
        vid.write_bytes(b"VIDEOSOURCE")
        return {"platform": "instagram", "media_paths": [str(vid)], "images": [], "videos": [str(vid)]}

    def fake_ffmpeg_run(cmd, **kwargs):
        # Create expected target file when ffmpeg runs
        out_file = Path(cmd[-1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"DATA")
        return MagicMock(returncode=0)

    with patch.object(yt_dlp.YoutubeDL, "extract_info", side_effect=RuntimeError("Unsupported URL")), \
         patch("downloader.download_gallery_media_sync", side_effect=fake_gallery_sync), \
         patch("downloader.shutil.which", return_value="/usr/bin/ffmpeg"), \
         patch("downloader.subprocess.run", side_effect=fake_ffmpeg_run), \
         patch("downloader.probe_media_duration", return_value=21), \
         patch("downloader.resolve_album_art", return_value=None), \
         patch("downloader.embed_metadata_and_artwork_to_mp3"):
        res = dl.download_audio(
            "https://www.instagram.com/reel/SHARE123/",
            output_dir=tmp_path,
            audio_format="mp3_320",
            bitrate=320,
        )

    assert res["format"] == "mp3"
    assert res["duration"] == 21
    assert Path(res["file_path"]).exists()


@pytest.mark.asyncio
async def test_ytdlp_mixed_carousel_fallback_on_401_and_chunked_delivery(tmp_path):
    """When gallery-dl hits 401 on IG mixed carousels, yt-dlp extracts all >10 slides and delivers in batches of 10."""
    from helpers.gallery import extract_gallery_or_carousel

    entries = []
    for i in range(1, 13):
        if i % 3 == 0:
            entries.append({
                "id": f"vid_{i}",
                "formats": [{"url": f"https://scontent.cdninstagram.com/v_{i}.mp4", "ext": "mp4", "height": 1280, "width": 720, "vcodec": "h264"}],
            })
        else:
            entries.append({
                "id": f"img_{i}",
                "formats": [],
                "thumbnails": [
                    {"url": f"https://scontent.cdninstagram.com/thumb_{i}_s.jpg", "width": 320, "height": 320},
                    {"url": f"https://scontent.cdninstagram.com/thumb_{i}_hd.jpg", "width": 1080, "height": 1350},
                ],
            })

    carousel_payload = {"_type": "playlist", "entries": entries, "http_headers": {"Referer": "https://www.instagram.com/"}}

    async def failing_gallery_dl(**kwargs):
        raise RuntimeError("gallery-dl exited with code 4: 401 Unauthorized")

    def fake_download_asset(asset_url, dest_path, **kwargs):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"MEDIA")
        return dest_path

    with patch("helpers.gallery.domain_guard.wait_for_slot"), \
         patch("helpers.gallery.domain_guard.record_success"), \
         patch.object(yt_dlp.YoutubeDL, "extract_info", return_value=carousel_payload), \
         patch("helpers.gallery._download_cdn_asset_sync", side_effect=fake_download_asset):
        res = await extract_gallery_or_carousel(
            url="https://www.instagram.com/p/DgI-ommnK9j/",
            output_dir=tmp_path,
            max_items=20,
            primary_fn=failing_gallery_dl,
        )

    assert len(res["media_paths"]) == 12
    assert len(res["images"]) == 8
    assert len(res["videos"]) == 4

    # Deliver all 12 files -> chunked into 10 + 2 Telegram media_group albums
    mock_bot = MagicMock()
    mock_bot.send_chat_action = AsyncMock()
    mock_bot.send_media_group = AsyncMock()
    await deliver_gallery_files(mock_bot, chat_id=555, media_paths=res["media_paths"], reply_to_message_id=10)
    assert mock_bot.send_media_group.call_count == 2
    assert len(mock_bot.send_media_group.call_args_list[0].kwargs["media"]) == 10
    assert len(mock_bot.send_media_group.call_args_list[1].kwargs["media"]) == 2


def test_get_video_info_carousel_photo_detection_and_401_error(tmp_path):
    """get_video_info identifies multi-item carousels & photo posts cleanly, and 401 shows clear blocked message."""
    from downloader import format_download_error

    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)

    with patch.object(
        yt_dlp.YoutubeDL,
        "extract_info",
        return_value={"_type": "playlist", "entries": [{"id": "s1"}, {"id": "s2"}]},
    ):
        with pytest.raises(ValueError, match="MULTI_ITEM_CAROUSEL"):
            dl.get_video_info("https://www.instagram.com/p/Mixed12/")

    with patch.object(
        yt_dlp.YoutubeDL,
        "extract_info",
        return_value={"id": "p1", "formats": [], "thumbnails": [{"url": "https://cdn.example.com/a.jpg"}]},
    ):
        with pytest.raises(ValueError, match="This post contains only images"):
            dl.get_video_info("https://www.instagram.com/p/Photo1/")

    err_msg = format_download_error("HttpError: '401 Unauthorized'", platform="instagram")
    assert "Download Blocked by Instagram" in err_msg


@pytest.mark.asyncio
async def test_smart_auto_youtube_watch_prompt_vs_instant_shorts_and_search(tmp_path):
    """Smart Auto prompts with 2 default buttons (Audio vs Video) for regular YouTube watch links, while auto-downloading Shorts, social reels, and search picks."""
    from bot import _build_start_panel, build_smart_youtube_picker_keyboard, handle_single_track
    from helpers.platforms import is_youtube_watch_prompt_url

    assert is_youtube_watch_prompt_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is True
    assert is_youtube_watch_prompt_url("https://youtu.be/dQw4w9WgXcQ") is True
    assert is_youtube_watch_prompt_url("https://music.youtube.com/watch?v=dQw4w9WgXcQ") is False
    assert is_youtube_watch_prompt_url("https://www.youtube.com/shorts/abc123") is False
    assert is_youtube_watch_prompt_url("https://www.instagram.com/reel/abc123/") is False
    assert is_youtube_watch_prompt_url("https://soundcloud.com/artist/track") is False

    # Onboarding copy clearly explains instant downloads + Settings -> Ask Every Time
    start_text, _ = _build_start_panel()
    assert "automatically right away" in start_text
    assert "Ask Every Time" in start_text

    # 2-button Smart Auto keyboard uses user's defaults
    smart_kb = build_smart_youtube_picker_keyboard("dQw4w9WgXcQ", default_audio="m4a", default_video="mp4_1080")
    assert len(smart_kb.inline_keyboard) == 2
    assert len(smart_kb.inline_keyboard[0]) == 2
    assert smart_kb.inline_keyboard[0][0].callback_data == "fmt:m4a:dQw4w9WgXcQ"
    assert smart_kb.inline_keyboard[0][1].callback_data == "fmt:mp4_1080:dQw4w9WgXcQ"
    assert smart_kb.inline_keyboard[1][0].callback_data == "cb:dismiss"

    # Regular YouTube watch link in Smart Auto -> prompts with 2 buttons
    mock_update = MagicMock()
    mock_update.effective_chat.id = 77
    mock_update.effective_user.id = 77
    mock_update.effective_message.message_id = 10
    mock_update.callback_query = None
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()
    mock_context = MagicMock()

    mock_dl = MagicMock()
    mock_dl.extract_video_id.return_value = "dQw4w9WgXcQ"
    mock_dl.get_video_info.return_value = {"id": "dQw4w9WgXcQ", "title": "Podcast Episode", "duration": 600}

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("auto", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager.get_metadata_cache", new_callable=AsyncMock, return_value=None):
        await handle_single_track(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            mock_update,
            mock_context,
            mock_status,
            mock_dl,
        )

    mock_dl.download_audio.assert_not_called()
    prompt_call = mock_status.edit_text.call_args
    assert "Download as Audio or Video?" in prompt_call.args[0]
    markup = prompt_call.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].callback_data == "fmt:mp3_320:dQw4w9WgXcQ"
    assert markup.inline_keyboard[0][1].callback_data == "fmt:mp4_720:dQw4w9WgXcQ"

    # YouTube Short in Smart Auto -> downloads HD video directly without prompting
    short_mp4 = tmp_path / "short.mp4"
    short_mp4.write_bytes(b"SHORTMP4")
    mock_dl_short = MagicMock()
    mock_dl_short.extract_video_id.return_value = "short123"
    mock_dl_short.download_audio.return_value = {
        "file_path": str(short_mp4),
        "title": "Short Clip",
        "artist": "Creator",
        "duration": 25,
        "thumbnail_path": None,
        "filesize": 100,
        "exceeds_limit": False,
    }
    mock_context.bot.send_video = AsyncMock(return_value=MagicMock(video=MagicMock(file_id="VID_SHORT_1")))
    mock_context.bot.send_chat_action = AsyncMock()

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("auto", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager.set", new_callable=AsyncMock):
        await handle_single_track(
            "https://www.youtube.com/shorts/short123",
            mock_update,
            mock_context,
            mock_status,
            mock_dl_short,
        )

    mock_dl_short.download_audio.assert_called_once_with("https://www.youtube.com/shorts/short123", None, "mp4_720", 0)
    mock_context.bot.send_video.assert_called_once()

    # Tapping a search result (`from_search=True`) in Smart Auto -> downloads Audio directly without re-prompting
    song_mp3 = tmp_path / "search_song.mp3"
    song_mp3.write_bytes(b"MP3DATA")
    mock_dl_search = MagicMock()
    mock_dl_search.extract_video_id.return_value = "search123"
    mock_dl_search.download_audio.return_value = {
        "file_path": str(song_mp3),
        "title": "Searched Track",
        "artist": "Artist",
        "duration": 180,
        "thumbnail_path": None,
        "filesize": 200,
        "exceeds_limit": False,
    }
    mock_context.bot.send_audio = AsyncMock(return_value=MagicMock(audio=MagicMock(file_id="AUD_SEARCH_1")))

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("auto", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.cache_manager.set", new_callable=AsyncMock):
        await handle_single_track(
            "https://www.youtube.com/watch?v=search123",
            mock_update,
            mock_context,
            mock_status,
            mock_dl_search,
            from_search=True,
        )

    mock_dl_search.download_audio.assert_called_once_with("https://www.youtube.com/watch?v=search123", None, "mp3_320", 320)
    mock_context.bot.send_audio.assert_called_once()


@pytest.mark.asyncio
async def test_security_hardening_callbacks_cdn_ssrf_and_ffprobe_headers(tmp_path):
    """Tampered callbacks, CDN SSRF redirects, and CRLF header injections are safely blocked."""
    from bot import handle_callback_query
    from downloader import probe_media_duration
    from helpers.gallery import _download_cdn_asset_sync

    # 1. Forged callback fmt: / set_mode: / cross-chat cancel_pl: are rejected
    for forged in ("fmt:../etc/passwd:vid1", "plfmt:rm_rf:pl1", "set_mode:admin_root", "set_aud:wav_lossless", "set_vid:mp4_8k"):
        upd = MagicMock()
        upd.effective_user.id = 101
        upd.callback_query.data = forged
        upd.callback_query.answer = AsyncMock()
        ctx = MagicMock()
        with patch("bot.rate_limiter.is_allowed", return_value=True), \
             patch("bot.handle_single_track", new_callable=AsyncMock) as mock_st, \
             patch("bot.cache_manager.set_user_setting", new_callable=AsyncMock) as mock_set:
            await handle_callback_query(upd, ctx)
        mock_st.assert_not_called()
        mock_set.assert_not_called()

    # Cross-chat playlist cancel is denied
    upd_cancel = MagicMock()
    upd_cancel.effective_user.id = 999
    upd_cancel.callback_query.data = "cancel_pl:111"
    upd_cancel.callback_query.message.chat_id = 999
    upd_cancel.callback_query.answer = AsyncMock()
    with patch("bot.rate_limiter.is_allowed", return_value=True):
        await handle_callback_query(upd_cancel, MagicMock())
    assert "Unauthorized" in upd_cancel.callback_query.answer.call_args.kwargs["text"]

    # 2. Hop-by-hop CDN download blocks SSRF redirect to loopback/link-local IP
    mock_redirect_resp = MagicMock()
    mock_redirect_resp.status_code = 302
    mock_redirect_resp.headers = {"location": "http://169.254.169.254/latest/meta-data/"}
    mock_stream_ctx = MagicMock()
    mock_stream_ctx.__enter__ = MagicMock(return_value=mock_redirect_resp)
    mock_stream_ctx.__exit__ = MagicMock(return_value=False)
    mock_http_client = MagicMock()
    mock_http_client.stream = MagicMock(return_value=mock_stream_ctx)
    mock_http_client.__enter__ = MagicMock(return_value=mock_http_client)
    mock_http_client.__exit__ = MagicMock(return_value=False)

    with patch("helpers.gallery.httpx.Client", return_value=mock_http_client):
        with pytest.raises(ValueError, match="Unsafe redirected asset URL blocked"):
            _download_cdn_asset_sync(
                "https://scontent.cdninstagram.com/item.jpg",
                tmp_path / "item.jpg",
                headers=None,
                proxy=None,
                max_bytes=10_000_000,
            )

    # 3. probe_media_duration strips CRLF headers safely
    with patch("downloader.shutil.which", return_value="/usr/bin/ffprobe"), \
         patch("downloader.subprocess.run", return_value=MagicMock(returncode=0, stdout="15.0\n")) as mock_sub:
        dur = probe_media_duration(
            "https://cdn.example.com/reel.mp4",
            http_headers={"Referer": "https://www.instagram.com/\r\nX-Injected: evil"},
        )
    assert dur == 15
    assert "-headers" not in mock_sub.call_args.args[0]


@pytest.mark.asyncio
async def test_facebook_twitter_reddit_photo_post_fallback_and_fb_normalization(tmp_path):
    """Facebook ('No video found'), X ('No video could be found'), and Reddit ('No media found') trigger photo delivery."""
    from bot import handle_single_track
    from downloader import format_download_error

    assert should_try_gallery_fallback("facebook", RuntimeError("ERROR: [facebook] 123: No video found.")) is True
    assert should_try_gallery_fallback("twitter", RuntimeError("No video could be found in this tweet")) is True
    assert should_try_gallery_fallback("reddit", RuntimeError("No media found")) is True

    # Facebook host + share query normalization produces same cache key across web/m/www shares
    fb_web = "https://web.facebook.com/100063839824679/posts/1660090769462235/?rdid=abc&share_url=https%3A%2F%2Fweb.facebook.com%2Fshare%2F1EZkeAjmwS%2F%3F_rdc%3D1%26_rdr"
    fb_www = "https://www.facebook.com/100063839824679/posts/1660090769462235/"
    assert normalize_media_url(fb_web) == normalize_media_url(fb_www)
    assert compute_media_key(fb_web) == compute_media_key(fb_www)

    # Clear user-facing error if login is required
    err_login = format_download_error(
        "ERROR: [facebook] 166: No video found. Check if this post is accessible in your browser without being logged-in.",
        platform="facebook",
    )
    assert "Download Blocked by Facebook" in err_login

    # End-to-end 3-photo Facebook post triggers gallery-dl delivery in Smart Auto
    photos = []
    for i in range(1, 4):
        p = tmp_path / f"fb_{i}.jpg"
        p.write_bytes(b"JPGDATA")
        photos.append(str(p))

    mock_update = MagicMock()
    mock_update.effective_chat.id = 707
    mock_update.effective_user.id = 707
    mock_update.effective_message.message_id = 15
    mock_update.callback_query = None
    mock_status = MagicMock()
    mock_status.edit_text = AsyncMock()
    mock_status.delete = AsyncMock()
    mock_context = MagicMock()
    mock_context.bot.send_chat_action = AsyncMock()
    mock_context.bot.send_media_group = AsyncMock()

    mock_dl = MagicMock()
    mock_dl.extract_video_id.return_value = None
    mock_dl.get_media_cache_key.return_value = compute_media_key(fb_web)
    mock_dl.download_audio.side_effect = RuntimeError("ERROR: [facebook] 166: No video found. Check if without being logged-in.")

    with patch("bot.get_user_preferences", new_callable=AsyncMock, return_value=("auto", "mp3_320", "mp4_720")), \
         patch("bot.cache_manager.get", new_callable=AsyncMock, return_value=None), \
         patch("bot.download_gallery_media", new_callable=AsyncMock, return_value={"media_paths": photos, "images": photos, "videos": []}):
        await handle_single_track(fb_web, mock_update, mock_context, mock_status, mock_dl)

    mock_context.bot.send_media_group.assert_called_once()
    assert len(mock_context.bot.send_media_group.call_args.kwargs["media"]) == 3


@pytest.mark.asyncio
async def test_registered_users_login_required_error_and_fb_host_canonicalization():
    """Registered-users login walls show clear Login Required UX, stop retries cleanly, and canonicalize web.facebook.com."""
    from downloader import format_download_error, get_short_error_reason
    from helpers.platforms import normalize_facebook_host, resolve_and_validate_redirect
    from worker import _is_permanent_download_error

    raw = "ERROR: [facebook] 1860538505248532: This video is only available for registered users. Use --cookies-from-browser or --cookies"
    msg = format_download_error(raw, platform="facebook")
    assert "Login Required on Facebook" in msg
    assert "private group" in msg
    assert get_short_error_reason(raw, platform="facebook") == "Login required"
    assert _is_permanent_download_error(RuntimeError(raw)) is True

    assert normalize_facebook_host("https://web.facebook.com/groups/771741217461605/permalink/1860538505248532/") == (
        "https://www.facebook.com/groups/771741217461605/permalink/1860538505248532/"
    )

    # Redirect resolving to web.facebook.com canonicalizes to www.facebook.com; /login.php stops safely
    fb_302 = MagicMock(status_code=302, headers={"location": "https://web.facebook.com/groups/1/permalink/2/"})
    done_200 = MagicMock(status_code=200, headers={})
    mock_client = MagicMock()
    mock_client.head = AsyncMock(side_effect=[fb_302, done_200])
    mock_client.get = AsyncMock(return_value=done_200)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client):
        resolved = await resolve_and_validate_redirect("https://www.facebook.com/share/p/1GcWj6xchx/")
    assert resolved == "https://www.facebook.com/groups/1/permalink/2/"

    login_php_302 = MagicMock(status_code=302, headers={"location": "https://www.facebook.com/login.php?next=https%3A%2F%2Ffacebook.com"})
    mock_client2 = MagicMock()
    mock_client2.head = AsyncMock(return_value=login_php_302)
    mock_client2.__aenter__ = AsyncMock(return_value=mock_client2)
    mock_client2.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client2):
        kept = await resolve_and_validate_redirect("https://www.facebook.com/share/p/1GcWj6xchx/")
    assert kept == "https://www.facebook.com/share/p/1GcWj6xchx/"


@pytest.mark.asyncio
async def test_facebook_stories_rejected_gracefully(tmp_path):
    """Facebook /stories/ URLs fail fast with a helpful UX message without blocking other FB/IG links."""
    from bot import handle_message
    from downloader import format_download_error
    from helpers.platforms import is_unsupported_facebook_story_url
    from worker import _is_permanent_download_error

    assert is_unsupported_facebook_story_url("https://www.facebook.com/stories/123456/7890/") is True
    assert is_unsupported_facebook_story_url("https://www.facebook.com/story.php?story_fbid=123&id=456") is False
    assert is_unsupported_facebook_story_url("https://www.instagram.com/stories/user/12345/") is False

    msg = format_download_error("FACEBOOK_STORY_UNSUPPORTED", platform="facebook")
    assert "Facebook Stories Not Supported" in msg
    assert _is_permanent_download_error(ValueError("FACEBOOK_STORY_UNSUPPORTED")) is True

    mock_update = MagicMock()
    mock_update.effective_user.id = 88
    mock_update.effective_chat.id = 88
    mock_update.callback_query = None
    mock_update.effective_message.text = "https://www.facebook.com/stories/123456/7890/"
    mock_update.effective_message.reply_text = AsyncMock()

    with patch("bot.rate_limiter.is_allowed", return_value=True), \
         patch("bot.handle_single_track", new_callable=AsyncMock) as mock_single:
        await handle_message(mock_update, MagicMock())

    mock_single.assert_not_called()
    assert "Facebook Stories Not Supported" in mock_update.effective_message.reply_text.call_args.args[0]

    dl = AudioDownloader(config=AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0))
    with pytest.raises(ValueError, match="FACEBOOK_STORY_UNSUPPORTED"):
        dl.download_audio("https://www.facebook.com/stories/123456/7890/")


def test_facebook_unsupported_and_empty_set_auth_error_messages():
    """Friends-only / photo.php Unsupported URL and gallery-dl empty media/set 404 show clear Facebook auth guidance."""
    from downloader import format_download_error, get_short_error_reason

    msg_unsupported = format_download_error(
        "ERROR: Unsupported URL: https://web.facebook.com/photo.php?fbid=122237494700501409&set=a.122101",
        platform="facebook",
    )
    assert "Facebook Authentication Required" in msg_unsupported
    assert "public Facebook post" in msg_unsupported

    msg_empty_set = format_download_error(
        "gallery-dl exited with code 4: [facebook][error] HttpError: '404 Not Found' for 'https://www.facebook.com/media/set/?set='",
        platform="facebook",
    )
    assert "Login Required on Facebook" in msg_empty_set
    assert "public post or public Reel" in msg_empty_set
    assert get_short_error_reason("HttpError: 404 for https://www.facebook.com/media/set/?set=", platform="facebook") == "Login required"


@pytest.mark.asyncio
async def test_reddit_share_links_old_json_video_and_gallery_fallback_and_errors(tmp_path):
    """Reddit /s/ share links resolve, old.reddit JSON rescues blocked videos/galleries, and Reddit errors stay accurate."""
    from downloader import format_download_error, get_short_error_reason
    from helpers.gallery import (
        _extract_reddit_media_fields,
        extract_gallery_or_carousel,
        fetch_reddit_submission_fallback_sync,
    )
    from helpers.platforms import is_shortlink_url, resolve_and_validate_redirect

    # 1. Reddit mobile /s/ share links are detected and resolved
    assert is_shortlink_url("https://www.reddit.com/r/pics/s/AbCdEf1234") is True
    assert is_shortlink_url("https://www.reddit.com/r/pics/comments/1abc2d/title/") is False

    s_302 = MagicMock(status_code=302, headers={"location": "https://www.reddit.com/r/videos/comments/1abc2d/cool/"})
    done_200 = MagicMock(status_code=200, headers={})
    mock_client = MagicMock()
    mock_client.head = AsyncMock(side_effect=[s_302, done_200])
    mock_client.get = AsyncMock(return_value=done_200)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("helpers.platforms.httpx.AsyncClient", return_value=mock_client):
        resolved = await resolve_and_validate_redirect("https://www.reddit.com/r/videos/s/AbCdEf1234")
    assert resolved == "https://www.reddit.com/r/videos/comments/1abc2d/cool/"

    # 2. _extract_reddit_media_fields handles crossposted video & multi-image gallery HTML entities
    crosspost = {
        "crosspost_parent_list": [
            {
                "secure_media": {
                    "reddit_video": {
                        "hls_url": "https://v.redd.it/xyz/HLSPlaylist.m3u8?a=1&amp;b=2",
                        "fallback_url": "https://v.redd.it/xyz/DASH_720.mp4",
                        "duration": 18,
                    }
                },
                "thumbnail": "https://b.thumbs.redditmedia.com/thumb.jpg",
            }
        ]
    }
    hls, fb_v, imgs, dur, th = _extract_reddit_media_fields(crosspost)
    assert hls == "https://v.redd.it/xyz/HLSPlaylist.m3u8?a=1&b=2"
    assert fb_v == "https://v.redd.it/xyz/DASH_720.mp4"
    assert dur == 18
    assert th == "https://b.thumbs.redditmedia.com/thumb.jpg"

    gallery_post = {
        "is_gallery": True,
        "gallery_data": {"items": [{"media_id": "m2"}, {"media_id": "m1"}]},
        "media_metadata": {
            "m1": {"s": {"u": "https://preview.redd.it/1.jpg?auto=webp&amp;s=abc"}},
            "m2": {"s": {"u": "https://preview.redd.it/2.jpg?auto=webp&amp;s=def"}},
        },
    }
    _, _, g_imgs, _, _ = _extract_reddit_media_fields(gallery_post)
    assert g_imgs == [
        "https://preview.redd.it/2.jpg?auto=webp&s=def",
        "https://preview.redd.it/1.jpg?auto=webp&s=abc",
    ]

    # 3. downloader fallback recovers video when yt-dlp's RedditIE hits HTML/JSONDecodeError login prompt
    cfg = AppConfig(bot_token="test", download_dir=tmp_path, domain_min_interval_sec=0.0)
    dl = AudioDownloader(config=cfg)
    reddit_video_meta = {
        "id": "1abc2d",
        "title": "Cool Clip",
        "artist": "poster",
        "duration": 18,
        "thumbnail": None,
        "video_hls_url": "https://v.redd.it/xyz/HLSPlaylist.m3u8",
        "video_fallback_url": "https://v.redd.it/xyz/DASH_720.mp4",
        "images": [],
        "webpage_url": "https://www.reddit.com/r/videos/comments/1abc2d/",
    }
    with patch.object(dl, "_extract_with_resilience", side_effect=RuntimeError("Account authentication is required. Use --cookies")), \
         patch("downloader.fetch_reddit_submission_fallback_sync", return_value=reddit_video_meta):
        info = dl.get_video_info("https://www.reddit.com/r/videos/comments/1abc2d/cool/")
    assert info["title"] == "Cool Clip"
    assert info["duration"] == 18

    (tmp_path / "1abc2d.mp4").write_bytes(b"MP4")
    call_urls = []

    def fake_extract(u, **kwargs):
        call_urls.append(u)
        if "reddit.com" in u:
            raise RuntimeError("Account authentication is required. Use --cookies")
        return {"id": "HLSPlaylist", "title": "HLS", "duration": 18}

    with patch.object(dl, "_extract_with_resilience", side_effect=fake_extract), \
         patch("downloader.fetch_reddit_submission_fallback_sync", return_value=reddit_video_meta):
        res = dl.download_audio("https://www.reddit.com/r/videos/comments/1abc2d/cool/", output_dir=tmp_path, audio_format="mp4_720")
    assert res["duration"] == 18
    assert "v.redd.it" in call_urls[-1]

    # 4. extract_gallery_or_carousel falls back to old.reddit JSON gallery when gallery-dl fails
    assert should_try_gallery_fallback("reddit", RuntimeError("Account authentication is required")) is True

    async def fail_primary(**kwargs):
        raise RuntimeError("403 Forbidden")

    def fake_cdn_dl(asset_url, dest_path, **kwargs):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"IMG")
        return dest_path

    reddit_json_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value=[{"data": {"children": [{"data": {"id": "gal1", "title": "Pics", "author": "u1", **gallery_post}}]}}]),
    )
    mock_rx = MagicMock()
    mock_rx.get = MagicMock(return_value=reddit_json_resp)
    mock_rx.__enter__ = MagicMock(return_value=mock_rx)
    mock_rx.__exit__ = MagicMock(return_value=False)

    with patch("helpers.gallery.httpx.Client", return_value=mock_rx), \
         patch("helpers.gallery._download_cdn_asset_sync", side_effect=fake_cdn_dl):
        gal_res = await extract_gallery_or_carousel(
            url="https://www.reddit.com/gallery/gal1",
            output_dir=tmp_path / "gal",
            primary_fn=fail_primary,
        )
    assert len(gal_res["images"]) == 2

    # 5. Accurate Reddit error messages (zero Facebook "private group" copy leaking)
    rd_msg = format_download_error("Account authentication is required. Use --cookies", platform="reddit")
    assert "Reddit Access Restricted" in rd_msg
    assert "private group" not in rd_msg
    assert "cookies" not in rd_msg.lower()
    assert "on the server" not in rd_msg.lower()
    assert get_short_error_reason("Account authentication is required", platform="reddit") == "Login required"

    q_msg = format_download_error("Quarantined subreddit; an account that has opted in is required. Use --cookies", platform="reddit")
    assert "Restricted Reddit Subreddit" in q_msg











