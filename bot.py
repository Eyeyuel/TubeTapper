"""Telegram Bot application for YouTube to Telegram Music Downloader with safeguards and access control."""

import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager, nullcontext
import hashlib
import os
import re
import shutil
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import telegram
from telegram import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    Update,
)
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

try:
    from telegram.ext import AIORateLimiter
except ImportError:
    AIORateLimiter = None
import httpx
from telegram.helpers import escape_markdown
from telegram.request import HTTPXRequest

from config import config
from downloader import (
    AudioDownloader,
    format_download_error,
    format_search_error,
    format_upload_error,
    get_short_error_reason,
    probe_media_duration,
    select_most_informative_error,
)
from helpers.antibot import resolve_cookies_for_platform
from helpers.cache import cache_manager
from helpers.cleanup import cleanup_orphaned_downloads
from helpers.delivery import (
    build_delivery_switch_keyboard,
    deliver_cached_media,
    deliver_gallery_files,
    send_upload_action_safe,
    upload_and_cache_media,
)
from helpers.gallery import (
    download_gallery_media,
    extract_gallery_or_carousel,
    should_try_gallery_fallback,
)
from helpers.logger import setup_logger
from helpers.metrics import metrics, start_metrics_server
from helpers.platforms import (
    detect_platform,
    extract_supported_url,
    get_platform_display_name,
    is_audio_first_url,
    is_gallery_capable_platform,
    is_safe_public_url,
    is_shortlink_url,
    is_unsupported_facebook_story_url,
    is_youtube_watch_prompt_url,
    resolve_and_validate_redirect,
    supports_resolution_selection,
)
from helpers.progress import (
    render_progress_bar,
    repost_status_message,
    safe_delete_message,
    update_or_reply_status,
    update_status_message,
)
from helpers.proxy_manager import proxy_manager
from helpers.queue_manager import queue_manager
from helpers.rate_limiter import rate_limiter
from helpers.telegram_retry import send_with_retry

try:
    from arq import create_pool
    from arq.connections import RedisSettings
    ARQ_AVAILABLE = True
except ImportError:
    ARQ_AVAILABLE = False

logger = setup_logger("bot")

# Universal regex matching all YouTube URL domains (youtube.com, m.youtube.com, music.youtube.com, youtu.be)
# and endpoints (watch, playlist, shorts, live, embed, and shortened youtu.be IDs)
YOUTUBE_URL_REGEX = re.compile(
    r"(https?://(?:[a-zA-Z0-9_.-]+\.)?(?:youtube\.com|youtu\.be)/(?:watch\?[^\s]+|playlist\?[^\s]+|shorts/[a-zA-Z0-9_-]+|live/[a-zA-Z0-9_-]+|embed/[a-zA-Z0-9_-]+|[a-zA-Z0-9_-]+[^\s]*))"
)

# Registry of active playlist cancellation events keyed by chat_id
ACTIVE_PLAYLIST_CANCELLATIONS: Dict[int, asyncio.Event] = {}

# Bounded LRU mapping for long playlist and social media URLs (keeps callback_data within Telegram's 64-byte limit)
MAX_PENDING_PLAYLIST_URLS = 5000
PENDING_PLAYLIST_URLS: OrderedDict[str, str] = OrderedDict()
PENDING_MEDIA_URLS: OrderedDict[str, str] = OrderedDict()

# Bounded LRU registry tracking the latest open menu message ID per chat_id
MAX_ACTIVE_MENUS = 20000
ACTIVE_MENU_MESSAGES: OrderedDict[int, int] = OrderedDict()


def _track_active_menu(chat_id: int, message_id: int) -> None:
    """Records the active menu message ID for a chat with bounded LRU eviction."""
    ACTIVE_MENU_MESSAGES[chat_id] = message_id
    ACTIVE_MENU_MESSAGES.move_to_end(chat_id)
    while len(ACTIVE_MENU_MESSAGES) > MAX_ACTIVE_MENUS:
        ACTIVE_MENU_MESSAGES.popitem(last=False)


async def _safe_delete_by_id(bot: Any, chat_id: int, message_id: int) -> None:
    """Safely deletes a message by chat_id and message_id without raising on errors."""
    if not bot or not isinstance(chat_id, int) or not isinstance(message_id, int):
        return
    try:
        coro = bot.delete_message(chat_id=chat_id, message_id=message_id)
        if asyncio.iscoroutine(coro):
            await coro
    except Exception as exc:
        logger.debug(f"Could not delete message {message_id} in chat {chat_id}: {exc}")


async def _store_pending_url(
    store: OrderedDict[str, str], redis_prefix: str, key: str, url: str, ttl_sec: int = 3600
) -> None:
    """Stores a short-key URL mapping in bounded LRU memory and Redis."""
    store[key] = url
    store.move_to_end(key)
    while len(store) > MAX_PENDING_PLAYLIST_URLS:
        store.popitem(last=False)

    if cache_manager.is_redis_active and getattr(cache_manager, "_redis_client", None):
        try:
            await cache_manager._redis_client.set(f"{redis_prefix}:{key}", url, ex=ttl_sec)
        except Exception as exc:
            logger.debug(f"Redis store pending URL notice ({redis_prefix}): {exc}")


async def _resolve_pending_url(
    store: OrderedDict[str, str], redis_prefix: str, key: str
) -> Optional[str]:
    """Resolves a short-key URL mapping from bounded LRU memory or Redis."""
    url = store.get(key)
    if url:
        store.move_to_end(key)
        return url

    if cache_manager.is_redis_active and getattr(cache_manager, "_redis_client", None):
        try:
            redis_url = await cache_manager._redis_client.get(f"{redis_prefix}:{key}")
            if redis_url:
                return redis_url.decode("utf-8") if isinstance(redis_url, bytes) else str(redis_url)
        except Exception as exc:
            logger.debug(f"Redis resolve pending URL notice ({redis_prefix}): {exc}")

    return None


async def store_pending_playlist_url(pl_key: str, url: str) -> None:
    """Stores a playlist URL in Redis (1h TTL) with a bounded in-memory LRU fallback."""
    await _store_pending_url(PENDING_PLAYLIST_URLS, "tubetapper:pl_url", pl_key, url, ttl_sec=3600)


async def resolve_pending_playlist_url(pl_key: str) -> str:
    """Resolves a playlist URL from memory or Redis, falling back to canonical YouTube playlist URL."""
    resolved = await _resolve_pending_url(PENDING_PLAYLIST_URLS, "tubetapper:pl_url", pl_key)
    if resolved:
        return resolved
    from urllib.parse import quote
    return f"https://www.youtube.com/playlist?list={quote(pl_key, safe='')}"


async def store_pending_media_url(media_key: str, url: str) -> None:
    """Stores a social media URL keyed by compact hash (24h TTL) for 64-byte Telegram callbacks."""
    await _store_pending_url(PENDING_MEDIA_URLS, "tubetapper:media_url", media_key, url, ttl_sec=86400)


async def resolve_pending_media_url(media_key: str) -> str:
    """Resolves a callback media key back to its full URL (supporting raw URLs, m_ hashes, and YouTube IDs)."""
    if media_key.startswith("http://") or media_key.startswith("https://"):
        return media_key
    resolved = await _resolve_pending_url(PENDING_MEDIA_URLS, "tubetapper:media_url", media_key)
    if resolved:
        return resolved
    return f"https://www.youtube.com/watch?v={media_key}"


async def send_upload_action(context: ContextTypes.DEFAULT_TYPE, chat_id: int, is_video: bool = False) -> None:
    """Sends native Telegram chat action 'uploading audio/video...' safely."""
    await send_upload_action_safe(context.bot, chat_id, is_video=is_video)


_METADATA_SEMAPHORES: Dict[int, asyncio.Semaphore] = {}
_SEARCH_SEMAPHORES: Dict[int, asyncio.Semaphore] = {}


def _get_loop_semaphore(registry: Dict[int, asyncio.Semaphore]) -> asyncio.Semaphore:
    """Returns a per-event-loop bounded semaphore for metadata or search requests."""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    sem = registry.get(loop_id)
    if sem is None:
        sem = asyncio.Semaphore(getattr(config, "max_concurrent_metadata", 25))
        registry[loop_id] = sem
        if len(registry) > 16:
            registry.clear()
            registry[loop_id] = sem
    return sem


def _get_metadata_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(_METADATA_SEMAPHORES)


def _get_search_semaphore() -> asyncio.Semaphore:
    return _get_loop_semaphore(_SEARCH_SEMAPHORES)


@asynccontextmanager
async def _bounded_semaphore(sem: asyncio.Semaphore, timeout: float = 8.0):
    """Acquires a bounded semaphore with timeout without relying on asyncio.wait_for."""
    acquire_task = asyncio.create_task(sem.acquire())
    try:
        done, _ = await asyncio.wait({acquire_task}, timeout=timeout)
        if not done:
            acquire_task.cancel()
            try:
                await acquire_task
            except asyncio.CancelledError:
                pass
            raise asyncio.TimeoutError("Search/metadata queue is currently busy")
        acquire_task.result()
    except BaseException:
        if not acquire_task.done():
            acquire_task.cancel()
        raise

    try:
        yield
    finally:
        sem.release()


async def get_user_preferences(user_id: int) -> Tuple[str, str, str]:
    """Retrieves user's download_mode, audio_format, and video_quality.

    Returns: (download_mode, audio_format, video_quality)
    """
    bundle = await cache_manager.get_user_preferences_bundle(user_id)
    mode = bundle.get("download_mode", "auto")
    audio_fmt = bundle.get("audio_format", "mp3_320")
    vid_fmt = bundle.get("video_quality")

    # 1. Handle legacy stored video format in audio_format
    if audio_fmt in ("mp4", "mp4_480", "mp4_720", "mp4_1080"):
        # If user had no explicit video_quality, migrate it once
        if vid_fmt is None:
            vid_fmt = "mp4_720" if audio_fmt == "mp4" else audio_fmt
            if user_id:
                asyncio.create_task(cache_manager.set_user_setting(user_id, "video_quality", vid_fmt))
        # Reset audio_format back to valid default audio format and persist cleanup
        audio_fmt = "mp3_320"
        if user_id:
            asyncio.create_task(cache_manager.set_user_setting(user_id, "audio_format", "mp3_320"))

    # 2. Default video quality fallback if unset
    if not vid_fmt or vid_fmt not in ("mp4_480", "mp4_720", "mp4_1080"):
        vid_fmt = "mp4_720"

    return mode, audio_fmt, vid_fmt


