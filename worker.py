"""Distributed asynchronous worker node for processing YouTube downloads and audio transcoding."""

import asyncio
import os
import shutil
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, Optional

import telegram

from config import config
from downloader import (
    AudioDownloader,
    format_download_error,
    format_upload_error,
    select_most_informative_error,
)
from helpers.antibot import (
    domain_guard,
    is_bot_or_rate_limit_error,
    resolve_cookies_for_platform,
)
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
from helpers.metrics import metrics
from helpers.platforms import detect_platform, is_gallery_capable_platform, supports_resolution_selection
from helpers.proxy_manager import proxy_manager
from helpers.telegram_retry import trigger_global_flood_freeze

try:
    from arq import Retry as ArqRetry
except ImportError:
    ArqRetry = None

logger = setup_logger("worker")

PERMANENT_ERROR_KEYWORDS = (
    "live_stream_unsupported",
    "facebook_story_unsupported",
    "this live event will begin",
    "private video",
    "this video has been removed",
    "video unavailable",
    "deleted by the uploader",
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
    "only available for registered users",
    "only available to registered users",
    "registered users who follow",
    "quarantined subreddit",
    "private subreddit",
    "join this channel",
    "members-only",
    "payment required",
    "not available in your country",
    "available in your country",
    "copyright grounds",
    "blocked in your country",
    "requested format is not available",
    "no video formats found",
)


def get_worker_bot() -> telegram.Bot:
    """Instantiates a Telegram Bot client configured with local server and local mode if enabled."""
    from telegram.request import HTTPXRequest

    request = HTTPXRequest(
        connection_pool_size=128,
        connect_timeout=20.0,
        read_timeout=60.0,
        write_timeout=120.0,
        media_write_timeout=300.0,
        pool_timeout=15.0,
    )
    kwargs = {"request": request}
    if config.telegram_api_server_url:
        kwargs["base_url"] = config.telegram_api_server_url
    if config.telegram_local_mode:
        kwargs["local_mode"] = True
    return telegram.Bot(token=config.bot_token, **kwargs)


def _is_permanent_download_error(exc: Exception) -> bool:
    """Returns True if an exception represents a non-retryable YouTube error."""
    err = str(exc).lower()
    return any(keyword in err for keyword in PERMANENT_ERROR_KEYWORDS)


async def _edit_status_safe(
    bot: Any,
    chat_id: int,
    status_msg_id: Optional[int],
    text: str,
) -> None:
    """Safely updates a queued user's status message, ignoring missing/unmodified errors."""
    if not status_msg_id or not bot:
        return
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=status_msg_id,
            text=text,
            parse_mode="Markdown",
        )
    except telegram.error.RetryAfter as exc:
        retry_val = getattr(exc, "retry_after", 5)
        delay = retry_val.total_seconds() if hasattr(retry_val, "total_seconds") else float(retry_val)
        trigger_global_flood_freeze(delay + 0.5)
    except Exception as exc:
        if "can't parse entities" in str(exc).lower():
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg_id,
                    text=text,
                )
            except Exception:
                pass


async def _delete_status_safe(
    bot: Any,
    chat_id: int,
    status_msg_id: Optional[int],
) -> None:
    """Safely deletes a worker status message without raising on already-deleted messages."""
    if not status_msg_id or not bot:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=status_msg_id)
    except Exception:
        pass


async def _deliver_cached_and_cleanup(
    bot: Any,
    chat_id: int,
    cached: Dict[str, Any],
    audio_format: str,
    reply_to: Optional[int],
    status_msg_id: Optional[int],
    video_id: str,
    reply_markup: Optional[telegram.InlineKeyboardMarkup] = None,
) -> Dict[str, Any]:
    """Delivers cached media from Telegram file_id, records metrics, and deletes status notice."""
    is_video = audio_format.startswith("mp4")
    await send_upload_action_safe(bot, chat_id, is_video=is_video)
    await deliver_cached_media(
        bot=bot,
        chat_id=chat_id,
        cached=cached,
        format_id=audio_format,
        reply_to_message_id=reply_to,
        reply_markup=reply_markup,
    )
    metrics.increment("downloads_cached")
    await _delete_status_safe(bot, chat_id, status_msg_id)
    return {"status": "cached", "video_id": video_id}


