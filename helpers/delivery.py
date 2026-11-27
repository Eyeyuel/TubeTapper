"""Shared Telegram media delivery and caching helpers for bot and worker nodes."""

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import telegram
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo
from telegram.constants import ChatAction

from helpers.cache import cache_manager as default_cache_manager
from helpers.logger import setup_logger
from helpers.telegram_retry import send_with_retry

logger = setup_logger("delivery")


def build_delivery_switch_keyboard(
    video_id: str,
    current_format: str,
    default_audio: str = "mp3_320",
    default_video: str = "mp4_720",
    single_video_quality: bool = False,
) -> Optional[InlineKeyboardMarkup]:
    """Builds a 1-tap quick switch button attached to delivered single-track media."""
    if not video_id:
        return None
    if current_format.startswith("mp4"):
        if default_audio == "mp3_320":
            aud_label = "🎧 Extract MP3 (320k)"
        elif default_audio == "mp3_192":
            aud_label = "🎵 Extract MP3 (192k)"
        elif default_audio == "m4a":
            aud_label = "⚡ Extract M4A"
        else:
            aud_label = f"🎵 Extract Audio ({default_audio})"
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(aud_label, callback_data=f"fmt:{default_audio}:{video_id}", style="primary")]
        ])

    if single_video_quality or default_video == "mp4_hd":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 Get Video (Original HD)", callback_data=f"fmt:mp4_hd:{video_id}", style="primary")]
        ])

    vid_label = (
        "🎬 Get Video (720p HD)"
        if default_video == "mp4_720"
        else f"🎬 Get Video ({default_video.replace('mp4_', '')}p)"
    )
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(vid_label, callback_data=f"fmt:{default_video}:{video_id}", style="primary")]
    ])


async def send_upload_action_safe(
    bot: Any,
    chat_id: int,
    is_video: bool = False,
) -> None:
    """Sends native Telegram chat action ('uploading video/audio...') without raising on errors."""
    try:
        action = ChatAction.UPLOAD_VIDEO if is_video else ChatAction.UPLOAD_VOICE
        action_coro = bot.send_chat_action(chat_id=chat_id, action=action)
        if asyncio.iscoroutine(action_coro):
            await action_coro
    except Exception as exc:
        logger.debug(f"send_chat_action notice error (non-fatal): {exc}")


def _build_media_payload(
    chat_id: int,
    media: Any,
    title: Optional[str],
    artist: Optional[str],
    duration: Optional[int],
    is_video: bool,
    reply_to_message_id: Optional[int] = None,
    reply_markup: Optional[telegram.InlineKeyboardMarkup] = None,
    thumbnail: Any = None,
) -> Dict[str, Any]:
    """Builds standardized Telegram send_audio / send_video keyword arguments."""
    kwargs: Dict[str, Any] = {
        "chat_id": chat_id,
        "duration": duration,
    }
    if reply_to_message_id is not None:
        kwargs["reply_to_message_id"] = reply_to_message_id
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup

    if is_video:
        kwargs["video"] = media
        raw_caption = f"{title} - {artist}" if artist else (title or "")
        if len(raw_caption) > 1000:
            raw_caption = raw_caption[:997].rstrip() + "..."
        kwargs["caption"] = raw_caption
        kwargs["supports_streaming"] = True
    else:
        kwargs["audio"] = media
        kwargs["title"] = title[:200] if isinstance(title, str) else title
        kwargs["performer"] = artist[:120] if isinstance(artist, str) else artist

    if thumbnail is not None:
        kwargs["thumbnail"] = thumbnail

    return kwargs


async def deliver_cached_media(
    bot: Any,
    chat_id: int,
    cached: Dict[str, Any],
    format_id: str,
    reply_to_message_id: Optional[int] = None,
    reply_markup: Optional[telegram.InlineKeyboardMarkup] = None,
) -> Any:
    """Delivers previously cached Telegram media instantly via its file_id."""
    if format_id == "img_single":
        kwargs: Dict[str, Any] = {"chat_id": chat_id, "photo": cached["file_id"]}
        if reply_to_message_id is not None:
            kwargs["reply_to_message_id"] = reply_to_message_id
        return await send_with_retry(bot.send_photo, **kwargs)

    is_video = format_id.startswith("mp4")
    send_func = bot.send_video if is_video else bot.send_audio
    kwargs = _build_media_payload(
        chat_id=chat_id,
        media=cached["file_id"],
        title=cached.get("title"),
        artist=cached.get("artist"),
        duration=cached.get("duration"),
        is_video=is_video,
        reply_to_message_id=reply_to_message_id,
        reply_markup=reply_markup,
    )
    return await send_with_retry(send_func, **kwargs)