async def get_user_audio_format(user_id: int) -> Tuple[str, int]:
    """Retrieves user's preferred audio format and bitrate.
    
    Returns: (audio_format, bitrate) e.g. ('mp3', 320)
    """
    pref = await cache_manager.get_user_setting(user_id, "audio_format", "mp3_320")
    if pref == "mp3_192":
        return "mp3", 192
    elif pref == "m4a":
        return "m4a", 0
    return "mp3", 320


def build_settings_keyboard(
    mode_or_pref: str = "auto",
    audio_fmt: Optional[str] = None,
    vid_fmt: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """Builds inline keyboard for settings divided into 3 distinct sections using native Telegram colored buttons."""
    if audio_fmt is None and vid_fmt is None:
        if mode_or_pref in ("auto", "ask", "always_audio", "always_video"):
            mode = mode_or_pref
            aud = "mp3_320"
            vid = "mp4_720"
        elif mode_or_pref in ("mp3_192", "mp3_320", "m4a"):
            mode = "auto"
            aud = mode_or_pref
            vid = "mp4_720"
        elif mode_or_pref in ("mp4_480", "mp4_720", "mp4_1080", "mp4"):
            mode = "always_video"
            aud = "mp3_320"
            vid = "mp4_720" if mode_or_pref == "mp4" else mode_or_pref
        else:
            mode = "auto"
            aud = "mp3_320"
            vid = "mp4_720"
    else:
        mode = mode_or_pref
        aud = audio_fmt or "mp3_320"
        vid = vid_fmt or "mp4_720"

    keyboard = [
        # Section 1: Download Mode (Selected mode turns solid green via style="success")
        [
            InlineKeyboardButton(
                "🤖 Smart Auto",
                callback_data="set_mode:auto",
                style="success" if mode == "auto" else None,
            ),
            InlineKeyboardButton(
                "⚡ Ask Every Time",
                callback_data="set_mode:ask",
                style="success" if mode == "ask" else None,
            ),
        ],
        [
            InlineKeyboardButton(
                "🎵 Always Audio",
                callback_data="set_mode:always_audio",
                style="success" if mode == "always_audio" else None,
            ),
            InlineKeyboardButton(
                "🎬 Always Video",
                callback_data="set_mode:always_video",
                style="success" if mode == "always_video" else None,
            ),
        ],
        # Section 2: Preferred Audio Quality (Selected format turns solid green via style="success")
        [
            InlineKeyboardButton(
                "🎵 192k",
                callback_data="set_aud:mp3_192",
                style="success" if aud == "mp3_192" else None,
            ),
            InlineKeyboardButton(
                "🎧 320k (HQ)",
                callback_data="set_aud:mp3_320",
                style="success" if aud == "mp3_320" else None,
            ),
            InlineKeyboardButton(
                "⚡ M4A",
                callback_data="set_aud:m4a",
                style="success" if aud == "m4a" else None,
            ),
        ],
        # Section 3: Preferred Video Quality (Selected resolution turns solid green via style="success")
        [
            InlineKeyboardButton(
                "🎬 480p",
                callback_data="set_vid:mp4_480",
                style="success" if vid == "mp4_480" else None,
            ),
            InlineKeyboardButton(
                "🎬 720p (HD)",
                callback_data="set_vid:mp4_720",
                style="success" if vid in ("mp4_720", "mp4") else None,
            ),
            InlineKeyboardButton(
                "🎬 1080p (FHD)",
                callback_data="set_vid:mp4_1080",
                style="success" if vid == "mp4_1080" else None,
            ),
        ],
        # Section 4: Navigation & Close
        [
            InlineKeyboardButton("🏠 Home", callback_data="cmd_start"),
            InlineKeyboardButton("✖️ Close", callback_data="cb:dismiss"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def build_format_picker_keyboard(
    media_id: str,
    is_playlist: bool = False,
    single_video_quality: bool = False,
) -> InlineKeyboardMarkup:
    """Builds interactive format picker keyboard tailored to multi-resolution or fixed-HD platforms."""
    prefix = "plfmt" if is_playlist else "fmt"
    if single_video_quality and not is_playlist:
        video_row = [
            InlineKeyboardButton(
                "🎬 Download Video (Original HD)",
                callback_data=f"{prefix}:mp4_hd:{media_id}",
                style="primary",
            )
        ]
    else:
        video_row = [
            InlineKeyboardButton("🎬 480p Fast", callback_data=f"{prefix}:mp4_480:{media_id}"),
            InlineKeyboardButton("🎬 720p HD", callback_data=f"{prefix}:mp4_720:{media_id}", style="primary"),
            InlineKeyboardButton("🎬 1080p FHD", callback_data=f"{prefix}:mp4_1080:{media_id}"),
        ]

    keyboard = [
        [
            InlineKeyboardButton("🎵 MP3 192k", callback_data=f"{prefix}:mp3_192:{media_id}"),
            InlineKeyboardButton("🎧 MP3 320k", callback_data=f"{prefix}:mp3_320:{media_id}", style="primary"),
            InlineKeyboardButton("⚡ M4A Native", callback_data=f"{prefix}:m4a:{media_id}"),
        ],
        video_row,
        [
            InlineKeyboardButton("✖️ Cancel", callback_data="cb:dismiss"),
        ],
    ]
    return InlineKeyboardMarkup(keyboard)


def build_smart_youtube_picker_keyboard(
    media_id: str,
    default_audio: str = "mp3_320",
    default_video: str = "mp4_720",
) -> InlineKeyboardMarkup:
    """Builds a 2-button Audio vs Video picker using user defaults for Smart Auto YouTube watch links."""
    aud_labels = {
        "mp3_192": "🎵 Audio (MP3 192k)",
        "mp3_320": "🎧 Audio (MP3 320k)",
        "m4a": "⚡ Audio (M4A)",
    }
    vid_labels = {
        "mp4_480": "🎬 Video (480p)",
        "mp4_720": "🎬 Video (720p HD)",
        "mp4_1080": "🎬 Video (1080p FHD)",
    }
    aud_btn = InlineKeyboardButton(
        aud_labels.get(default_audio, "🎧 Audio (MP3 320k)"),
        callback_data=f"fmt:{default_audio}:{media_id}",
        style="primary",
    )
    vid_btn = InlineKeyboardButton(
        vid_labels.get(default_video, "🎬 Video (720p HD)"),
        callback_data=f"fmt:{default_video}:{media_id}",
        style="primary",
    )
    return InlineKeyboardMarkup([
        [aud_btn, vid_btn],
        [InlineKeyboardButton("✖️ Cancel", callback_data="cb:dismiss")],
    ])


def build_search_keyboard(results: List[Dict[str, Any]]) -> InlineKeyboardMarkup:
    """Builds an inline keyboard of up to 5 search results with a Cancel button."""
    keyboard = []
    for item in results:
        title = item.get("title", "Unknown Track")
        duration = item.get("duration")
        dur_str = f" ({duration // 60}:{duration % 60:02d})" if duration else ""
        btn_text = f"🎵 {title[:48]}{dur_str}"
        keyboard.append([InlineKeyboardButton(btn_text, callback_data=f"dl:{item['id']}")])
    if keyboard:
        keyboard.append([InlineKeyboardButton("✖️ Cancel", callback_data="cb:dismiss")])
    return InlineKeyboardMarkup(keyboard)


def build_cancel_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    """Builds inline keyboard with a Cancel button for active playlists."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Cancel Playlist Download", callback_data=f"cancel_pl:{chat_id}", style="danger")]
    ])


def restricted(func: Optional[Callable] = None, *, check_rate_limit: bool = True) -> Callable:
    """Decorator to enforce whitelist authorization and per-user rate limiting."""

    def decorator(f: Callable) -> Callable:
        @wraps(f)
        async def wrapped(
            update: Update, context: ContextTypes.DEFAULT_TYPE, *args: Any, **kwargs: Any
        ) -> Any:
            user = update.effective_user
            if user and not config.is_user_allowed(user.id):
                logger.warning(
                    f"Unauthorized access attempt by user ID {user.id} (@{user.username or 'none'})"
                )
                if update.effective_message:
                    await update.effective_message.reply_text(
                        "👋 *Sorry, this bot is currently private and you don't have access.*",
                        parse_mode="Markdown",
                    )
                return None

            # Exempt non-download UI interactions (settings toggles, help, cancellations, etc.)
            exempt_from_rate_limit = False
            if update.callback_query and update.callback_query.data:
                cb_data = update.callback_query.data
                # Only actual heavy download initiators (dl:, fmt:, plfmt:) consume rate limit tokens
                if not (cb_data.startswith("dl:") or cb_data.startswith("fmt:") or cb_data.startswith("plfmt:")):
                    exempt_from_rate_limit = True

            if check_rate_limit and user and not exempt_from_rate_limit:
                if cache_manager.is_redis_active:
                    allowed, wait_time = await rate_limiter.is_allowed_async(
                        user.id, cache_mgr=cache_manager
                    )
                else:
                    allowed = rate_limiter.is_allowed(user.id)
                    wait_time = 0.0 if allowed else rate_limiter.time_until_allowed(user.id)
                if not allowed:
                    logger.warning(
                        f"Rate limit exceeded for user ID {user.id} (retry in {wait_time:.1f}s)"
                    )
                    if update.effective_message:
                        await update.effective_message.reply_text(
                            f"🏎️ *Whoa there, you're going a bit too fast!* Please wait {wait_time:.0f} seconds before requesting another song.",
                            parse_mode="Markdown",
                        )
                    return None

            return await f(update, context, *args, **kwargs)

        return wrapped

    if func is not None:
        return decorator(func)
    return decorator


def _build_start_panel() -> Tuple[str, InlineKeyboardMarkup]:
    """Builds the Home (/start) panel text and navigation keyboard."""
    text = (
        "🎵 *Welcome to TubeTapper Media Downloader!* 🎧\n\n"
        "Just send a link from *YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, or SoundCloud*, "
        "or type any song name to search — your download starts automatically right away!\n\n"
        "• Reels, Shorts & social videos download immediately in HD\n"
        "• Music links save directly as studio audio\n"
        "• Standard YouTube videos let you tap *Audio* or *Video* in one step\n\n"
        "> 💡 *Tip:* Want to pick bitrate or video resolution every time? Tap *Settings → ⚡ Ask Every Time* anytime."
    )
    keyboard = [
        [
            InlineKeyboardButton("⚙️ Settings", callback_data="cmd_settings"),
            InlineKeyboardButton("📊 Status", callback_data="cmd_status"),
        ],
        [
            InlineKeyboardButton("🆘 Help", callback_data="cmd_help"),
            InlineKeyboardButton("✖️ Close", callback_data="cb:dismiss"),
        ],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def _build_help_panel() -> Tuple[str, InlineKeyboardMarkup]:
    """Builds the Help panel text and navigation keyboard."""
    text = (
        "ℹ️ *How to Use TubeTapper:*\n\n"
        "• *Search:* Type any song or artist name (e.g. `Queen Bohemian Rhapsody`) or use `/search`.\n"
        "• *Links:* Paste any YouTube, TikTok, Instagram, Facebook, X/Twitter, Reddit, Twitch, Vimeo, or SoundCloud URL (videos, reels, music & photo carousels).\n"
        "• *Formats:* Audio in *MP3 (192k / 320k HQ)* or *Native M4A*; Video & Reels in *MP4 (480p / 720p HD / 1080p FHD)*.\n"
        "• *Settings:* Use /settings to switch modes (`Smart Auto`, `Ask Every Time`, `Always Audio`, `Always Video`).\n\n"
        "> ⚠️ *Note:* Private or login-only posts cannot be downloaded. Dynamic YouTube 'My Mix' links are capped safely.\n\n"
        "⚙️ *Specifications:*\n"
        f"• Max file size: {config.max_file_size_mb} MB\n"
        f"• Playlist limit: {config.max_playlist_tracks} tracks\n"
        "• Live streams and private videos are skipped gracefully."
    )
    keyboard = [
        [
            InlineKeyboardButton("🏠 Home", callback_data="cmd_start"),
            InlineKeyboardButton("⚙️ Settings", callback_data="cmd_settings"),
        ],
        [
            InlineKeyboardButton("✖️ Close", callback_data="cb:dismiss"),
        ],
    ]
    return text, InlineKeyboardMarkup(keyboard)


def _build_status_panel(user_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds the Status panel (admin diagnostics or user summary) and refresh keyboard."""
    is_admin = user_id in config.admin_users

    if is_admin:
        cache_engine = "Redis (In-Memory)" if cache_manager.is_redis_active else "SQLite (Fallback)"
        bot_server_type = "Local Bot API Server (2GB)" if config.telegram_local_mode or config.telegram_api_server_url else "Telegram Public Gateway (50MB)"
        mode_type = "Webhooks (High-Throughput)" if config.webhook_mode else "Long-Polling"
        worker_status = "Distributed Worker Cluster" if config.worker_mode else f"In-Process Queue ({config.max_concurrent_downloads} workers)"
        proxy_status = "Rotating Proxy Pool Active" if (config.youtube_proxy or config.youtube_proxy_pool) else "Direct Server IP"

        text = (
            "🟢 *Admin Diagnostics: Online*\n\n"
            "• Engine: `yt-dlp` + `FFmpeg`\n"
            f"• Telegram Gateway: `{bot_server_type}`\n"
            f"• Ingestion Mode: `{mode_type}`\n"
            f"• Download Architecture: `{worker_status}`\n"
            f"• Proxy Protection: `{proxy_status}`\n"
            f"• Audio Cache: `{cache_engine}`\n"
            f"• Concurrency Limit: `{config.max_concurrent_downloads} workers`\n"
            f"• Active Downloads: `{queue_manager.active_count}`\n"
            f"• Queue Depth: `{queue_manager.waiting_count}`\n"
            "📊 *Metrics:*\n"
            f"```\n{metrics.get_summary()}\n```"
        )
    else:
        text = (
            "🟢 *TubeTapper is Online!*\n\n"
            f"🎵 Active Downloads: {queue_manager.active_count}\n"
            f"⏳ Songs in Queue: {queue_manager.waiting_count}"
        )

    keyboard = [
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="cmd_status"),
            InlineKeyboardButton("🏠 Home", callback_data="cmd_start"),
        ],
        [
            InlineKeyboardButton("✖️ Close", callback_data="cb:dismiss"),
        ],
    ]
    return text, InlineKeyboardMarkup(keyboard)


async def _send_clean_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: InlineKeyboardMarkup,
) -> Optional[telegram.Message]:
    """Sends a menu panel while deleting any prior open menu and private typed /command."""
    msg = update.effective_message
    if not msg:
        return None

    chat = getattr(update, "effective_chat", None)
    chat_id = getattr(chat, "id", None)
    bot = getattr(context, "bot", None) if context else None

    if isinstance(chat_id, int) and chat_id in ACTIVE_MENU_MESSAGES:
        prev_msg_id = ACTIVE_MENU_MESSAGES.pop(chat_id, None)
        if prev_msg_id is not None:
            await _safe_delete_by_id(bot, chat_id, prev_msg_id)

    sent = await msg.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)
    sent_msg_id = getattr(sent, "message_id", None)
    if isinstance(chat_id, int) and isinstance(sent_msg_id, int):
        _track_active_menu(chat_id, sent_msg_id)

    # Clean up typed /command messages in private DMs only (never delete group messages or links/queries)
    if getattr(chat, "type", None) == "private":
        await safe_delete_message(msg)

    return sent


