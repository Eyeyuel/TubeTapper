"""Distributed asynchronous worker node for processing YouTube downloads and audio transcoding."""

import asyncio
from contextlib import nullcontext
from typing import Any, Dict, Optional

import telegram

from config import config
from downloader import AudioDownloader, format_download_error
from helpers.cache import cache_manager
from helpers.cleanup import cleanup_orphaned_downloads
from helpers.delivery import (
    build_delivery_switch_keyboard,
    deliver_cached_media,
    send_upload_action_safe,
    upload_and_cache_media,
)
from helpers.logger import setup_logger
from helpers.metrics import metrics

logger = setup_logger("worker")

PERMANENT_ERROR_KEYWORDS = (
    "private video",
    "this video has been removed",
    "video unavailable",
    "deleted by the uploader",
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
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
    is_video = audio_format.startswith("mp4")
    media_label = "Video" if is_video else "Audio"
    fmt_tag = audio_format.replace("mp4_", "").replace("mp3_", "").upper()

    metrics.increment("downloads_total")

    # 1. Fast pre-lock cache check
    video_id = downloader.extract_video_id(url)
    switch_kb = (
        build_delivery_switch_keyboard(
            video_id=video_id,
            current_format=audio_format,
            default_audio=default_audio,
            default_video=default_video,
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

    # 2. Distributed Stampede Lock (ensures only 1 worker downloads a viral track concurrently)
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

        # 3. Download media track
        logger.info(f"[Worker] Downloading {url} (attempt {job_try}/{max_tries}) for chat {chat_id}...")
        await _edit_status_safe(
            bot, chat_id, status_msg_id, f"⬇️ *Downloading {media_label} ({fmt_tag})...*"
        )
        try:
            track_data = await asyncio.to_thread(
                downloader.download_audio, url, None, audio_format, bitrate
            )
        except Exception as exc:
            logger.error(f"[Worker] Download failed for {url} (try {job_try}/{max_tries}): {exc}")
            if _is_permanent_download_error(exc) or job_try >= max_tries:
                metrics.increment("downloads_failed")
                await _edit_status_safe(bot, chat_id, status_msg_id, format_download_error(exc))
                return {"status": "error", "error": str(exc)}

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
                    bot, chat_id, status_msg_id, f"❌ *Upload failed:*\n`{str(exc)[:150]}`"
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
            if chat_id and status_msg_id and bot:
                await _edit_status_safe(bot, chat_id, status_msg_id, format_download_error(exc))


# ARQ Worker Settings
try:
    from arq.connections import RedisSettings

    class WorkerSettings:
        functions = [process_download_job]
        on_startup = startup
        on_shutdown = shutdown
        on_job_error = on_job_error
        redis_settings = RedisSettings.from_dsn(config.redis_url or "redis://localhost:6379/0")
        max_jobs = config.max_concurrent_downloads
        job_timeout = 900
        keep_result = 60
        retry_jobs = True
        max_tries = 2
except ImportError:
    WorkerSettings = None