async def process_download_job(ctx: Dict[str, Any], job_data: Dict[str, Any]) -> Dict[str, Any]:
    """Processes a background download with distributed stampede locking and retry-aware error UX."""
    chat_id = job_data["chat_id"]
    url = job_data["url"]
    reply_to = job_data.get("reply_to_message_id")
    audio_format = job_data.get("audio_format", "mp3")
    bitrate = job_data.get("bitrate", 192)
    status_msg_id = job_data.get("status_message_id")
    default_audio = job_data.get("default_audio", "mp3_320")
    default_video = job_data.get("default_video", "mp4_720")

    job_try = int(ctx.get("job_try", 1))
    max_tries = getattr(WorkerSettings, "max_tries", 2) if WorkerSettings else 2

    downloader = AudioDownloader()
    bot = ctx.get("bot") or get_worker_bot()
    platform = detect_platform(url)
    single_res_platform = not supports_resolution_selection(platform)
    is_video = audio_format.startswith("mp4")
    media_label = "Video" if is_video else "Audio"
    fmt_tag = "HD" if audio_format == "mp4_hd" else audio_format.replace("mp4_", "").replace("mp3_", "").upper()

    metrics.increment("downloads_total")

    # 1. Fast pre-lock cache check (supports both YouTube IDs and canonical social URL hashes)
    video_id = downloader.extract_video_id(url)
    if not video_id and hasattr(downloader, "get_media_cache_key"):
        video_id = downloader.get_media_cache_key(url)
    switch_kb = (
        build_delivery_switch_keyboard(
            video_id=video_id,
            current_format=audio_format,
            default_audio=default_audio,
            default_video=default_video,
            single_video_quality=single_res_platform,
        )
        if video_id
        else None
    )
    if video_id:
        cached = await cache_manager.get(video_id, audio_format)
        if cached and cached.get("file_id"):
            logger.info(f"[Worker] Instant cache delivery for {video_id} to chat {chat_id}")
            return await _deliver_cached_and_cleanup(
                bot, chat_id, cached, audio_format, reply_to, status_msg_id, video_id, reply_markup=switch_kb
            )
        if is_gallery_capable_platform(platform):
            cached_img = await cache_manager.get(video_id, "img_single")
            if cached_img and cached_img.get("file_id"):
                return await _deliver_cached_and_cleanup(
                    bot, chat_id, cached_img, "img_single", reply_to, status_msg_id, video_id
                )

    # 2. Distributed Stampede Lock (ensures only 1 worker downloads a viral item concurrently)
    lock_manager = (
        cache_manager.acquire_lock(video_id, format_id=audio_format)
        if video_id
        else nullcontext()
    )
    async with lock_manager:
        # Re-check cache after acquiring lock in case an earlier worker just finished
        if video_id:
            cached = await cache_manager.get(video_id, audio_format)
            if cached and cached.get("file_id"):
                logger.info(
                    f"[Worker] Post-lock cache delivery for {video_id} ({audio_format}) to chat {chat_id}"
                )
                return await _deliver_cached_and_cleanup(
                    bot, chat_id, cached, audio_format, reply_to, status_msg_id, video_id, reply_markup=switch_kb
                )

        # 3. Non-blocking distributed cooldown check before spawning downloader
        if not proxy_manager.is_active and job_try < max_tries:
            cooldown_rem = await domain_guard.get_distributed_cooldown(platform, cache_manager)
            if cooldown_rem > 0 and ArqRetry is not None:
                defer_sec = max(5, min(int(cooldown_rem), 60))
                await _edit_status_safe(
                    bot,
                    chat_id,
                    status_msg_id,
                    f"⏳ *Platform cooling down — retrying automatically in ~{defer_sec}s...*",
                )
                raise ArqRetry(defer=defer_sec)

        # 4. Download media track (with gallery-dl fallback for social photo posts/carousels)
        logger.info(f"[Worker] Downloading {url} (attempt {job_try}/{max_tries}) for chat {chat_id}...")
        await _edit_status_safe(
            bot, chat_id, status_msg_id, f"⬇️ *Downloading {media_label} ({fmt_tag})...*"
        )
        try:
            track_data = await asyncio.to_thread(
                downloader.download_audio, url, None, audio_format, bitrate
            )
            await domain_guard.clear_distributed_cooldown(platform, cache_manager)
        except Exception as exc:
            err_to_format: Any = exc
            if should_try_gallery_fallback(platform, exc):
                gallery_dir = Path(config.download_dir) / f"gallery_{os.getpid()}_{chat_id}"
                try:
                    await _edit_status_safe(
                        bot, chat_id, status_msg_id, "🖼️ *Extracting photo carousel...*"
                    )
                    gallery_res = await extract_gallery_or_carousel(
                        url=url,
                        output_dir=gallery_dir,
                        cookies_file=resolve_cookies_for_platform(platform, config),
                        proxy=proxy_manager.get_proxy() or config.youtube_proxy,
                        max_items=20,
                        max_file_size_mb=config.max_file_size_mb,
                        primary_fn=download_gallery_media,
                    )
                    g_paths = gallery_res.get("media_paths") or []
                    g_images = gallery_res.get("images") or []
                    g_videos = gallery_res.get("videos") or []
                    if not is_video and len(g_paths) == 1 and len(g_videos) == 1 and not g_images:
                        raise RuntimeError("Single video cannot be delivered as unrequested audio")
                    await deliver_gallery_files(
                        bot=bot,
                        chat_id=chat_id,
                        media_paths=g_paths,
                        reply_to_message_id=reply_to,
                        video_id=video_id,
                        cache_mgr=cache_manager,
                    )
                    await _delete_status_safe(bot, chat_id, status_msg_id)
                    return {"status": "success", "gallery_count": len(g_paths)}
                except Exception as gallery_exc:
                    logger.warning(f"[Worker] Gallery fallback also failed for {url}: {gallery_exc}")
                    if str(gallery_exc) != "Single video cannot be delivered as unrequested audio":
                        err_to_format = select_most_informative_error(
                            exc, gallery_exc, platform=platform
                        )
                finally:
                    shutil.rmtree(gallery_dir, ignore_errors=True)

            logger.error(f"[Worker] Download failed for {url} (try {job_try}/{max_tries}): {err_to_format}")
            if _is_permanent_download_error(err_to_format) or job_try >= max_tries:
                metrics.increment("downloads_failed")
                await _edit_status_safe(
                    bot, chat_id, status_msg_id, format_download_error(err_to_format, platform=platform)
                )
                return {"status": "error", "error": str(err_to_format)}

            if is_bot_or_rate_limit_error(err_to_format):
                cooldown = domain_guard.record_block(platform)
                await domain_guard.set_distributed_cooldown(platform, cooldown, cache_manager)
                if ArqRetry is not None:
                    defer_sec = max(5, min(int(cooldown), 60))
                    await _edit_status_safe(
                        bot,
                        chat_id,
                        status_msg_id,
                        f"🔄 *Platform rate-limited — deferring retry cleanly (~{defer_sec}s)...*",
                    )
                    raise ArqRetry(defer=defer_sec)

            await _edit_status_safe(
                bot,
                chat_id,
                status_msg_id,
                "🔄 *Temporary issue encountered — retrying automatically...*",
            )
            raise

        # Safeguard file size limit
        if track_data.get("exceeds_limit"):
            size_mb = track_data.get("filesize", 0) // (1024 * 1024)
            downloader.cleanup_files(track_data.get("file_path"), track_data.get("thumbnail_path"))
            job_dir = track_data.get("job_dir")
            if isinstance(job_dir, str) and job_dir:
                shutil.rmtree(job_dir, ignore_errors=True)
            await _edit_status_safe(
                bot,
                chat_id,
                status_msg_id,
                f"⚠️ *File too large:* {media_label} file is {size_mb} MB, exceeding maximum bot limits.",
            )
            return {"status": "too_large", "filesize": size_mb}

        # 4. Upload to Telegram & Cache file_id
        audio_path = track_data["file_path"]
        thumb_path = track_data.get("thumbnail_path")
        job_dir = track_data.get("job_dir")

        try:
            await send_upload_action_safe(bot, chat_id, is_video=is_video)
            await upload_and_cache_media(
                bot=bot,
                chat_id=chat_id,
                track_data=track_data,
                format_id=audio_format,
                video_id=video_id,
                reply_to_message_id=reply_to,
                reply_markup=switch_kb,
                cache_mgr=cache_manager,
            )
            await _delete_status_safe(bot, chat_id, status_msg_id)
            logger.info(f"[Worker] Successfully delivered {track_data.get('title')} to chat {chat_id}")
            return {"status": "success", "title": track_data.get("title")}
        except Exception as exc:
            logger.error(f"[Worker] Upload failed for {url} (try {job_try}/{max_tries}): {exc}")
            if job_try >= max_tries:
                metrics.increment("downloads_failed")
                await _edit_status_safe(
                    bot, chat_id, status_msg_id, format_upload_error(exc)
                )
                return {"status": "upload_error", "error": str(exc)}

            await _edit_status_safe(
                bot,
                chat_id,
                status_msg_id,
                "🔄 *Upload interrupted — retrying automatically...*",
            )
            raise
        finally:
            downloader.cleanup_files(audio_path, thumb_path)
            if isinstance(job_dir, str) and job_dir:
                shutil.rmtree(job_dir, ignore_errors=True)
            cleanup_orphaned_downloads(config.download_dir)