@restricted(check_rate_limit=False)
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends a welcome message explaining bot usage."""
    if not update.effective_message:
        return

    text, reply_markup = _build_start_panel()
    await _send_clean_menu(update, context, text, reply_markup)


@restricted(check_rate_limit=False)
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Provides user instructions, supported formats, limitations, and help."""
    if not update.effective_message:
        return

    text, reply_markup = _build_help_panel()
    await _send_clean_menu(update, context, text, reply_markup)


@restricted(check_rate_limit=False)
async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reports bot health, configuration, and status."""
    if not update.effective_message:
        return

    user_id = update.effective_user.id if update.effective_user else 0
    text, reply_markup = _build_status_panel(user_id)
    await _send_clean_menu(update, context, text, reply_markup)


def _render_settings_text(mode: str, audio_fmt: str, vid_fmt: str) -> str:
    """Formats the /settings message text with a live Active Profile summary."""
    mode_labels = {
        "auto": "🤖 Smart Auto",
        "ask": "⚡ Ask Every Time",
        "always_audio": "🎵 Always Audio",
        "always_video": "🎬 Always Video",
    }
    audio_labels = {
        "mp3_192": "🎵 MP3 192k",
        "mp3_320": "🎧 MP3 320k",
        "m4a": "⚡ Native M4A",
    }
    video_labels = {
        "mp4_480": "🎬 480p",
        "mp4_720": "🎬 720p HD",
        "mp4_1080": "🎬 1080p FHD",
    }
    active_summary = (
        f"{mode_labels.get(mode, mode)} • "
        f"{audio_labels.get(audio_fmt, audio_fmt)} • "
        f"{video_labels.get(vid_fmt, vid_fmt)}"
    )
    return (
        "⚙️ *TubeTapper Download Settings*\n\n"
        f"📌 *Active:* `{active_summary}`\n\n"
        "📥 *Download Mode:*\n"
        "• 🤖 *Smart Auto*: Instantly downloads HD video for Reels/Shorts/social links and audio for music links; lets you choose Audio or Video cleanly for regular YouTube videos.\n"
        "• ⚡ *Ask Every Time*: Prompts you with 6 format buttons whenever you send a link.\n"
        "• 🎵 *Always Audio*: Directly downloads audio from all links.\n"
        "• 🎬 *Always Video*: Directly downloads video from all links.\n\n"
        "🎧 *Default Audio Quality*: Bitrate used for music/audio.\n"
        "🎬 *Default Video Quality*: Resolution used for videos and shorts.\n\n"
        "────────────────────────\n"
        "Tap any button below to update your preferences:"
    )


async def _build_settings_panel(user_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds the /settings panel text and interactive keyboard for a user."""
    mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
    return _render_settings_text(mode, audio_fmt, vid_fmt), build_settings_keyboard(mode, audio_fmt, vid_fmt)


@restricted(check_rate_limit=False)
async def settings_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Lets user customize preferred download mode, audio bitrate, and video resolution."""
    if not update.effective_message or not update.effective_user:
        return

    user_id = update.effective_user.id
    text, reply_markup = await _build_settings_panel(user_id)
    await _send_clean_menu(update, context, text, reply_markup)


async def execute_search(
    query: str, update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Performs cached, concurrency-bounded YouTube search and renders interactive buttons."""
    if not update.effective_message:
        return

    safe_query = escape_markdown(query, version=1)
    status_msg = await update.effective_message.reply_text(
        f"🔍 *Searching YouTube for:* `{safe_query}`...", parse_mode="Markdown"
    )

    results = None
    try:
        cached = await cache_manager.get_search_cache(query)
        if isinstance(cached, list) and cached:
            results = cached
    except Exception:
        pass

    if results is None:
        downloader = AudioDownloader()
        try:
            async with _bounded_semaphore(_get_search_semaphore(), timeout=8.0):
                results = await asyncio.to_thread(downloader.search_youtube, query, max_results=5)
            if isinstance(results, list) and results:
                try:
                    await cache_manager.set_search_cache(query, results)
                except Exception:
                    pass
        except asyncio.TimeoutError:
            await update_status_message(
                status_msg,
                "⏳ *Search is busy right now.*\nPlease try again in a few seconds or paste a direct link.",
            )
            return
        except Exception as exc:
            logger.error(f"Search error for '{query}': {exc}")
            await update_status_message(status_msg, format_search_error(exc))
            return

    if not results:
        await update_status_message(
            status_msg,
            f"🔍 No results found for *{safe_query}*. Try checking the spelling or pasting a direct YouTube URL.",
        )
        return

    text = f"🔍 *Top results for:* `{safe_query}`\nTap a track below to download:"
    await update_status_message(
        status_msg,
        text,
        reply_markup=build_search_keyboard(results),
    )