async def upload_and_cache_media(
    bot: Any,
    chat_id: int,
    track_data: Dict[str, Any],
    format_id: str,
    video_id: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    reply_markup: Optional[telegram.InlineKeyboardMarkup] = None,
    cache_mgr: Any = None,
) -> Any:
    """Uploads local audio/video file to Telegram with retries and persists resulting file_id to cache."""
    active_cache = cache_mgr or default_cache_manager
    is_video = format_id.startswith("mp4")
    send_func = bot.send_video if is_video else bot.send_audio

    media_path = track_data["file_path"]
    thumb_path = track_data.get("thumbnail_path")

    with open(media_path, "rb") as media_file:
        thumb_file = (
            open(thumb_path, "rb")
            if thumb_path and Path(thumb_path).exists()
            else None
        )
        try:
            kwargs = _build_media_payload(
                chat_id=chat_id,
                media=media_file,
                title=track_data.get("title"),
                artist=track_data.get("artist"),
                duration=track_data.get("duration"),
                is_video=is_video,
                reply_to_message_id=reply_to_message_id,
                reply_markup=reply_markup,
                thumbnail=thumb_file,
            )
            sent_msg = await send_with_retry(send_func, **kwargs)
        finally:
            if thumb_file:
                thumb_file.close()

    if video_id and sent_msg:
        file_id: Optional[str] = None
        if is_video and getattr(sent_msg, "video", None):
            file_id = sent_msg.video.file_id
        elif not is_video and getattr(sent_msg, "audio", None):
            file_id = sent_msg.audio.file_id
        else:
            media_obj = getattr(sent_msg, "video", None) or getattr(sent_msg, "audio", None)
            if media_obj:
                file_id = media_obj.file_id

        if file_id:
            await active_cache.set(
                video_id=video_id,
                file_id=file_id,
                title=track_data.get("title"),
                artist=track_data.get("artist"),
                duration=track_data.get("duration"),
                format_id=format_id,
                file_size=track_data.get("filesize", 0),
            )

    return sent_msg


async def deliver_gallery_files(
    bot: Any,
    chat_id: int,
    media_paths: List[str],
    reply_to_message_id: Optional[int] = None,
    video_id: Optional[str] = None,
    cache_mgr: Any = None,
) -> Any:
    """Delivers up to 20 photo/video carousel files in Telegram albums (10 per album) and caches single photos."""
    valid_paths = [Path(p) for p in media_paths if p and Path(p).exists()][:20]
    if not valid_paths:
        raise FileNotFoundError("No gallery files available to deliver")

    active_cache = cache_mgr or default_cache_manager
    image_exts = {".jpg", ".jpeg", ".png", ".webp"}
    first_is_video = valid_paths[0].suffix.lower() not in image_exts
    try:
        action = ChatAction.UPLOAD_VIDEO if first_is_video else ChatAction.UPLOAD_PHOTO
        action_coro = bot.send_chat_action(chat_id=chat_id, action=action)
        if asyncio.iscoroutine(action_coro):
            await action_coro
    except Exception:
        pass

    async def _send_single_item(single: Path, reply_id: Optional[int], cache_single: bool) -> Any:
        is_img = single.suffix.lower() in image_exts
        send_fn = bot.send_photo if is_img else bot.send_video
        field = "photo" if is_img else "video"
        with open(single, "rb") as fh:
            kwargs: Dict[str, Any] = {"chat_id": chat_id, field: fh}
            if not is_img:
                kwargs["supports_streaming"] = True
            if reply_id:
                kwargs["reply_to_message_id"] = reply_id
            sent_msg = await send_with_retry(send_fn, **kwargs)

        if cache_single and is_img and video_id and sent_msg and getattr(sent_msg, "photo", None):
            try:
                photo_obj = sent_msg.photo[-1]
                if getattr(photo_obj, "file_id", None):
                    await active_cache.set(
                        video_id=video_id,
                        file_id=photo_obj.file_id,
                        title="Image",
                        artist="",
                        duration=0,
                        format_id="img_single",
                        file_size=single.stat().st_size,
                    )
            except Exception as exc:
                logger.debug(f"Single-image cache store notice: {exc}")
        return sent_msg

    if len(valid_paths) == 1:
        return await _send_single_item(valid_paths[0], reply_to_message_id, cache_single=True)

    last_result: Any = None
    batches = [valid_paths[i : i + 10] for i in range(0, len(valid_paths), 10)]
    for batch_idx, batch in enumerate(batches):
        batch_reply_id = reply_to_message_id if batch_idx == 0 else None
        if len(batch) == 1:
            last_result = await _send_single_item(batch[0], batch_reply_id, cache_single=False)
            continue

        opened_files = []
        media_group = []
        try:
            for path in batch:
                fh = open(path, "rb")
                opened_files.append(fh)
                if path.suffix.lower() in image_exts:
                    media_group.append(InputMediaPhoto(media=fh))
                else:
                    media_group.append(InputMediaVideo(media=fh, supports_streaming=True))

            kwargs = {"chat_id": chat_id, "media": media_group}
            if batch_reply_id:
                kwargs["reply_to_message_id"] = batch_reply_id
            last_result = await send_with_retry(bot.send_media_group, **kwargs)
        finally:
            for fh in opened_files:
                try:
                    fh.close()
                except Exception:
                    pass

        if batch_idx < len(batches) - 1:
            await asyncio.sleep(0.35)

    return last_result