async def startup(ctx: Dict[str, Any]) -> None:
    """Initializes async resources for the worker process."""
    await cache_manager.initialize()
    ctx["bot"] = get_worker_bot()
    logger.info("Worker node initialized and ready to consume jobs from Redis queue.")


async def shutdown(ctx: Dict[str, Any]) -> None:
    """Cleans up worker connections on shutdown."""
    await cache_manager.close()
    logger.info("Worker node shutdown cleanly.")


async def on_job_error(ctx: Dict[str, Any], job_name: str, args: tuple, kwargs: dict, exc: Exception) -> None:
    """Logs failed jobs, increments error metrics, and notifies user if retries are exhausted."""
    logger.error(f"[Worker] Job '{job_name}' failed. Args: {args}, Kwargs: {kwargs}, Error: {exc}")
    metrics.increment("worker_jobs_failed")

    job_try = int(ctx.get("job_try", 1))
    max_tries = getattr(WorkerSettings, "max_tries", 2) if WorkerSettings else 2
    if job_try >= max_tries:
        job_data = args[0] if args and isinstance(args[0], dict) else kwargs.get("job_data")
        if isinstance(job_data, dict):
            chat_id = job_data.get("chat_id")
            status_msg_id = job_data.get("status_message_id")
            bot = ctx.get("bot")
            err_platform = detect_platform(job_data.get("url", ""))
            if chat_id and status_msg_id and bot:
                await _edit_status_safe(
                    bot, chat_id, status_msg_id, format_download_error(exc, platform=err_platform)
                )


# ARQ Worker Settings
try:
    from arq.connections import RedisSettings

    class WorkerSettings:
        functions = [process_download_job]
        on_startup = startup
        on_shutdown = shutdown
        on_job_error = on_job_error
        redis_settings = RedisSettings.from_dsn(config.redis_url or "redis://localhost:6379/0")
        max_jobs = getattr(config, "worker_max_jobs", config.max_concurrent_downloads)
        job_timeout = 900
        keep_result = 60
        retry_jobs = True
        max_tries = 2
except ImportError:
    WorkerSettings = None