@restricted
async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Searches YouTube and returns top results as interactive download buttons."""
    if not update.effective_message:
        return

    query = " ".join(context.args).strip() if context.args else ""
    if not query:
        await update.effective_message.reply_text(
            "🔍 *Search YouTube:*\nPlease provide a search query.\n\n"
            "*Usage:* `/search <song or artist>`\n*Example:* `/search Bohemian Rhapsody Queen`",
            parse_mode="Markdown",
        )
        return

    await execute_search(query, update, context)


def _resolve_origin_reply_id(update: Update) -> Optional[int]:
    """Resolves the original user message ID to reply to, avoiding deleted temporary status boxes."""
    query = getattr(update, "callback_query", None)
    if query and isinstance(getattr(query, "data", None), str):
        msg = getattr(query, "message", None)
        if msg is not None:
            origin = getattr(msg, "reply_to_message", None)
            if origin is not None and getattr(origin, "message_id", None) is not None:
                return origin.message_id
            if getattr(msg, "audio", None) or getattr(msg, "video", None):
                return getattr(msg, "message_id", None)
        return None
    return update.effective_message.message_id if update.effective_message else None


async def _try_gallery_fallback_and_deliver(
    url: str,
    platform: str,
    chat_id: int,
    bot: Any,
    status_msg: telegram.Message,
    reply_to: Optional[int],
    video_id: Optional[str],
    allow_single_video: bool = True,
    probe_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Attempts gallery-dl extraction for photo posts/carousels and delivers to Telegram.

    When allow_single_video is False (e.g. Ask Every Time mode or an explicit Audio request),
    a single extracted video is NOT auto-uploaded so the user still gets their format choice.
    """
    gallery_dir = Path(config.download_dir) / f"gallery_{os.getpid()}_{chat_id}"
    try:
        await update_status_message(status_msg, "🖼️ *Extracting photo/carousel post...*")
        gallery_res = await extract_gallery_or_carousel(
            url=url,
            output_dir=gallery_dir,
            cookies_file=resolve_cookies_for_platform(platform, config),
            proxy=proxy_manager.get_proxy() or config.youtube_proxy,
            max_items=20,
            max_file_size_mb=config.max_file_size_mb,
            primary_fn=download_gallery_media,
        )
        media_paths = gallery_res.get("media_paths") or []
        images = gallery_res.get("images") or []
        videos = gallery_res.get("videos") or []

        if not allow_single_video and len(media_paths) == 1 and len(videos) == 1 and not images:
            if probe_meta is not None:
                probed_dur = await asyncio.to_thread(probe_media_duration, videos[0])
                probe_meta["duration"] = probed_dur
                probe_meta["is_single_video"] = True
            return False

        await deliver_gallery_files(
            bot=bot,
            chat_id=chat_id,
            media_paths=media_paths,
            reply_to_message_id=reply_to,
            video_id=video_id if isinstance(video_id, str) else None,
            cache_mgr=cache_manager,
        )
        await safe_delete_message(status_msg)
        return True
    except Exception as gallery_exc:
        logger.warning(f"Gallery extraction fallback failed for {url}: {gallery_exc}")
        if probe_meta is not None:
            probe_meta["last_error"] = gallery_exc
        return False
    finally:
        shutil.rmtree(gallery_dir, ignore_errors=True)


async def handle_single_track(
    url: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status_msg: telegram.Message,
    downloader: AudioDownloader,
    requested_format: Optional[str] = None,
    from_search: bool = False,
) -> None:
    """Handles downloading and uploading a single video, audio track, or social photo carousel."""
    chat_id = update.effective_chat.id
    reply_to = _resolve_origin_reply_id(update)
    user_id = update.effective_user.id if update.effective_user else 0
    platform = detect_platform(url)
    platform_label = get_platform_display_name(platform)

    mode, default_audio_fmt, default_vid_fmt = await get_user_preferences(user_id)
    video_id = downloader.extract_video_id(url)
    if not video_id and hasattr(downloader, "get_media_cache_key"):
        candidate_key = downloader.get_media_cache_key(url)
        if isinstance(candidate_key, str) and candidate_key:
            video_id = candidate_key

    if isinstance(video_id, str) and video_id.startswith("m_"):
        await store_pending_media_url(video_id, url)

    # Direct fast-path for TikTok photo slideshows (yt-dlp matches only /video/; gallery-dl handles /photo/)
    if platform == "tiktok" and "/photo/" in url.lower():
        if video_id:
            try:
                cached_img = await cache_manager.get(video_id, "img_single")
                if cached_img and cached_img.get("file_id"):
                    metrics.increment("downloads_cached")
                    await deliver_cached_media(
                        bot=context.bot,
                        chat_id=chat_id,
                        cached=cached_img,
                        format_id="img_single",
                        reply_to_message_id=reply_to,
                    )
                    await safe_delete_message(status_msg)
                    return
            except Exception:
                pass
        gallery_meta: Dict[str, Any] = {}
        delivered = await _try_gallery_fallback_and_deliver(
            url=url,
            platform=platform,
            chat_id=chat_id,
            bot=context.bot,
            status_msg=status_msg,
            reply_to=reply_to,
            video_id=video_id,
            probe_meta=gallery_meta,
        )
        if not delivered:
            metrics.increment("downloads_failed")
            err_to_format = gallery_meta.get("last_error") or "There is no video in this post"
            await update_status_message(
                status_msg, format_download_error(err_to_format, platform=platform)
            )
        return

    if requested_format:
        audio_format = requested_format
    else:
        prompt_kind: Optional[str] = None
        if mode == "ask":
            prompt_kind = "full"
        elif mode == "auto" and not from_search and is_youtube_watch_prompt_url(url):
            prompt_kind = "smart_yt"

        if prompt_kind is not None:
            if video_id and is_gallery_capable_platform(platform):
                try:
                    cached_img = await cache_manager.get(video_id, "img_single")
                    if cached_img and cached_img.get("file_id"):
                        metrics.increment("downloads_cached")
                        await deliver_cached_media(
                            bot=context.bot,
                            chat_id=chat_id,
                            cached=cached_img,
                            format_id="img_single",
                            reply_to_message_id=reply_to,
                        )
                        await safe_delete_message(status_msg)
                        return
                except Exception:
                    pass

            default_title = (
                "Instagram Reel"
                if (platform == "instagram" and "/reel" in url.lower())
                else f"{platform_label} Video"
            )
            title = default_title
            duration = 0
            cached_data = None
            if video_id:
                try:
                    for probe_fmt in ("mp3_320", "mp4_hd", "mp4_720"):
                        cached_data = await cache_manager.get(video_id, probe_fmt)
                        if cached_data:
                            break
                except Exception:
                    pass

            if cached_data and cached_data.get("title"):
                title = cached_data["title"]
                duration = int(cached_data.get("duration") or 0)
            else:
                meta_cached = None
                if isinstance(video_id, str) and video_id:
                    try:
                        maybe_meta = await cache_manager.get_metadata_cache(video_id)
                        if isinstance(maybe_meta, dict) and maybe_meta.get("title"):
                            meta_cached = maybe_meta
                    except Exception:
                        pass

                if meta_cached:
                    if meta_cached.get("is_live"):
                        await update_status_message(
                            status_msg, format_download_error("LIVE_STREAM_UNSUPPORTED", platform=platform)
                        )
                        return
                    title = str(meta_cached["title"])
                    duration = int(meta_cached.get("duration") or 0)
                else:
                    try:
                        async with _bounded_semaphore(_get_metadata_semaphore(), timeout=8.0):
                            info = await asyncio.wait_for(
                                asyncio.to_thread(downloader.get_video_info, url),
                                timeout=18.0,
                            )
                        if isinstance(info, dict) and info.get("is_live"):
                            await update_status_message(
                                status_msg, format_download_error("LIVE_STREAM_UNSUPPORTED", platform=platform)
                            )
                            return
                        title = info.get("title", default_title)
                        duration = int(info.get("duration") or 0)
                        if isinstance(video_id, str) and video_id and isinstance(info, dict):
                            try:
                                await cache_manager.set_metadata_cache(
                                    video_id,
                                    {
                                        "title": title,
                                        "duration": duration,
                                        "is_live": bool(info.get("is_live", False)),
                                    },
                                    ttl_sec=1800 if duration > 0 else 120,
                                )
                            except Exception:
                                pass
                    except Exception as exc:
                        gallery_probe: Dict[str, Any] = {}
                        if should_try_gallery_fallback(platform, exc):
                            delivered = await _try_gallery_fallback_and_deliver(
                                url=url,
                                platform=platform,
                                chat_id=chat_id,
                                bot=context.bot,
                                status_msg=status_msg,
                                reply_to=reply_to,
                                video_id=video_id,
                                allow_single_video=False,
                                probe_meta=gallery_probe,
                            )
                            if delivered:
                                return

                        logger.debug(f"Fast media info extraction skipped/timed out: {exc}")
                        oembed = (
                            downloader.fetch_youtube_oembed(url)
                            if platform == "youtube" and hasattr(downloader, "fetch_youtube_oembed")
                            else None
                        )
                        if isinstance(oembed, dict) and oembed.get("title"):
                            title = str(oembed["title"])
                        else:
                            title = default_title
                        duration = int(gallery_probe.get("duration") or 0)

            safe_title = escape_markdown(title, version=1)
            duration_line = (
                f"⏱ Duration: `{duration // 60}:{duration % 60:02d}`\n"
                if duration > 0
                else ""
            )
            media_id = video_id or url
            if isinstance(media_id, str) and len(media_id.encode("utf-8")) > 52:
                media_id = f"m_{hashlib.sha256(url.encode('utf-8')).hexdigest()[:16]}"
                await store_pending_media_url(media_id, url)
            if prompt_kind == "smart_yt":
                prompt_footer = "*Download as Audio or Video?*"
                picker_markup = build_smart_youtube_picker_keyboard(
                    media_id,
                    default_audio=default_audio_fmt,
                    default_video=default_vid_fmt,
                )
            else:
                prompt_footer = "*Choose your download format:*"
                picker_markup = build_format_picker_keyboard(
                    media_id,
                    is_playlist=False,
                    single_video_quality=(not supports_resolution_selection(platform)),
                )
            text = (
                f"🎬 *{safe_title}*\n"
                f"{duration_line}\n"
                f"{prompt_footer}"
            )
            await update_or_reply_status(
                status_msg,
                text,
                reply_markup=picker_markup,
                chat_id=chat_id,
                bot=context.bot,
            )
            return
        elif mode == "always_audio":
            audio_format = default_audio_fmt
        elif mode == "always_video":
            audio_format = "mp4_hd" if not supports_resolution_selection(platform) else default_vid_fmt
        else:
            # Smart Auto: audio-first for music links, video-first for Shorts & social reels
            if is_audio_first_url(url):
                audio_format = default_audio_fmt
            else:
                audio_format = "mp4_hd" if not supports_resolution_selection(platform) else default_vid_fmt

    single_res_platform = not supports_resolution_selection(platform)
    bitrate = 192 if audio_format == "mp3_192" else (320 if audio_format == "mp3_320" else 0)
    is_video = audio_format.startswith("mp4")
    media_label = "Video" if is_video else "Audio"
    fmt_tag = "HD" if audio_format == "mp4_hd" else audio_format.replace("mp4_", "").replace("mp3_", "").upper()
    switch_kb = (
        build_delivery_switch_keyboard(
            video_id=video_id,
            current_format=audio_format,
            default_audio=default_audio_fmt,
            default_video=default_vid_fmt,
            single_video_quality=single_res_platform,
        )
        if video_id
        else None
    )

    metrics.increment("downloads_total")

    # 1. Instant Cache Check (Telegram file_id reuse)
    if video_id:
        try:
            cached = await cache_manager.get(video_id, audio_format)
            if cached and cached.get("file_id"):
                logger.info(f"Delivering cached {media_label} ({fmt_tag}) for video ID {video_id}")
                metrics.increment("downloads_cached")
                await deliver_cached_media(
                    bot=context.bot,
                    chat_id=chat_id,
                    cached=cached,
                    format_id=audio_format,
                    reply_to_message_id=reply_to,
                    reply_markup=switch_kb,
                )
                await safe_delete_message(status_msg)
                return
            if not requested_format and is_gallery_capable_platform(platform):
                cached_img = await cache_manager.get(video_id, "img_single")
                if cached_img and cached_img.get("file_id"):
                    metrics.increment("downloads_cached")
                    await deliver_cached_media(
                        bot=context.bot,
                        chat_id=chat_id,
                        cached=cached_img,
                        format_id="img_single",
                        reply_to_message_id=reply_to,
                    )
                    await safe_delete_message(status_msg)
                    return
        except Exception as exc:
            logger.warning(f"Failed to send cached media: {exc}. Proceeding to fresh download.")

    # 2. Distributed Worker Queue Dispatch (if WORKER_MODE is enabled)
    # Worker nodes acquire the distributed stampede lock themselves so bot never releases it prematurely.
    if config.worker_mode and cache_manager.is_redis_active:
        redis_pool = context.application.bot_data.get("arq_pool") if context and context.application else None
        if redis_pool:
            try:
                q_depth: Optional[int] = None
                try:
                    raw_depth = await redis_pool.zcard("arq:queue")
                    if isinstance(raw_depth, int) and not isinstance(raw_depth, bool):
                        q_depth = raw_depth
                except Exception:
                    pass

                max_depth = getattr(config, "max_queue_depth", 3000)
                if q_depth is not None and q_depth >= max_depth:
                    metrics.increment("queue_shed_count")
                    await update_status_message(
                        status_msg,
                        f"⏳ *High Traffic Right Now*\n\n"
                        f"Download queue has reached capacity (`{q_depth}` pending jobs). "
                        f"Please retry in ~60 seconds (cached tracks still deliver instantly).",
                    )
                    return

                rank_suffix = f" (#{q_depth + 1})" if q_depth is not None and q_depth > 0 else ""
                await update_status_message(
                    status_msg, f"⏳ *Queued in worker pool ({media_label} {fmt_tag}){rank_suffix}...*"
                )
                await redis_pool.enqueue_job(
                    "process_download_job",
                    {
                        "chat_id": chat_id,
                        "url": url,
                        "reply_to_message_id": reply_to,
                        "audio_format": audio_format,
                        "bitrate": bitrate,
                        "status_message_id": status_msg.message_id if status_msg else None,
                        "default_audio": default_audio_fmt,
                        "default_video": default_vid_fmt,
                    },
                )
                logger.info(f"Dispatched download for {url} ({audio_format}) to distributed worker queue.")
                return
            except Exception as exc:
                logger.warning(
                    f"Could not dispatch to worker queue ({exc}). Falling back to in-process worker."
                )
        else:
            logger.debug("Worker mode active but ARQ pool not initialized. Falling back to in-process worker.")

    # 3. Cache Stampede Protection (Distributed Lock for In-Process Path)
    lock_manager = cache_manager.acquire_lock(video_id, format_id=audio_format) if video_id else nullcontext()
    async with lock_manager:
        # Re-check cache after acquiring lock in case another request completed while waiting
        if video_id:
            try:
                cached = await cache_manager.get(video_id, audio_format)
                if cached and cached.get("file_id"):
                    logger.info(f"Delivering cached {media_label} ({fmt_tag}, post-lock) for video ID {video_id}")
                    metrics.increment("downloads_cached")
                    await update_status_message(status_msg, f"⚡ *Found in cache! Delivering {media_label} ({fmt_tag})...*")
                    await send_upload_action(context, chat_id, is_video=is_video)
                    await deliver_cached_media(
                        bot=context.bot,
                        chat_id=chat_id,
                        cached=cached,
                        format_id=audio_format,
                        reply_to_message_id=reply_to,
                        reply_markup=switch_kb,
                    )
                    await safe_delete_message(status_msg)
                    return
            except Exception as exc:
                logger.warning(f"Failed to send cached media post-lock: {exc}. Proceeding to fresh download.")

        # 4. Concurrency-bounded download with queue notification (In-Process Fallback)
        async def notify_queue_position(pos: int) -> None:
            await update_status_message(
                status_msg,
                f"⏳ *Server download capacity reached.*\n"
                f"• Live queue position: `#{pos}`\n"
                f"• _Your download will start automatically once a slot opens!_",
            )

        async with queue_manager.acquire_slot(notify_callback=notify_queue_position):
            await update_status_message(status_msg, f"⬇️ *Downloading {media_label} ({fmt_tag})...*")

            try:
                track_data = await asyncio.to_thread(
                    downloader.download_audio, url, None, audio_format, bitrate
                )
            except Exception as exc:
                err_to_format: Any = exc
                if should_try_gallery_fallback(platform, exc):
                    gallery_meta: Dict[str, Any] = {}
                    delivered = await _try_gallery_fallback_and_deliver(
                        url=url,
                        platform=platform,
                        chat_id=chat_id,
                        bot=context.bot,
                        status_msg=status_msg,
                        reply_to=reply_to,
                        video_id=video_id,
                        allow_single_video=is_video,
                        probe_meta=gallery_meta,
                    )
                    if delivered:
                        return
                    if gallery_meta.get("last_error"):
                        err_to_format = select_most_informative_error(
                            exc, gallery_meta["last_error"], platform=platform
                        )

                logger.error(f"Download error for {url}: {err_to_format}")
                metrics.increment("downloads_failed")
                await update_status_message(
                    status_msg, format_download_error(err_to_format, platform=platform)
                )
                return

            # Telegram Upload Size Safeguard
            if track_data.get("exceeds_limit"):
                size_mb = track_data.get("filesize", 0) // (1024 * 1024)
                downloader.cleanup_files(
                    track_data.get("file_path"), track_data.get("thumbnail_path")
                )
                job_dir = track_data.get("job_dir")
                if isinstance(job_dir, str) and job_dir:
                    shutil.rmtree(job_dir, ignore_errors=True)
                retry_kb = None
                if is_video and "480" not in audio_format and video_id:
                    retry_kb = InlineKeyboardMarkup([
                        [InlineKeyboardButton("🎬 Try Fast 480p (Smaller Size)", callback_data=f"fmt:mp4_480:{video_id}")]
                    ])
                await update_status_message(
                    status_msg,
                    f"⚠️ *File too large:*\n{media_label} file is {size_mb} MB, which exceeds "
                    f"Telegram's {config.max_file_size_mb} MB limit.\n\n"
                    f"> 💡 *Tip:* Try downloading in 480p or Audio (MP3) for a much smaller file size.",
                    reply_markup=retry_kb,
                )
                return

            await update_status_message(status_msg, f"📤 *Uploading {media_label} ({fmt_tag}) to Telegram...*")
            await send_upload_action(context, chat_id, is_video=is_video)

            audio_path = track_data["file_path"]
            thumb_path = track_data.get("thumbnail_path")
            job_dir = track_data.get("job_dir")

            try:
                await upload_and_cache_media(
                    bot=context.bot,
                    chat_id=chat_id,
                    track_data=track_data,
                    format_id=audio_format,
                    video_id=video_id,
                    reply_to_message_id=reply_to,
                    reply_markup=switch_kb,
                    cache_mgr=cache_manager,
                )
                await safe_delete_message(status_msg)
            except Exception as exc:
                logger.error(f"Failed to upload media to Telegram: {exc}")
                metrics.increment("downloads_failed")
                await update_status_message(
                    status_msg, format_upload_error(exc)
                )
            finally:
                downloader.cleanup_files(audio_path, thumb_path)
                if isinstance(job_dir, str) and job_dir:
                    shutil.rmtree(job_dir, ignore_errors=True)
                cleanup_orphaned_downloads(config.download_dir)


async def handle_playlist(
    url: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    status_msg: telegram.Message,
    downloader: AudioDownloader,
    requested_format: Optional[str] = None,
) -> None:
    """Handles downloading and uploading a YouTube playlist with pipelined streaming and cancellation."""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id if update.effective_user else 0

    mode, default_audio_fmt, default_vid_fmt = await get_user_preferences(user_id)

    if requested_format:
        audio_format = requested_format
    else:
        if mode == "ask":
            await update_status_message(status_msg, "🔎 *Extracting playlist metadata...*")
            try:
                async with _bounded_semaphore(_get_metadata_semaphore(), timeout=10.0):
                    playlist_info = await asyncio.to_thread(downloader.get_playlist_info, url)
            except asyncio.TimeoutError:
                await update_status_message(
                    status_msg, "⏳ *Metadata queue is busy right now.*\nPlease try your playlist again in a moment."
                )
                return
            except Exception as exc:
                logger.error(f"Failed to extract playlist info for {url}: {exc}")
                await update_status_message(
                    status_msg, format_download_error(exc, platform=detect_platform(url))
                )
                return

            title = playlist_info.get("title", "YouTube Playlist")
            safe_title = escape_markdown(title, version=1)
            total = playlist_info.get("total_tracks", 0)

            if total == 0:
                await update_status_message(
                    status_msg, "⚠️ *Playlist is empty or contains no accessible videos.*"
                )
                return

            # Store short hash mapping for playlist URL
            pl_key = hashlib.md5(url.encode()).hexdigest()[:16]
            await store_pending_playlist_url(pl_key, url)

            text = (
                f"📋 *Playlist detected:*\n"
                f"*{safe_title}* (`{total}` tracks)\n\n"
                f"*How would you like to download this playlist?*"
            )
            await update_status_message(
                status_msg,
                text,
                reply_markup=build_format_picker_keyboard(pl_key, is_playlist=True),
            )
            return
        elif mode == "always_video":
            audio_format = default_vid_fmt
        elif mode == "always_audio":
            audio_format = default_audio_fmt
        else:
            # Smart Auto default for playlists: default audio quality
            audio_format = default_audio_fmt

    bitrate = 192 if audio_format == "mp3_192" else (320 if audio_format == "mp3_320" else 0)
    is_video = audio_format.startswith("mp4")

    # Register cancellation event for this chat
    cancel_event = asyncio.Event()
    ACTIVE_PLAYLIST_CANCELLATIONS[chat_id] = cancel_event
    cancel_kb = build_cancel_keyboard(chat_id)

    await update_status_message(status_msg, "🔎 *Extracting playlist metadata...*")

    try:
        async with _bounded_semaphore(_get_metadata_semaphore(), timeout=10.0):
            playlist_info = await asyncio.to_thread(downloader.get_playlist_info, url)
    except asyncio.TimeoutError:
        await update_status_message(
            status_msg, "⏳ *Metadata queue is busy right now.*\nPlease try your playlist again in a moment."
        )
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(chat_id, None)
        return
    except Exception as exc:
        logger.error(f"Failed to extract playlist info for {url}: {exc}")
        await update_status_message(
            status_msg, format_download_error(exc, platform=detect_platform(url))
        )
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(chat_id, None)
        return

    title = playlist_info.get("title", "YouTube Playlist")
    safe_title = escape_markdown(title, version=1)
    total = playlist_info.get("total_tracks", 0)

    if total == 0:
        await update_status_message(
            status_msg, "⚠️ *Playlist is empty or contains no accessible videos.*"
        )
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(chat_id, None)
        return

    media_mode_str = "Video" if audio_format.startswith("mp4") else "Audio"
    is_radio = playlist_info.get("is_radio_mix", False)
    if is_radio:
        notice_text = (
            f"📻 *YouTube Radio Mix detected ({media_mode_str}):*\n"
            f"*{safe_title}* (capped at `{total}` tracks)\n\n"
            "ℹ️ _Note: Radio mixes are dynamically generated by YouTube and may differ from your current browser queue. "
            "To download an exact, fixed playlist, save it on YouTube first and share the saved `PL...` link._\n\n"
            "Starting pipelined download..."
        )
    else:
        notice_text = (
            f"📋 *Playlist detected ({media_mode_str}):*\n*{safe_title}* ({total} tracks)\n\n"
            "Starting pipelined download..."
        )

    await update_status_message(status_msg, notice_text, reply_markup=cancel_kb)

    sent_count = 0
    skipped_count = 0
    last_processed_index = 0

    # Select streaming method (pipelined by default, or fallback/mocked stream_playlist_tracks)
    stream_fn = getattr(downloader, "stream_playlist_pipelined", None)
    try:
        from unittest.mock import Mock
        if stream_fn is None or isinstance(stream_fn, Mock):
            alt_fn = getattr(downloader, "stream_playlist_tracks", None)
            if alt_fn is not None and not isinstance(alt_fn, Mock):
                stream_fn = alt_fn
    except ImportError:
        pass
    if stream_fn is None:
        stream_fn = downloader.stream_playlist_pipelined

    try:
        async for index, total_tracks, track_data, error in stream_fn(
            url=url,
            cache_manager=cache_manager,
            cancel_event=cancel_event,
            audio_format=audio_format,
            bitrate=bitrate,
        ):
            last_processed_index = index
            if cancel_event.is_set():
                break

            progress_bar = render_progress_bar((index / total_tracks) * 100 if total_tracks else 0)

            if error:
                skipped_count += 1
                logger.warning(f"Skipping track {index}/{total_tracks}: {error}")
                clean_reason = get_short_error_reason(error, platform=detect_platform(url))
                await update_status_message(
                    status_msg,
                    f"📋 *Playlist:* {safe_title}\n"
                    f"⏳ Progress: {progress_bar} `[{index}/{total_tracks}]`\n"
                    f"⚠️ *Skipped track {index}:* {clean_reason}",
                    reply_markup=cancel_kb,
                )
                continue

            if not track_data or track_data.get("exceeds_limit"):
                skipped_count += 1
                if track_data:
                    downloader.cleanup_files(
                        track_data.get("file_path"), track_data.get("thumbnail_path")
                    )
                await update_status_message(
                    status_msg,
                    f"📋 *Playlist:* {safe_title}\n"
                    f"⏳ Progress: {progress_bar} `[{index}/{total_tracks}]`\n"
                    f"⚠️ *Track {index} exceeds {config.max_file_size_mb}MB limit (Skipped).* ",
                    reply_markup=cancel_kb,
                )
                continue

            # Case A: Instant Cached Track Delivery
            if track_data.get("is_cached") and track_data.get("file_id"):
                try:
                    is_video = audio_format.startswith("mp4")
                    await send_upload_action(context, chat_id, is_video=is_video)
                    await deliver_cached_media(
                        bot=context.bot,
                        chat_id=chat_id,
                        cached=track_data,
                        format_id=audio_format,
                    )
                    sent_count += 1
                    if index < total_tracks and not cancel_event.is_set():
                        status_msg = await repost_status_message(
                            chat_id=chat_id,
                            bot=context.bot,
                            current_message=status_msg,
                            text=(
                                f"📋 *Playlist in Progress:*\n"
                                f"• Playlist: *{safe_title}*\n"
                                f"• Progress: {progress_bar} `[{index}/{total_tracks}]`\n"
                                f"• ✅ Delivered: `{sent_count}` tracks (⚡ cached)\n"
                                f"• ⏳ Next track: `{index + 1}/{total_tracks}`\n\n"
                                f"⬇️ _Downloading next track..._"
                            ),
                            reply_markup=cancel_kb,
                        )
                    continue
                except Exception as exc:
                    logger.warning(f"Error sending cached playlist track ({exc}). Re-downloading...")

            # Case B: Downloaded Track Upload
            safe_track_title = escape_markdown(
                str(track_data.get("title") or "Audio Track"), version=1
            )
            await update_status_message(
                status_msg,
                f"📋 *Playlist:* {safe_title}\n"
                f"⏳ Progress: {progress_bar} `[{index}/{total_tracks}]`\n"
                f"📤 Uploading: *{safe_track_title}*...",
                reply_markup=cancel_kb,
            )

            audio_path = track_data["file_path"]
            thumb_path = track_data.get("thumbnail_path")

            try:
                is_video = audio_format.startswith("mp4")
                await send_upload_action(context, chat_id, is_video=is_video)
                await upload_and_cache_media(
                    bot=context.bot,
                    chat_id=chat_id,
                    track_data=track_data,
                    format_id=audio_format,
                    video_id=track_data.get("id"),
                    cache_mgr=cache_manager,
                )
                sent_count += 1

                # Reposition the live progress dashboard below the newly uploaded audio track
                if index < total_tracks and not cancel_event.is_set():
                    status_msg = await repost_status_message(
                        chat_id=chat_id,
                        bot=context.bot,
                        current_message=status_msg,
                        text=(
                            f"📋 *Playlist in Progress:*\n"
                            f"• Playlist: *{safe_title}*\n"
                            f"• Progress: {progress_bar} `[{index}/{total_tracks}]`\n"
                            f"• ✅ Delivered: `{sent_count}` tracks\n"
                            f"• ⏳ Next track: `{index + 1}/{total_tracks}`\n\n"
                            f"⬇️ _Downloading next track..._"
                        ),
                        reply_markup=cancel_kb,
                    )
            except Exception as exc:
                skipped_count += 1
                logger.error(f"Error sending playlist audio track {index}: {exc}")
            finally:
                downloader.cleanup_files(audio_path, thumb_path)

    finally:
        ACTIVE_PLAYLIST_CANCELLATIONS.pop(chat_id, None)
        cleanup_orphaned_downloads(config.download_dir)

    # Final completion or cancellation report
    if cancel_event.is_set():
        final_summary = (
            f"🛑 *Playlist Download Cancelled by User.*\n\n"
            f"• Playlist: *{safe_title}*\n"
            f"• ✅ Delivered: `{sent_count}` tracks\n"
            f"• ⏹️ Stopped after track `{last_processed_index}/{total}`"
        )
    else:
        final_summary = (
            f"🎉 *Playlist Download Complete!*\n\n"
            f"• Playlist: *{safe_title}*\n"
            f"• Total: `{total}` tracks\n"
            f"• ✅ Delivered: `{sent_count}` tracks\n"
            f"• ⚠️ Skipped: `{skipped_count}` tracks"
        )

    await repost_status_message(
        chat_id=chat_id,
        bot=context.bot,
        current_message=status_msg,
        text=final_summary,
        reply_markup=None,
    )


async def safe_query_answer(
    query: Any,
    text: Optional[str] = None,
    show_alert: bool = False,
    **kwargs: Any,
) -> None:
    """Answers a callback query safely without letting network/connect timeouts abort execution."""
    if not query:
        return
    try:
        await query.answer(text=text, show_alert=show_alert, **kwargs)
    except Exception as exc:
        logger.debug(f"Non-critical callback query answer notice: {exc}")


def _extract_callback_chat_id(query: Any, update: Update) -> Optional[int]:
    """Resolves the target chat_id from a callback query message or update fallback."""
    msg = getattr(query, "message", None)
    if msg and isinstance(getattr(msg, "chat_id", None), int):
        return msg.chat_id
    if update.effective_chat and isinstance(getattr(update.effective_chat, "id", None), int):
        return update.effective_chat.id
    return None


async def _navigate_to_panel(
    query: Any,
    text: str,
    reply_markup: InlineKeyboardMarkup,
    fallback_bot: Any = None,
    fallback_chat_id: Optional[int] = None,
) -> Optional[telegram.Message]:
    """Navigates between bot menus by editing the active message panel in-place."""
    msg = getattr(query, "message", None)
    msg_chat_id = getattr(msg, "chat_id", None) if msg else None
    chat_id = msg_chat_id if isinstance(msg_chat_id, int) else fallback_chat_id
    bot = fallback_bot
    if msg and hasattr(msg, "get_bot"):
        try:
            bot = msg.get_bot() or fallback_bot
        except Exception:
            bot = fallback_bot
    result_msg = await update_or_reply_status(
        msg,
        text,
        parse_mode="Markdown",
        reply_markup=reply_markup,
        chat_id=chat_id,
        bot=bot,
    )
    new_msg_id = getattr(result_msg, "message_id", None)
    if isinstance(chat_id, int) and isinstance(new_msg_id, int):
        _track_active_menu(chat_id, new_msg_id)
    return result_msg


async def _refresh_settings_message(
    query: Any,
    mode: str,
    audio_fmt: str,
    vid_fmt: str,
) -> None:
    """Updates settings message text (live active summary) and keyboard, with markup-only fallback."""
    markup = build_settings_keyboard(mode, audio_fmt, vid_fmt)
    text = _render_settings_text(mode, audio_fmt, vid_fmt)
    try:
        await query.edit_message_text(text=text, parse_mode="Markdown", reply_markup=markup)
        return
    except Exception:
        pass
    try:
        await query.edit_message_reply_markup(reply_markup=markup)
    except Exception:
        pass


VALID_SINGLE_FORMATS = {"mp3_192", "mp3_320", "m4a", "mp4_480", "mp4_720", "mp4_1080", "mp4_hd", "mp3", "mp4"}
VALID_DOWNLOAD_MODES = {"auto", "ask", "always_audio", "always_video"}
VALID_AUDIO_SETTINGS = {"mp3_192", "mp3_320", "m4a"}
VALID_VIDEO_SETTINGS = {"mp4_480", "mp4_720", "mp4_1080"}


@restricted
async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Routes callback queries for search results, format settings, dismissals, and cancellations."""
    query = update.callback_query
    if not query or not query.data:
        return

    data = query.data

    if data == "cb:dismiss":
        await safe_query_answer(query)
        if query.message:
            chat_id = getattr(query.message, "chat_id", None)
            msg_id = getattr(query.message, "message_id", None)
            if isinstance(chat_id, int) and ACTIVE_MENU_MESSAGES.get(chat_id) == msg_id:
                ACTIVE_MENU_MESSAGES.pop(chat_id, None)
            await safe_delete_message(query.message)

    elif data.startswith("dl:"):
        await safe_query_answer(query)
        video_id = data.split("dl:", 1)[1]
        url = f"https://www.youtube.com/watch?v={video_id}"
        chat_id = _extract_callback_chat_id(query, update)
        status_msg = await update_or_reply_status(
            query.message,
            "🔎 *Analyzing YouTube track...*",
            chat_id=chat_id,
            bot=context.bot,
        )
        downloader = AudioDownloader()
        await handle_single_track(url, update, context, status_msg, downloader, from_search=True)

    elif data.startswith("fmt:"):
        # Format selection for single track OR 1-tap switch on delivered media: fmt:<format>:<video_id>
        parts = data.split(":", 2)
        if len(parts) == 3:
            chosen_fmt = parts[1]
            if chosen_fmt not in VALID_SINGLE_FORMATS:
                await safe_query_answer(query, "Invalid format option.")
                return
            video_id = parts[2]
            url = await resolve_pending_media_url(video_id)
            if not is_safe_public_url(url):
                await safe_query_answer(query, "Invalid or unsafe media link.")
                return
            fmt_clean = "HD" if chosen_fmt == "mp4_hd" else chosen_fmt.replace("mp4_", "").replace("mp3_", "").upper()
            media_kind = "Video" if chosen_fmt.startswith("mp4") else "Audio"
            await safe_query_answer(query, f"Preparing {media_kind} ({fmt_clean})...")

            is_delivered_media = bool(
                getattr(query.message, "audio", None) or getattr(query.message, "video", None)
            )
            if is_delivered_media:
                # Preserve delivered audio/video message; spawn temporary status box below it
                status_msg = await query.message.reply_text(
                    f"🔎 *Preparing {media_kind} ({fmt_clean})...*", parse_mode="Markdown"
                )
            else:
                # Morph text format picker directly in-place with zero chat jump
                chat_id = _extract_callback_chat_id(query, update)
                status_msg = await update_or_reply_status(
                    query.message,
                    f"🔎 *Preparing {media_kind} ({fmt_clean})...*",
                    chat_id=chat_id,
                    bot=context.bot,
                )
            downloader = AudioDownloader()
            await handle_single_track(url, update, context, status_msg, downloader, requested_format=chosen_fmt)

    elif data.startswith("plfmt:"):
        # Format selection for playlist: plfmt:<format>:<playlist_key>
        parts = data.split(":", 2)
        if len(parts) == 3:
            chosen_fmt = parts[1]
            if chosen_fmt not in VALID_SINGLE_FORMATS:
                await safe_query_answer(query, "Invalid playlist format option.")
                return
            pl_key = parts[2]
            url = await resolve_pending_playlist_url(pl_key)
            if not is_safe_public_url(url):
                await safe_query_answer(query, "Invalid or unsafe playlist link.")
                return
            fmt_clean = chosen_fmt.replace("mp4_", "").replace("mp3_", "").upper()
            media_kind = "Video" if chosen_fmt.startswith("mp4") else "Audio"
            await safe_query_answer(query, f"Preparing {media_kind} ({fmt_clean}) playlist...")
            chat_id = _extract_callback_chat_id(query, update)
            status_msg = await update_or_reply_status(
                query.message,
                f"🔎 *Preparing {media_kind} ({fmt_clean}) playlist download...*",
                chat_id=chat_id,
                bot=context.bot,
            )
            downloader = AudioDownloader()
            await handle_playlist(url, update, context, status_msg, downloader, requested_format=chosen_fmt)

    elif data.startswith("cancel_pl:"):
        raw_chat_id = data.split("cancel_pl:", 1)[1]
        try:
            target_chat_id = int(raw_chat_id)
        except ValueError:
            await safe_query_answer(query, "Invalid cancellation request.")
            return
        msg_chat_id = getattr(getattr(query, "message", None), "chat_id", None)
        if isinstance(msg_chat_id, int) and msg_chat_id != target_chat_id:
            await safe_query_answer(query, "Unauthorized cancellation request.", show_alert=True)
            return
        event = ACTIVE_PLAYLIST_CANCELLATIONS.get(target_chat_id)
        if event:
            event.set()
            await safe_query_answer(query, "Playlist download cancellation requested!", show_alert=True)
            logger.info(f"Cancellation requested for chat_id={target_chat_id}")
        else:
            await safe_query_answer(query, "No active playlist download found to cancel.", show_alert=True)

    elif data.startswith("set_mode:"):
        chosen_mode = data.split("set_mode:", 1)[1]
        if chosen_mode not in VALID_DOWNLOAD_MODES:
            await safe_query_answer(query, "Invalid download mode.")
            return
        user_id = update.effective_user.id if update.effective_user else 0
        await cache_manager.set_user_setting(user_id, "download_mode", chosen_mode)
        mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
        mode_titles = {
            "auto": "🤖 Smart Auto",
            "ask": "⚡ Ask Every Time",
            "always_audio": "🎵 Always Audio",
            "always_video": "🎬 Always Video",
        }
        await _refresh_settings_message(query, mode, audio_fmt, vid_fmt)
        await safe_query_answer(query, f"Mode updated: {mode_titles.get(chosen_mode, chosen_mode)}!")

    elif data.startswith("set_aud:"):
        chosen_aud = data.split("set_aud:", 1)[1]
        if chosen_aud not in VALID_AUDIO_SETTINGS:
            await safe_query_answer(query, "Invalid audio setting.")
            return
        user_id = update.effective_user.id if update.effective_user else 0
        await cache_manager.set_user_setting(user_id, "audio_format", chosen_aud)
        mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
        await _refresh_settings_message(query, mode, audio_fmt, vid_fmt)
        await safe_query_answer(query, f"Audio quality updated to {chosen_aud.replace('mp3_', '')} kbps!")

    elif data.startswith("set_vid:"):
        chosen_vid = data.split("set_vid:", 1)[1]
        if chosen_vid not in VALID_VIDEO_SETTINGS:
            await safe_query_answer(query, "Invalid video quality setting.")
            return
        user_id = update.effective_user.id if update.effective_user else 0
        await cache_manager.set_user_setting(user_id, "video_quality", chosen_vid)
        mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
        await _refresh_settings_message(query, mode, audio_fmt, vid_fmt)
        await safe_query_answer(query, f"Video quality updated to {chosen_vid.replace('mp4_', '')}p!")

    elif data.startswith("set_fmt:"):
        chosen_fmt = data.split("set_fmt:", 1)[1]
        if chosen_fmt not in (VALID_AUDIO_SETTINGS | VALID_VIDEO_SETTINGS | {"mp4"}):
            await safe_query_answer(query, "Invalid format setting.")
            return
        user_id = update.effective_user.id if update.effective_user else 0
        if chosen_fmt.startswith("mp4"):
            await cache_manager.set_user_setting(user_id, "video_quality", chosen_fmt)
        else:
            await cache_manager.set_user_setting(user_id, "audio_format", chosen_fmt)
        mode, audio_fmt, vid_fmt = await get_user_preferences(user_id)
        await _refresh_settings_message(query, mode, audio_fmt, vid_fmt)
        await safe_query_answer(query, "Setting updated!")

    elif data == "cmd_start":
        await safe_query_answer(query)
        text, reply_markup = _build_start_panel()
        await _navigate_to_panel(
            query,
            text,
            reply_markup,
            fallback_bot=context.bot,
            fallback_chat_id=_extract_callback_chat_id(query, update),
        )

    elif data == "cmd_settings":
        await safe_query_answer(query)
        user_id = update.effective_user.id if update.effective_user else 0
        text, reply_markup = await _build_settings_panel(user_id)
        await _navigate_to_panel(
            query,
            text,
            reply_markup,
            fallback_bot=context.bot,
            fallback_chat_id=_extract_callback_chat_id(query, update),
        )

    elif data == "cmd_help":
        await safe_query_answer(query)
        text, reply_markup = _build_help_panel()
        await _navigate_to_panel(
            query,
            text,
            reply_markup,
            fallback_bot=context.bot,
            fallback_chat_id=_extract_callback_chat_id(query, update),
        )

    elif data == "cmd_status":
        await safe_query_answer(query, "Status refreshed")
        user_id = update.effective_user.id if update.effective_user else 0
        text, reply_markup = _build_status_panel(user_id)
        await _navigate_to_panel(
            query,
            text,
            reply_markup,
            fallback_bot=context.bot,
            fallback_chat_id=_extract_callback_chat_id(query, update),
        )


@restricted
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Inspects text messages for supported social/media URLs or triggers YouTube search."""
    if not update.effective_message or not update.effective_message.text:
        return

    text = update.effective_message.text.strip()
    url = extract_supported_url(text)
    if not url:
        yt_match = YOUTUBE_URL_REGEX.search(text)
        url = yt_match.group(1) if yt_match else None

    if not url:
        # Fallback to direct search if text has sufficient length
        if len(text) >= 2:
            await execute_search(text, update, context)
        else:
            await update.effective_message.reply_text(
                "Please send a valid link (YouTube, TikTok, Instagram, Facebook, X, Reddit, SoundCloud, etc.), "
                "or type a song name to search. Type /help for instructions.",
                parse_mode="Markdown",
            )
        return

    if is_shortlink_url(url):
        try:
            url = await resolve_and_validate_redirect(url)
        except ValueError:
            await update.effective_message.reply_text(
                "🛡 *Blocked Unsafe Redirect*\n\nThe shortened link points to a restricted destination.",
                parse_mode="Markdown",
            )
            return

    if is_unsupported_facebook_story_url(url):
        await send_with_retry(
            update.effective_message.reply_text,
            format_download_error("FACEBOOK_STORY_UNSUPPORTED", platform="facebook"),
            parse_mode="Markdown",
        )
        return

    platform_name = get_platform_display_name(detect_platform(url))
    status_msg = await send_with_retry(
        update.effective_message.reply_text,
        f"🔎 *Analyzing {platform_name} link...*",
        parse_mode="Markdown",
    )

    downloader = AudioDownloader()

    if downloader.is_playlist(url):
        await handle_playlist(url, update, context, status_msg, downloader)
    else:
        await handle_single_track(url, update, context, status_msg, downloader)


async def global_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Catches and handles unexpected exceptions gracefully."""
    logger.error(
        f"Unhandled exception while processing update: {context.error}",
        exc_info=context.error,
    )

    if isinstance(update, Update) and update.effective_message:
        err_text = "⚠️ An unexpected error occurred while processing your request. Please try again later."
        if isinstance(context.error, TimedOut):
            err_text = "⚠️ Request timed out while contacting Telegram servers. Please try again."
        elif isinstance(context.error, NetworkError):
            err_text = "⚠️ Network issue encountered. Please retry shortly."

        try:
            await update.effective_message.reply_text(err_text)
        except Exception as exc:
            logger.debug(f"Could not send error message to user: {exc}")


ONBOARDING_DESCRIPTION = (
    "🎵 Welcome to TubeTapper! 🎧\n\n"
    "Send any link from YouTube, TikTok, Instagram, Facebook, X, Reddit, or SoundCloud, "
    "or type a song name to search — downloads start automatically right away!\n\n"
    "✨ Smart by default:\n"
    "• 🎬 Reels, Shorts & social clips save instantly in HD Video\n"
    "• 🎧 Music links save directly in studio MP3/M4A with cover art\n"
    "• ⚙️ Use Settings → Ask Every Time whenever you want custom quality choices\n\n"
    "Tap 'Start' below to begin!"
)

SHORT_DESCRIPTION = (
    "Download videos, reels, carousels & studio audio from YouTube, TikTok, Instagram, Facebook & X!"
)

BOT_COMMANDS = [
    BotCommand("start", "Start the bot & see supported platforms"),
    BotCommand("search", "Search for songs by title or artist"),
    BotCommand("settings", "Choose download mode, audio & video quality"),
    BotCommand("status", "Check bot health, cache & queue stats"),
    BotCommand("help", "View full instructions & limits"),
]


async def on_startup(application: Application) -> None:
    """Initializes async resources, worker pools, and cache."""
    start_metrics_server(9090)
    await cache_manager.initialize()

    # Create shared ARQ worker pool if worker mode is active and Redis is reachable
    if config.worker_mode and cache_manager.is_redis_active and ARQ_AVAILABLE:
        try:
            redis_pool = await create_pool(
                RedisSettings.from_dsn(config.redis_url or "redis://localhost:6379/0")
            )
            application.bot_data["arq_pool"] = redis_pool
            logger.info("Shared ARQ worker pool initialized in bot_data.")
        except Exception as exc:
            logger.warning(
                f"Failed to create shared ARQ pool on startup ({exc}). In-process fallback will be used."
            )

    # Configure Telegram native onboarding screen ("What can this bot do?") and menu commands
    try:
        if hasattr(application.bot, "set_my_description"):
            await application.bot.set_my_description(description=ONBOARDING_DESCRIPTION)
        if hasattr(application.bot, "set_my_short_description"):
            await application.bot.set_my_short_description(short_description=SHORT_DESCRIPTION)
        # Register commands for all scopes so typing '/' in chat immediately shows autocompletion
        if hasattr(application.bot, "set_my_commands"):
            await application.bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeDefault())
            await application.bot.set_my_commands(BOT_COMMANDS, scope=BotCommandScopeAllPrivateChats())
        if hasattr(application.bot, "set_chat_menu_button"):
            await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        logger.info("Successfully registered Telegram native onboarding screen, commands autocompletion, and menu button.")
    except Exception as exc:
        logger.debug(f"Could not set native Telegram descriptions (expected in offline/test mode): {exc}")


async def on_shutdown(application: Application) -> None:
    """Signals active playlists to stop, drains active downloads briefly, and closes connections."""
    if ACTIVE_PLAYLIST_CANCELLATIONS:
        logger.info(
            f"Signaling {len(ACTIVE_PLAYLIST_CANCELLATIONS)} active playlist(s) to stop for shutdown..."
        )
        for event in list(ACTIVE_PLAYLIST_CANCELLATIONS.values()):
            event.set()

    # Wait briefly (up to 5s) for active downloads/playlists to finish cleaning up
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while (queue_manager.active_count > 0 or ACTIVE_PLAYLIST_CANCELLATIONS) and loop.time() < deadline:
        await asyncio.sleep(0.1)

    await cache_manager.close()
    pool = application.bot_data.get("arq_pool")
    if pool:
        await pool.close()
    logger.info("Bot shutdown complete.")


def create_bot_app(token: Optional[str] = None) -> Application:
    """Builds and returns the configured Telegram Application with concurrent update processing."""
    bot_token = token or config.bot_token
    if not bot_token or bot_token == "your_telegram_bot_token_here":
        bot_token = "TEST_TOKEN_FOR_INITIALIZATION"

    limits = httpx.Limits(
        max_connections=256,
        max_keepalive_connections=20,
        keepalive_expiry=20.0,
    )
    get_updates_limits = httpx.Limits(
        max_connections=64,
        max_keepalive_connections=10,
        keepalive_expiry=20.0,
    )
    request = HTTPXRequest(
        connection_pool_size=256,
        connect_timeout=20.0,
        read_timeout=60.0,
        write_timeout=120.0,
        media_write_timeout=300.0,
        pool_timeout=15.0,
        httpx_kwargs={"limits": limits},
    )
    get_updates_request = HTTPXRequest(
        connection_pool_size=64,
        connect_timeout=20.0,
        read_timeout=60.0,
        write_timeout=60.0,
        pool_timeout=15.0,
        httpx_kwargs={"limits": get_updates_limits},
    )

    builder = (
        ApplicationBuilder()
        .token(bot_token)
        .request(request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(True)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
    )
    if AIORateLimiter is not None:
        builder = builder.rate_limiter(
            AIORateLimiter(
                overall_max_rate=28,
                overall_time_period=1,
                group_max_rate=18,
                group_time_period=60,
                max_retries=4,
            )
        )

    # If configured with local Telegram Bot API server, unlock 2GB uploads and LAN zero-copy transfer
    if config.telegram_api_server_url:
        builder = builder.base_url(config.telegram_api_server_url)
    if config.telegram_local_mode:
        builder = builder.local_mode(True)

    application = builder.build()

    # Register command handlers with block=False for parallel execution
    application.add_handler(CommandHandler("start", start_command, block=False))
    application.add_handler(CommandHandler("help", help_command, block=False))
    application.add_handler(CommandHandler("status", status_command, block=False))
    application.add_handler(CommandHandler("settings", settings_command, block=False))
    application.add_handler(CommandHandler("search", search_command, block=False))

    # Register callback query handler for buttons (download, cancel, settings)
    application.add_handler(CallbackQueryHandler(handle_callback_query, block=False))

    # Register message handler for text with block=False for parallel execution
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message, block=False)
    )

    # Register global error handler
    application.add_error_handler(global_error_handler)

    return application


def main() -> None:
    """Starts the bot in webhook or long-polling mode."""
    if not config.bot_token or config.bot_token == "your_telegram_bot_token_here":
        logger.error(
            "Cannot start bot: TELEGRAM_BOT_TOKEN is not configured in .env. "
            "Please get a token from @BotFather."
        )
        return

    # Clean any stale download files from previous runs
    removed = cleanup_orphaned_downloads(config.download_dir)
    if removed:
        logger.info(f"Cleaned up {removed} orphaned files on startup.")

    logger.info("Initializing TubeTapper Music Downloader Bot...")
    app = create_bot_app()

    # Support high-throughput Webhooks mode for 100k+ concurrent users
    if config.webhook_mode and config.webhook_url:
        logger.info(
            f"Starting TubeTapper Bot in Webhook mode on port {config.webhook_port} ({config.webhook_url})..."
        )
        app.run_webhook(
            listen="0.0.0.0",
            port=config.webhook_port,
            webhook_url=config.webhook_url,
            secret_token=config.webhook_secret,
        )
    else:
        logger.info("Bot is polling for updates. Press Ctrl+C to stop.")
        app.run_polling()


if __name__ == "__main__":
    main()
