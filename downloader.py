"""Audio downloader and playlist processing module using yt-dlp and ffmpeg for the YouTube to Telegram Music Downloader Bot."""

import asyncio
import json
import math
import os
import shutil
import subprocess
import urllib.request
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlparse

import yt_dlp

from config import AppConfig, config as global_config
from helpers.antibot import (
    build_youtube_extractor_args,
    cookie_pool,
    domain_guard,
    get_impersonate_target,
    get_impersonate_targets,
    is_bot_or_rate_limit_error,
    resolve_cookies_for_platform,
    should_retry_with_next_proxy,
)
from helpers.artwork import (
    embed_metadata_and_artwork_to_m4a,
    embed_metadata_and_artwork_to_mp3,
    resolve_album_art,
)
from helpers.gallery import (
    download_gallery_media_sync,
    fetch_reddit_submission_fallback_sync,
    should_try_gallery_fallback,
)
from helpers.logger import setup_logger
from helpers.metrics import metrics
from helpers.platforms import (
    compute_media_key,
    detect_platform,
    get_platform_display_name,
    is_gallery_capable_platform,
    is_music_platform,
    is_safe_public_url,
    is_unsupported_facebook_story_url,
    normalize_facebook_host,
    supports_resolution_selection,
)
from helpers.proxy_manager import proxy_manager
from helpers.title_cleaner import clean_music_title, parse_title_and_artist

logger = setup_logger("downloader")


def _coerce_duration_seconds(raw_duration: Any) -> int:
    """Converts numeric or string duration seconds to a non-negative integer, rounding sub-second clips to 1."""
    if raw_duration is None or isinstance(raw_duration, bool):
        return 0
    try:
        val = float(raw_duration)
    except (TypeError, ValueError):
        return 0
    if val <= 0 or math.isnan(val) or math.isinf(val):
        return 0
    return max(1, round(val))


def probe_media_duration(
    target: str,
    timeout: float = 3.0,
    http_headers: Optional[Dict[str, str]] = None,
) -> int:
    """Reads container duration via ffprobe from a local file path or a direct HTTP media stream."""
    if not target:
        return 0
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return 0

    is_remote = target.startswith(("http://", "https://"))
    if is_remote and not is_safe_public_url(target):
        return 0

    cmd: List[str] = [ffprobe_bin, "-v", "error"]
    if is_remote:
        cmd.extend(["-rw_timeout", str(int(max(1.0, timeout) * 1_000_000))])
        if isinstance(http_headers, dict):
            header_lines = [
                f"{k}: {v}"
                for k, v in http_headers.items()
                if isinstance(k, str)
                and isinstance(v, str)
                and k.lower() in ("referer", "user-agent")
                and "\r" not in k and "\n" not in k
                and "\r" not in v and "\n" not in v
            ]
            if header_lines:
                cmd.extend(["-headers", "\r\n".join(header_lines) + "\r\n"])
    cmd.extend([
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        target,
    ])
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return _coerce_duration_seconds(proc.stdout.strip().splitlines()[0])
    except Exception as exc:
        logger.debug(f"ffprobe duration probe skipped for {target[:80]}: {exc}")
    return 0


def _extract_duration_from_info(info: Dict[str, Any]) -> int:
    """Extracts duration from top-level yt-dlp metadata or any nested format entry."""
    dur = _coerce_duration_seconds(info.get("duration"))
    if dur > 0:
        return dur
    formats = info.get("formats")
    if isinstance(formats, list):
        for fmt in formats:
            if isinstance(fmt, dict):
                cand = _coerce_duration_seconds(fmt.get("duration"))
                if cand > 0:
                    return cand
    return 0


def _select_direct_stream_probe_url(info: Dict[str, Any]) -> Optional[str]:
    """Selects a fast-to-probe direct HTTP media stream URL (preferring MP4 over manifests)."""
    formats = info.get("formats")
    if not isinstance(formats, list):
        direct_url = info.get("url")
        if isinstance(direct_url, str) and direct_url.startswith(("http://", "https://")):
            return direct_url
        return None

    fallback_url: Optional[str] = None
    for fmt in reversed(formats):
        if not isinstance(fmt, dict):
            continue
        f_url = fmt.get("url")
        if not isinstance(f_url, str) or not f_url.startswith(("http://", "https://")):
            continue
        lower_url = f_url.split("?", 1)[0].lower()
        ext = str(fmt.get("ext") or "").lower()
        if lower_url.endswith((".m3u8", ".mpd")) or ext in ("m3u8", "mpd"):
            continue
        if ext in ("mp4", "m4a", "mov") or lower_url.endswith((".mp4", ".m4a", ".mov")):
            return f_url
        if fallback_url is None:
            fallback_url = f_url
    return fallback_url


def _unwrap_info_entries(info: Dict[str, Any]) -> Dict[str, Any]:
    """Merges missing metadata from carousel/playlist entry wrappers returned by social extractors."""
    entries = info.get("entries")
    if not isinstance(entries, list):
        return info
    valid_entries = [e for e in entries if isinstance(e, dict)]
    if not valid_entries:
        return info

    # Pick first entry with video formats/duration if carousel has multiple items
    chosen = next(
        (e for e in valid_entries if e.get("duration") or e.get("formats")),
        valid_entries[0],
    )
    if len(valid_entries) == 1:
        merged = dict(info)
        for key, val in chosen.items():
            if val is not None and not merged.get(key):
                merged[key] = val
        if chosen.get("duration") and not merged.get("duration"):
            merged["duration"] = chosen["duration"]
        if chosen.get("formats") and not merged.get("formats"):
            merged["formats"] = chosen["formats"]
        return merged

    merged = dict(info)
    for key in ("duration", "thumbnail", "thumbnails", "formats", "http_headers"):
        if not merged.get(key) and chosen.get(key) is not None:
            merged[key] = chosen[key]
    return merged


class AudioDownloader:
    """Handles audio extraction, MP3 conversion, metadata processing, and playlist streaming."""

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        self.config = config or global_config
        self.download_dir = Path(self.config.download_dir)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.bitrate = self.config.audio_bitrate

    def normalize_playlist_url(self, url: str) -> Tuple[str, bool, Optional[str]]:
        """Normalizes any YouTube playlist URL to its canonical target.

        Returns:
            (target_url, is_radio_mix, playlist_id)
        """
        if not url:
            return url, False, None
        try:
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            playlist_id = qs.get("list", [None])[0]

            if not playlist_id:
                return url, False, None

            is_radio = playlist_id.startswith("RD")
            if is_radio:
                # Radio Mixes require the video context query
                return url, True, playlist_id

            # Canonical playlist endpoint for standard playlists (PL, OLAK, UU, FL, etc.)
            canonical_url = f"https://www.youtube.com/playlist?list={playlist_id}"
            return canonical_url, False, playlist_id
        except Exception as exc:
            logger.debug(f"Error normalizing playlist URL: {exc}")
            return url, False, None

    def is_playlist(self, url: str) -> bool:
        """Detects playlists across YouTube (playlists/mixes), SoundCloud (/sets/), and Bandcamp (/album/)."""
        if not url:
            return False
        try:
            parsed = urlparse(url)
            netloc = parsed.netloc.lower()
            path_lower = parsed.path.lower()

            if "soundcloud.com" in netloc and "/sets/" in path_lower:
                return True
            if "bandcamp.com" in netloc and "/album/" in path_lower:
                return True

            if "youtube.com" not in netloc and "youtu.be" not in netloc:
                return False

            # Explicit /playlist endpoint
            if "/playlist" in path_lower:
                return True

            # Check query parameters for playlist or radio mix (list=)
            qs = parse_qs(parsed.query)
            if "list" in qs and qs["list"]:
                return True
        except Exception as e:
            logger.debug(f"Error parsing URL in is_playlist: {e}")
            return False

        return False

    def extract_video_id(self, url: str) -> Optional[str]:
        """Extracts YouTube video ID from single track URLs."""
        if not url:
            return None
        try:
            parsed = urlparse(url)
            netloc = parsed.netloc.lower()
            if "youtu.be" in netloc:
                parts = parsed.path.strip("/").split("/")
                return parts[0] if parts and parts[0] else None
            if "youtube.com" in netloc:
                if parsed.path == "/watch":
                    qs = parse_qs(parsed.query)
                    return qs.get("v", [None])[0]
                for prefix in ("/shorts/", "/live/", "/embed/"):
                    if parsed.path.startswith(prefix):
                        return parsed.path[len(prefix) :].split("/")[0]
        except Exception as exc:
            logger.debug(f"Error extracting video ID: {exc}")
        return None

    def get_media_cache_key(self, url: str) -> Optional[str]:
        """Returns YouTube video_id when available, else a deterministic compact hash key."""
        return compute_media_key(url, youtube_video_id=self.extract_video_id(url))

    def _apply_network_options(
        self,
        opts: Dict[str, Any],
        is_video: bool = False,
        platform: str = "youtube",
        proxy_override: Optional[str] = None,
        cookie_override: Optional[str] = None,
        impersonate_override: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Injects per-platform cookies, rotating proxies, TLS impersonation, and adaptive clients."""
        # 1. Per-platform cookie discovery (prevents cross-platform cookie conflicts)
        cookie_path = cookie_override or resolve_cookies_for_platform(platform, self.config)
        if cookie_path:
            opts["cookiefile"] = cookie_path

        # 2. Proxy configuration
        active_proxy = proxy_override or proxy_manager.get_proxy() or self.config.youtube_proxy
        if active_proxy:
            opts["proxy"] = str(active_proxy)

        # 3. Platform-specific anti-bot configuration
        if platform == "youtube":
            extractor_args = opts.setdefault("extractor_args", {})
            youtube_args = extractor_args.setdefault("youtube", {})
            if "player_client" not in youtube_args:
                built_yt_args = build_youtube_extractor_args(
                    has_cookies=bool(opts.get("cookiefile")),
                    is_video=is_video,
                    po_token=getattr(self.config, "youtube_po_token", None),
                )
                youtube_args.update(built_yt_args)
        else:
            # Enable curl_cffi TLS fingerprint impersonation for social platforms
            if "impersonate" not in opts:
                target = impersonate_override or get_impersonate_target(platform)
                if target is not None:
                    opts["impersonate"] = target

        # 4. Explicitly register Node.js runtime for challenge solving & CDN handshakes
        if "js_runtimes" not in opts:
            opts["js_runtimes"] = {"node": {}}

        return opts

    def _extract_with_resilience(
        self,
        url: str,
        base_opts: Dict[str, Any],
        download: bool = False,
        is_video: bool = False,
        platform: Optional[str] = None,
        youtube_metadata_fast: bool = False,
    ) -> Dict[str, Any]:
        """Runs yt-dlp extraction with bounded pacing, proxy/cookie rotation, and TLS fallbacks."""
        resolved_platform = platform or detect_platform(url)
        if resolved_platform == "facebook":
            if is_unsupported_facebook_story_url(url):
                raise ValueError("FACEBOOK_STORY_UNSUPPORTED")
            url = normalize_facebook_host(url)
        has_pool = proxy_manager.total_proxies > 1
        min_interval = getattr(self.config, "domain_min_interval_sec", 1.2)
        domain_guard.wait_for_slot(
            resolved_platform,
            min_interval_sec=min_interval,
            has_proxy_pool=has_pool,
        )

        proxy_attempts = min(3, proxy_manager.total_proxies) if proxy_manager.is_active else 1
        cookie_count = cookie_pool.total_cookies(resolved_platform, self.config)
        cookie_attempts = min(3, cookie_count) if cookie_count > 1 else 1
        impersonate_targets = get_impersonate_targets(resolved_platform) if resolved_platform != "youtube" else []
        tls_attempts = min(3, len(impersonate_targets)) if impersonate_targets else 1

        max_attempts = max(proxy_attempts, cookie_attempts, tls_attempts)
        last_exc: Optional[Exception] = None

        for attempt in range(max_attempts):
            active_proxy = proxy_manager.get_proxy() or self.config.youtube_proxy
            active_cookie = cookie_pool.get_cookie(resolved_platform, self.config)
            active_impersonate = (
                impersonate_targets[attempt % len(impersonate_targets)]
                if impersonate_targets
                else None
            )

            opts = dict(base_opts)
            opts = self._apply_network_options(
                opts,
                is_video=is_video,
                platform=resolved_platform,
                proxy_override=active_proxy,
                cookie_override=active_cookie,
                impersonate_override=active_impersonate,
            )
            if youtube_metadata_fast and resolved_platform == "youtube" and not opts.get("cookiefile"):
                extractor_args = opts.setdefault("extractor_args", {})
                youtube_args = extractor_args.setdefault("youtube", {})
                youtube_args["player_client"] = ["android"]

            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=download)
                if active_proxy:
                    proxy_manager.report_success(active_proxy)
                if active_cookie:
                    cookie_pool.report_success(resolved_platform, active_cookie)
                domain_guard.record_success(resolved_platform)
                if download:
                    metrics.increment(f"downloads_platform_{resolved_platform}")
                return info
            except Exception as exc:
                last_exc = exc
                err_lower = str(exc).lower()
                is_tls_or_cf = ("403" in err_lower or "cloudflare" in err_lower) and resolved_platform != "youtube"

                retried = False
                if active_proxy and should_retry_with_next_proxy(exc):
                    proxy_manager.report_failure(active_proxy)
                    if attempt < max_attempts - 1:
                        retried = True
                if active_cookie and is_bot_or_rate_limit_error(exc):
                    cookie_pool.report_failure(resolved_platform, active_cookie)
                    if attempt < max_attempts - 1 and cookie_count > 1:
                        retried = True
                if is_tls_or_cf and len(impersonate_targets) > 1 and attempt < len(impersonate_targets) - 1:
                    retried = True

                if retried:
                    logger.warning(
                        f"Retrying {resolved_platform} extraction "
                        f"(attempt {attempt + 2}/{max_attempts}) after error: {exc}"
                    )
                    continue

                if is_bot_or_rate_limit_error(exc):
                    domain_guard.record_block(resolved_platform)
                raise

        if last_exc:
            raise last_exc
        raise ValueError(f"Extraction failed for {url}")

    def search_youtube(self, query: str, max_results: int = 5) -> List[Dict[str, Any]]:
        """Searches YouTube for tracks matching query and returns metadata list."""
        if not query or not query.strip():
            return []

        ydl_opts = {
            "skip_download": True,
            "extract_flat": "in_playlist",
            "quiet": True,
            "no_warnings": True,
        }
        ydl_opts = self._apply_network_options(ydl_opts)

        results = []
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(f"ytsearch{max_results}:{query.strip()}", download=False)
            except Exception as exc:
                logger.warning(f"YouTube search failed for '{query}': {exc}")
                return []

            if not info:
                return []

            entries = info.get("entries", [])
            for entry in entries:
                if not entry:
                    continue
                vid_id = entry.get("id")
                raw_title = entry.get("title", "Unknown Title")
                raw_artist = entry.get("uploader") or entry.get("channel") or "Unknown Artist"
                display_title, artist, song_name = parse_title_and_artist(raw_title, raw_artist)
                duration = int(entry.get("duration") or 0)

                if duration >= 3600:
                    dur_str = f"{duration // 3600}:{(duration % 3600) // 60:02d}:{duration % 60:02d}"
                else:
                    dur_str = f"{duration // 60:02d}:{duration % 60:02d}"

                results.append(
                    {
                        "id": vid_id,
                        "title": display_title,
                        "artist": artist,
                        "song_name": song_name,
                        "duration": duration,
                        "duration_str": dur_str,
                        "uploader": raw_artist,
                        "url": f"https://www.youtube.com/watch?v={vid_id}",
                    }
                )

        return results

    @staticmethod
    def fetch_youtube_oembed(url: str, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
        """Fast fallback to retrieve basic video metadata via YouTube oEmbed API."""
        try:
            req = urllib.request.Request(
                f"https://www.youtube.com/oembed?url={url}&format=json",
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status == 200:
                    return json.loads(response.read().decode("utf-8"))
        except Exception as e:
            logger.debug(f"oEmbed fetch skipped for {url}: {e}")
        return None

    def get_video_info(self, url: str) -> Dict[str, Any]:
        """Extracts video metadata without downloading the media stream."""
        platform = detect_platform(url)
        vid_id = self.extract_video_id(url)
        oembed_data = None
        if vid_id and platform == "youtube":
            # Sub-second title & artist retrieval via public unthrottled endpoint
            oembed_data = self.fetch_youtube_oembed(url)

        gallery_capable = platform != "youtube" and is_gallery_capable_platform(platform)
        base_opts = {
            "skip_download": True,
            "extract_flat": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": not gallery_capable,
        }
        if gallery_capable:
            base_opts["ignore_no_formats_error"] = True

        try:
            info = self._extract_with_resilience(
                url,
                base_opts=base_opts,
                download=False,
                is_video=False,
                platform=platform,
                youtube_metadata_fast=(platform == "youtube"),
            )
        except Exception as e:
            logger.warning(f"Failed to extract info via yt-dlp for {url}: {e}")
            if platform == "reddit":
                reddit_meta = fetch_reddit_submission_fallback_sync(
                    url,
                    cookies_file=resolve_cookies_for_platform("reddit", self.config),
                    proxy=proxy_manager.get_proxy() or self.config.youtube_proxy,
                )
                if reddit_meta:
                    imgs = reddit_meta.get("images") or []
                    has_vid = bool(reddit_meta.get("video_hls_url") or reddit_meta.get("video_fallback_url"))
                    if imgs and not has_vid:
                        raise ValueError("MULTI_ITEM_CAROUSEL" if len(imgs) > 1 else "This post contains only images") from e
                    display_title, artist, song_name = parse_title_and_artist(
                        reddit_meta["title"], reddit_meta["artist"]
                    )
                    return {
                        "id": reddit_meta["id"],
                        "title": display_title,
                        "song_name": song_name,
                        "artist": artist,
                        "duration": int(reddit_meta.get("duration") or 0),
                        "thumbnail_url": reddit_meta.get("thumbnail"),
                        "webpage_url": reddit_meta.get("webpage_url", url),
                        "is_live": False,
                        "filesize_approx": 0,
                    }
            if oembed_data:
                raw_title = oembed_data.get("title", "YouTube Video")
                raw_artist = oembed_data.get("author_name", "Unknown Artist")
                display_title, artist, song_name = parse_title_and_artist(raw_title, raw_artist)
                return {
                    "id": vid_id or "",
                    "title": display_title,
                    "song_name": song_name,
                    "artist": artist,
                    "duration": 0,
                    "thumbnail_url": oembed_data.get("thumbnail_url"),
                    "webpage_url": url,
                    "is_live": False,
                    "filesize_approx": 0,
                }
            raise

        if not info:
            if oembed_data:
                raw_title = oembed_data.get("title", "YouTube Video")
                raw_artist = oembed_data.get("author_name", "Unknown Artist")
                display_title, artist, song_name = parse_title_and_artist(raw_title, raw_artist)
                return {
                    "id": vid_id or "",
                    "title": display_title,
                    "song_name": song_name,
                    "artist": artist,
                    "duration": 0,
                    "thumbnail_url": oembed_data.get("thumbnail_url"),
                    "webpage_url": url,
                    "is_live": False,
                    "filesize_approx": 0,
                }
            raise ValueError(f"No metadata returned for {url}")

        if gallery_capable:
            raw_entries = info.get("entries")
            if isinstance(raw_entries, list):
                valid_entries = [e for e in raw_entries if isinstance(e, dict)]
                if len(valid_entries) > 1:
                    raise ValueError("MULTI_ITEM_CAROUSEL")

        info = _unwrap_info_entries(info)

        if gallery_capable:
            has_formats = bool(info.get("formats"))
            has_thumbs = bool(info.get("thumbnails") or info.get("thumbnail"))
            has_dur = _extract_duration_from_info(info) > 0
            if not has_formats and not has_dur and has_thumbs:
                raise ValueError("This post contains only images")

        default_title = (
            "Instagram Reel"
            if (platform == "instagram" and "/reel" in url.lower())
            else f"{get_platform_display_name(platform)} Media"
        )
        raw_title = info.get("title") or (oembed_data.get("title") if oembed_data else default_title)
        raw_artist = (
            info.get("artist")
            or info.get("creator")
            or info.get("uploader")
            or (oembed_data.get("author_name") if oembed_data else None)
            or "Unknown Artist"
        )
        display_title, artist, song_name = parse_title_and_artist(
            raw_title, raw_artist
        )

        is_live = bool(info.get("is_live", False))
        duration = _extract_duration_from_info(info)
        if duration == 0 and not is_live and platform != "youtube":
            stream_url = _select_direct_stream_probe_url(info)
            if stream_url:
                duration = probe_media_duration(
                    stream_url,
                    timeout=3.0,
                    http_headers=info.get("http_headers"),
                )

        thumbnail_url = info.get("thumbnail")
        if not thumbnail_url and isinstance(info.get("thumbnails"), list):
            for thumb in reversed(info["thumbnails"]):
                if isinstance(thumb, dict) and thumb.get("url"):
                    thumbnail_url = thumb["url"]
                    break
        if not thumbnail_url and oembed_data:
            thumbnail_url = oembed_data.get("thumbnail_url")

        webpage_url = info.get("webpage_url", url)
        filesize_approx = int(info.get("filesize_approx") or info.get("filesize") or 0)

        return {
            "id": info.get("id", vid_id or ""),
            "title": display_title,
            "song_name": song_name,
            "artist": artist,
            "duration": duration,
            "thumbnail_url": thumbnail_url,
            "webpage_url": webpage_url,
            "is_live": is_live,
            "filesize_approx": filesize_approx,
        }

    def get_playlist_info(self, url: str) -> Dict[str, Any]:
        """Fast extraction of playlist metadata and entry list without downloading media."""
        platform = detect_platform(url)
        target_url, is_radio, playlist_id = self.normalize_playlist_url(url)

        ydl_opts = {
            "skip_download": True,
            "extract_flat": "in_playlist",
            "quiet": True,
            "no_warnings": True,
        }
        if is_radio:
            ydl_opts["playlist_items"] = f"1-{self.config.max_playlist_tracks}"

        ydl_opts = self._apply_network_options(ydl_opts, platform=platform)

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(target_url, download=False)
            except Exception as e:
                logger.error(f"Failed to extract playlist info for {target_url}: {e}")
                raise

            if not info:
                raise ValueError(f"No playlist metadata returned for {target_url}")

            # If yt-dlp returned a pointer/redirect object, follow the underlying target URL
            if info.get("_type") == "url" and info.get("url"):
                try:
                    info = ydl.extract_info(info["url"], download=False)
                except Exception as exc:
                    logger.warning(f"Error following playlist redirect URL: {exc}")

            raw_entries = info.get("entries") or []
            tracks: List[Dict[str, Any]] = []

            for entry in raw_entries:
                if not entry:
                    continue
                video_id = str(entry.get("id") or "")
                video_url = entry.get("url") or entry.get("webpage_url")
                if not video_url and video_id and platform == "youtube":
                    video_url = f"https://www.youtube.com/watch?v={video_id}"

                raw_title = entry.get("title", "Unknown Title")
                cleaned_title = clean_music_title(raw_title)

                tracks.append(
                    {
                        "id": video_id,
                        "title": cleaned_title,
                        "duration": int(entry.get("duration") or 0),
                        "url": video_url or "",
                    }
                )

            return {
                "id": info.get("id", playlist_id or ""),
                "title": info.get("title", f"{get_platform_display_name(platform)} Playlist"),
                "total_tracks": len(tracks),
                "tracks": tracks,
                "is_radio_mix": is_radio,
            }

    def extract_telegram_thumbnail(
        self, mp3_path: Path, output_thumb_path: Path
    ) -> Optional[str]:
        """Extracts embedded cover artwork from MP3 and formats it to a 320x320 JPEG (<200KB) for Telegram."""
        if not mp3_path.exists():
            return None

        try:
            cmd = [
                "ffmpeg",
                "-y",
                "-i",
                str(mp3_path),
                "-an",
                "-vf",
                "scale=320:320:force_original_aspect_ratio=decrease",
                "-frames:v",
                "1",
                "-update",
                "1",
                "-q:v",
                "2",
                str(output_thumb_path),
            ]
            subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=30,
            )
            if output_thumb_path.exists() and output_thumb_path.stat().st_size > 0:
                logger.debug(f"Successfully extracted Telegram thumbnail: {output_thumb_path}")
                return str(output_thumb_path)
        except Exception as exc:
            logger.warning(f"Failed to extract telegram thumbnail: {exc}")

        return None

    def _fallback_gallery_single_video(
        self,
        url: str,
        platform: str,
        target_dir: Path,
        target_ext: str,
        chosen_bitrate: int,
        original_exc: Exception,
    ) -> Dict[str, Any]:
        """Extracts a single social video via gallery-dl and remuxes/transcodes to MP4, MP3, or M4A."""
        gallery_src = target_dir / "gallery_src"
        try:
            try:
                gallery_res = download_gallery_media_sync(
                    url=url,
                    output_dir=gallery_src,
                    cookies_file=resolve_cookies_for_platform(platform, self.config),
                    proxy=proxy_manager.get_proxy() or self.config.youtube_proxy,
                    max_items=20,
                    max_file_size_mb=self.config.max_file_size_mb,
                )
            except Exception as sync_exc:
                logger.debug(f"Single-video gallery-dl fallback skipped ({sync_exc}); propagating trigger")
                raise original_exc from sync_exc
            media_paths = gallery_res.get("media_paths") or []
            images = gallery_res.get("images") or []
            videos = gallery_res.get("videos") or []

            if len(media_paths) > 1 or (images and not videos):
                raise ValueError("MULTI_ITEM_CAROUSEL") if len(media_paths) > 1 else original_exc
            if len(videos) != 1 or images:
                raise original_exc

            src_video = Path(videos[0])
            vid_key = compute_media_key(url) or uuid.uuid4().hex[:12]
            dest_file = target_dir / f"{vid_key}.{target_ext}"
            ffmpeg_bin = shutil.which("ffmpeg")

            # Extract a preview thumbnail frame before moving/transcoding
            thumb_out = target_dir / f"{vid_key}.jpg"
            if ffmpeg_bin:
                subprocess.run(
                    [ffmpeg_bin, "-y", "-ss", "00:00:00.200", "-i", str(src_video), "-frames:v", "1", "-q:v", "3", str(thumb_out)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=15,
                )

            if target_ext == "mp4":
                remuxed = False
                if ffmpeg_bin:
                    res = subprocess.run(
                        [ffmpeg_bin, "-y", "-i", str(src_video), "-c", "copy", "-movflags", "+faststart", str(dest_file)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=60,
                    )
                    remuxed = res.returncode == 0 and dest_file.exists() and dest_file.stat().st_size > 0
                if not remuxed:
                    shutil.move(str(src_video), str(dest_file))
            elif target_ext == "mp3":
                if not ffmpeg_bin:
                    raise RuntimeError("ffmpeg required to convert extracted social video to MP3")
                res = subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(src_video), "-vn", "-acodec", "libmp3lame", "-b:a", f"{chosen_bitrate}k", str(dest_file)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=90,
                )
                if res.returncode != 0 or not dest_file.exists():
                    raise RuntimeError("Failed to convert extracted social video to MP3")
            elif target_ext == "m4a":
                if not ffmpeg_bin:
                    raise RuntimeError("ffmpeg required to convert extracted social video to M4A")
                res = subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(src_video), "-vn", "-c:a", "copy", str(dest_file)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=60,
                )
                if res.returncode != 0 or not dest_file.exists():
                    res2 = subprocess.run(
                        [ffmpeg_bin, "-y", "-i", str(src_video), "-vn", "-c:a", "aac", "-b:a", "192k", str(dest_file)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=90,
                    )
                    if res2.returncode != 0 or not dest_file.exists():
                        raise RuntimeError("Failed to convert extracted social video to M4A")

            default_title = (
                "Instagram Reel"
                if (platform == "instagram" and "/reel" in url.lower())
                else f"{get_platform_display_name(platform)} Video"
            )
            return {
                "id": vid_key,
                "title": default_title,
                "artist": get_platform_display_name(platform),
                "duration": probe_media_duration(str(dest_file)),
            }
        finally:
            shutil.rmtree(gallery_src, ignore_errors=True)

    def download_audio(
        self,
        url: str,
        output_dir: Optional[Union[str, Path]] = None,
        audio_format: Optional[str] = None,
        bitrate: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Downloads audio stream, converts to MP3 or native M4A, embeds thumbnail, and returns metadata."""
        created_job_dir = False
        if output_dir:
            target_dir = Path(output_dir).resolve()
        else:
            target_dir = self.download_dir / f"worker_{os.getpid()}" / f"job_{uuid.uuid4().hex[:10]}"
            created_job_dir = True

        target_dir.mkdir(parents=True, exist_ok=True)

        platform = detect_platform(url)
        chosen_format = (audio_format or self.config.default_audio_format).lower()
        chosen_bitrate = bitrate or self.bitrate

        # Output template using video ID to avoid collision or unsafe characters
        outtmpl = str(target_dir / "%(id)s.%(ext)s")

        if chosen_format == "m4a":
            # Native M4A stream copy for 0.05s instant extraction with 0% transcoding loss
            postprocessors = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "m4a",
                }
            ]
            format_spec = "ba[ext=m4a]/bestaudio/best"
            target_ext = "m4a"
        elif chosen_format.startswith("mp4"):
            target_ext = "mp4"
            postprocessors = [
                {
                    "key": "FFmpegVideoRemuxer",
                    "preferedformat": "mp4",
                }
            ]

            if chosen_format == "mp4_hd" or not supports_resolution_selection(platform):
                format_spec = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best[ext=mp4]/best"
            else:
                height_limit = 720  # default
                if "480" in chosen_format:
                    height_limit = 480
                elif "720" in chosen_format:
                    height_limit = 720
                elif "1080" in chosen_format:
                    height_limit = 1080

                # Dual-orientation resolution specification supporting 16:9 landscape and 9:16 vertical Shorts
                w_limit = int(height_limit * 16 / 9) + 60
                format_spec = (
                    f"bestvideo[ext=mp4][height<=?{height_limit}][width<=?{w_limit}]+bestaudio[ext=m4a]/"
                    f"bestvideo[ext=mp4][width<=?{height_limit}][height<=?{w_limit}]+bestaudio[ext=m4a]/"
                    f"bestvideo[height<=?{height_limit}][width<=?{w_limit}]+bestaudio/"
                    f"bestvideo[width<=?{height_limit}][height<=?{w_limit}]+bestaudio/"
                    f"best[height<=?{height_limit}]/best[width<=?{height_limit}]"
                )
                if platform != "youtube":
                    # Multi-res social platforms (FB/X/Reddit) fallback cleanly if dimensions omit metadata
                    format_spec = f"{format_spec}/best[ext=mp4]/best"
        else:
            # Universal MP3 conversion at configured bitrate
            postprocessors = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": str(chosen_bitrate),
                }
            ]
            format_spec = "ba[ext=m4a]/ba[ext=opus]/bestaudio/best"
            target_ext = "mp3"

        base_opts = {
            "format": format_spec,
            "outtmpl": outtmpl,
            "merge_output_format": "mp4" if target_ext == "mp4" else None,
            "postprocessors": postprocessors,
            "writethumbnail": True,
            "concurrent_fragment_downloads": 2,
            "buffersize": 1024 * 64,
            "retries": 10,
            "fragment_retries": 10,
            "file_access_retries": 3,
            "extractor_retries": 5,
            "retry_sleep_functions": {
                "http": lambda n: min(2 ** n, 10),
                "fragment": lambda n: min(2 ** n, 10),
            },
            "quiet": True,
            "no_warnings": True,
            "noplaylist": platform == "youtube",
        }

        try:
            info = self._extract_with_resilience(
                url,
                base_opts=base_opts,
                download=True,
                is_video=(target_ext == "mp4"),
                platform=platform,
            )
        except Exception as e:
            if platform == "reddit":
                reddit_meta = fetch_reddit_submission_fallback_sync(
                    url,
                    cookies_file=resolve_cookies_for_platform("reddit", self.config),
                    proxy=proxy_manager.get_proxy() or self.config.youtube_proxy,
                )
                if reddit_meta:
                    imgs = reddit_meta.get("images") or []
                    stream_url = reddit_meta.get("video_hls_url") or reddit_meta.get("video_fallback_url")
                    if imgs and not stream_url:
                        if created_job_dir:
                            shutil.rmtree(target_dir, ignore_errors=True)
                        raise ValueError("MULTI_ITEM_CAROUSEL" if len(imgs) > 1 else "This post contains only images") from e
                    if stream_url:
                        try:
                            stream_opts = dict(base_opts)
                            stream_opts["outtmpl"] = str(target_dir / f"{reddit_meta['id']}.%(ext)s")
                            info = self._extract_with_resilience(
                                stream_url,
                                base_opts=stream_opts,
                                download=True,
                                is_video=(target_ext == "mp4"),
                                platform="other",
                            )
                            if isinstance(info, dict):
                                info["id"] = reddit_meta["id"]
                                info["title"] = reddit_meta["title"]
                                info["uploader"] = reddit_meta["artist"]
                                if reddit_meta.get("duration") and not info.get("duration"):
                                    info["duration"] = reddit_meta["duration"]
                                if reddit_meta.get("thumbnail") and not info.get("thumbnail"):
                                    info["thumbnail"] = reddit_meta["thumbnail"]
                                e = None
                        except Exception as stream_exc:
                            logger.debug(f"Reddit stream URL fallback failed for {url}: {stream_exc}")

            if e is not None:
                if platform != "youtube" and should_try_gallery_fallback(platform, e):
                    try:
                        info = self._fallback_gallery_single_video(
                            url=url,
                            platform=platform,
                            target_dir=target_dir,
                            target_ext=target_ext,
                            chosen_bitrate=chosen_bitrate,
                            original_exc=e,
                        )
                    except Exception as gallery_fb_exc:
                        if created_job_dir:
                            shutil.rmtree(target_dir, ignore_errors=True)
                        raise gallery_fb_exc
                else:
                    if created_job_dir:
                        shutil.rmtree(target_dir, ignore_errors=True)
                    logger.error(f"Failed to download media for {url}: {e}")
                    raise

        if not info:
            if created_job_dir:
                shutil.rmtree(target_dir, ignore_errors=True)
            raise ValueError(f"Download failed for {url}")

        # Handle multi-entry carousel wrappers returned by social extractors (IG/X/Reddit)
        if isinstance(info.get("entries"), list):
            entries = [e for e in info["entries"] if isinstance(e, dict)]
            if platform != "youtube" and len(entries) > 1:
                if created_job_dir:
                    shutil.rmtree(target_dir, ignore_errors=True)
                raise ValueError("MULTI_ITEM_CAROUSEL")
            if len(entries) == 1:
                info = entries[0]

        if info.get("is_live"):
            if created_job_dir:
                shutil.rmtree(target_dir, ignore_errors=True)
            raise ValueError("LIVE_STREAM_UNSUPPORTED")

        video_id = str(info.get("id") or "")
        has_track_tag = bool(info.get("track"))
        raw_title = (
            info.get("track")
            if (platform != "youtube" and has_track_tag and target_ext != "mp4")
            else info.get("title")
        ) or f"{get_platform_display_name(platform)} Video"
        raw_artist = (
            info.get("artist")
            or info.get("creator")
            or info.get("uploader")
            or info.get("channel")
            or "Unknown Artist"
        )
        display_title, artist, song_name = parse_title_and_artist(
            raw_title, raw_artist
        )
        duration = _extract_duration_from_info(info)

        # Locate the output media file
        audio_path = target_dir / f"{video_id}.{target_ext}"
        if not audio_path.exists():
            # Fallback: check for any audio/video file matching video_id in the directory
            candidates = list(target_dir.glob(f"*{video_id}*.{target_ext}")) if video_id else []
            if candidates:
                audio_path = candidates[0]
            else:
                candidates_all = list(target_dir.glob(f"*{video_id}*.*")) if video_id else list(target_dir.glob("*.*"))
                audio_candidates = [
                    c for c in candidates_all if c.suffix.lower() in [".mp3", ".m4a", ".opus", ".mp4", ".mkv", ".webm", ".mov"]
                ]
                if not audio_candidates:
                    audio_candidates = [
                        c for c in target_dir.glob("*.*")
                        if c.suffix.lower() in [".mp3", ".m4a", ".opus", ".mp4", ".mkv", ".webm", ".mov"]
                    ]
                if audio_candidates:
                    audio_path = audio_candidates[0]
                else:
                    if created_job_dir:
                        shutil.rmtree(target_dir, ignore_errors=True)
                    raise FileNotFoundError(f"Expected media file not found in {target_dir}")

        file_size = audio_path.stat().st_size
        if duration == 0:
            duration = probe_media_duration(str(audio_path))

        # Locate any local candidate thumbnail left by yt-dlp on disk
        local_candidate_thumb = None
        for ext in [".jpg", ".jpeg", ".webp", ".png"]:
            for candidate in (target_dir / f"{video_id}{ext}", audio_path.with_suffix(ext)):
                if candidate.exists():
                    local_candidate_thumb = candidate
                    break
            if local_candidate_thumb:
                break
        if local_candidate_thumb is None and created_job_dir:
            for ext in [".jpg", ".jpeg", ".webp", ".png"]:
                matches = list(target_dir.glob(f"*{ext}"))
                if matches:
                    local_candidate_thumb = matches[0]
                    break

        # Audio tracks get studio square artwork (music DB only when music platform or tagged track,
        # otherwise fast square crop of post thumbnail); MP4 converts non-JPEG thumbs cleanly for Telegram.
        thumb_target = target_dir / f"{video_id}_thumb.jpg"
        youtube_thumb_url = info.get("thumbnail")
        if target_ext == "mp4":
            if local_candidate_thumb and local_candidate_thumb.exists():
                if local_candidate_thumb.suffix.lower() in (".jpg", ".jpeg"):
                    thumbnail_path = str(local_candidate_thumb)
                else:
                    thumbnail_path = resolve_album_art(
                        artist="",
                        song_name="",
                        youtube_thumb_url=None,
                        mp3_path=None,
                        output_thumb_path=thumb_target,
                        fallback_thumb_path=local_candidate_thumb,
                        allow_music_db=False,
                    )
            else:
                thumbnail_path = None
        else:
            allow_music_db = is_music_platform(platform) or has_track_tag
            thumbnail_path = resolve_album_art(
                artist=artist,
                song_name=song_name,
                youtube_thumb_url=youtube_thumb_url,
                mp3_path=audio_path,
                output_thumb_path=thumb_target,
                fallback_thumb_path=local_candidate_thumb,
                allow_music_db=allow_music_db,
            )

        # Embed tags and square cover art into MP3 and M4A audio files
        if target_ext == "mp3" and thumbnail_path and Path(thumbnail_path).exists():
            embed_metadata_and_artwork_to_mp3(
                mp3_path=audio_path,
                art_path=Path(thumbnail_path),
                title=display_title,
                artist=artist,
            )
        elif target_ext == "m4a" and thumbnail_path and Path(thumbnail_path).exists():
            embed_metadata_and_artwork_to_m4a(
                m4a_path=audio_path,
                art_path=Path(thumbnail_path),
                title=display_title,
                artist=artist,
            )

        return {
            "id": video_id,
            "file_path": str(audio_path),
            "title": display_title,
            "song_name": song_name,
            "artist": artist,
            "duration": duration,
            "thumbnail_path": thumbnail_path,
            "filesize": file_size,
            "exceeds_limit": file_size > self.config.max_file_size_bytes,
            "format": target_ext,
            "job_dir": str(target_dir) if created_job_dir else None,
        }

    async def stream_playlist_tracks(
        self,
        url: str,
        max_tracks: Optional[int] = None,
        output_dir: Optional[Union[str, Path]] = None,
        cache_manager: Optional[Any] = None,
        cancel_event: Optional[asyncio.Event] = None,
        audio_format: Optional[str] = None,
        bitrate: Optional[int] = None,
    ) -> AsyncGenerator[Tuple[int, int, Optional[Dict[str, Any]], Optional[str]], None]:
        """Asynchronously streams downloaded tracks from a playlist one by one with cancellation support."""
        playlist_info = await asyncio.to_thread(self.get_playlist_info, url)
        tracks = playlist_info.get("tracks", [])

        effective_max = max_tracks or self.config.max_playlist_tracks
        if playlist_info.get("is_radio_mix"):
            tracks = tracks[:effective_max]
        elif max_tracks and max_tracks > 0:
            tracks = tracks[:max_tracks]

        total = len(tracks)

        for index, track in enumerate(tracks, start=1):
            if cancel_event and cancel_event.is_set():
                logger.info(f"Playlist download cancelled before track {index}/{total}")
                break

            track_url = track.get("url")
            if not track_url:
                yield (index, total, None, "Invalid or missing video URL")
                continue

            track_id = track.get("id") or self.extract_video_id(track_url)
            if cache_manager and track_id:
                try:
                    fmt = audio_format or self.config.default_audio_format
                    cached = await cache_manager.get(track_id, fmt)
                    if cached:
                        yield (
                            index,
                            total,
                            {
                                "id": track_id,
                                "is_cached": True,
                                "file_id": cached["file_id"],
                                "title": cached.get("title") or track.get("title", "Audio Track"),
                                "artist": cached.get("artist", ""),
                                "duration": cached.get("duration", 0),
                            },
                            None,
                        )
                        continue
                except Exception as exc:
                    logger.debug(f"Cache check error in playlist stream: {exc}")

            try:
                dl_kwargs = {}
                if audio_format is not None:
                    dl_kwargs["audio_format"] = audio_format
                if bitrate is not None:
                    dl_kwargs["bitrate"] = bitrate
                track_data = await asyncio.to_thread(
                    self.download_audio, track_url, output_dir, **dl_kwargs
                )
                yield (index, total, track_data, None)
            except Exception as exc:
                logger.warning(
                    f"Error downloading track {index}/{total} ({track.get('title')}): {exc}"
                )
                yield (index, total, None, str(exc))

    async def stream_playlist_pipelined(
        self,
        url: str,
        max_tracks: Optional[int] = None,
        output_dir: Optional[Union[str, Path]] = None,
        cache_manager: Optional[Any] = None,
        cancel_event: Optional[asyncio.Event] = None,
        audio_format: Optional[str] = None,
        bitrate: Optional[int] = None,
    ) -> AsyncGenerator[Tuple[int, int, Optional[Dict[str, Any]], Optional[str]], None]:
        """Pipelined playlist stream pre-fetching next track while previous track is processed.

        Cuts total playlist elapsed time by up to 50% using an asyncio.Queue(maxsize=1) buffer.
        """
        playlist_info = await asyncio.to_thread(self.get_playlist_info, url)
        tracks = playlist_info.get("tracks", [])

        effective_max = max_tracks or self.config.max_playlist_tracks
        if playlist_info.get("is_radio_mix"):
            tracks = tracks[:effective_max]
        elif max_tracks and max_tracks > 0:
            tracks = tracks[:max_tracks]

        total = len(tracks)
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)

        async def producer() -> None:
            for index, track in enumerate(tracks, start=1):
                if cancel_event and cancel_event.is_set():
                    break

                track_url = track.get("url")
                if not track_url:
                    await queue.put((index, total, None, "Invalid or missing video URL"))
                    continue

                track_id = track.get("id") or self.extract_video_id(track_url)
                if cache_manager and track_id:
                    try:
                        fmt = audio_format or self.config.default_audio_format
                        cached = await cache_manager.get(track_id, fmt)
                        if cached:
                            await queue.put(
                                (
                                    index,
                                    total,
                                    {
                                        "id": track_id,
                                        "is_cached": True,
                                        "file_id": cached["file_id"],
                                        "title": cached.get("title") or track.get("title", "Audio Track"),
                                        "artist": cached.get("artist", ""),
                                        "duration": cached.get("duration", 0),
                                    },
                                    None,
                                )
                            )
                            continue
                    except Exception as exc:
                        logger.debug(f"Cache check error in pipelined stream: {exc}")

                try:
                    dl_kwargs = {}
                    if audio_format is not None:
                        dl_kwargs["audio_format"] = audio_format
                    if bitrate is not None:
                        dl_kwargs["bitrate"] = bitrate
                    track_data = await asyncio.to_thread(
                        self.download_audio, track_url, output_dir, **dl_kwargs
                    )
                    await queue.put((index, total, track_data, None))
                except Exception as exc:
                    logger.warning(
                        f"Pipelined download error track {index}/{total}: {exc}"
                    )
                    await queue.put((index, total, None, str(exc)))

            # Sentinel signaling end of queue
            await queue.put(None)

        producer_task = asyncio.create_task(producer())

        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    break
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            producer_task.cancel()

    def cleanup_files(self, *paths: Optional[Union[str, Path]]) -> None:
        """Safely removes temporary files without raising errors if already removed."""
        for p in paths:
            if p is None:
                continue
            try:
                path_obj = Path(p)
                if path_obj.exists() and path_obj.is_file():
                    path_obj.unlink(missing_ok=True)
                    logger.debug(f"Removed temporary file: {path_obj}")
            except Exception as e:
                logger.warning(f"Failed to remove file {p}: {e}")


def format_download_error(exc: Union[Exception, str], platform: Optional[str] = None) -> str:
    """Formats raw yt-dlp, gallery-dl, ffmpeg, or network exceptions into Telegram markdown."""
    err = str(exc).lower()
    source_name = get_platform_display_name(platform) if platform else "YouTube"

    # 0. Live Streams Not Supported
    if any(k in err for k in ["live_stream_unsupported", "this live event will begin", "live stream is offline"]):
        return (
            "📡 *Live Streams Not Supported*\n\n"
            f"This {source_name} broadcast is currently live and cannot be recorded.\n"
            "💡 *Tip:* Try again after the broadcast finishes as a saved VOD."
        )

    # 0b. Facebook Stories Not Supported
    if "facebook_story_unsupported" in err:
        return (
            "📖 *Facebook Stories Not Supported*\n\n"
            "Facebook 24-hour Stories cannot be extracted publicly.\n"
            "💡 *Tip:* Try sharing a Facebook Reel, Video post, or Photo post instead!"
        )

    # 1. Age-Restricted Content (Check before general sign-in checks)
    if any(k in err for k in ["confirm your age", "age-restricted", "inappropriate for some users"]):
        return (
            "🔞 *Age-Restricted Track*\n\n"
            f"This media is age-restricted on {source_name} and requires account authentication to download."
        )

    # 1b. Registered-Users / Restricted Group / Login-Only Content
    if any(
        k in err
        for k in [
            "only available for registered users",
            "only available to registered users",
            "registered users who follow",
            "account authentication is required",
            "quarantined subreddit",
            "private subreddit",
            "unable to access the reddit api",
            "use --cookies",
            "media/set/?set=",
        ]
    ):
        if platform == "reddit":
            if any(k in err for k in ("quarantined subreddit", "private subreddit")):
                return (
                    "🔒 *Restricted Reddit Subreddit*\n\n"
                    "This subreddit is private or quarantined and requires an approved Reddit account.\n"
                    "💡 *Tip:* Try a link from a public subreddit instead."
                )
            return (
                "🔒 *Reddit Access Restricted*\n\n"
                "Reddit is currently blocking anonymous access to this post or requires a logged-in account to view it.\n"
                "💡 *Tip:* Please try another public Reddit link or try again later."
            )
        return (
            f"🔒 *Login Required on {source_name}*\n\n"
            f"This {source_name} link cannot be extracted because {source_name} requires authentication "
            "(it may be a friends-only post, private group, or login-gated account).\n"
            "💡 *Tip:* Please send a *public post or public Reel* instead!"
        )

    # 2. Bot Verification, Rate-Limits & Login Walls
    if any(
        k in err
        for k in [
            "confirm you’re not a bot",
            "confirm you're not a bot",
            "not a bot",
            "bot verification",
            "http error 429",
            "401 unauthorized",
            "unauthorized",
            "too many requests",
            "rate-limit",
            "rate limit",
            "login required",
            "login_required",
            "without being logged-in",
            "accounts/login",
            "challenge_required",
        ]
    ):
        return (
            f"🛡 *Download Blocked by {source_name}*\n\n"
            f"{source_name} is temporarily rate-limiting or requesting verification for this link.\n"
            "💡 *Tip:* Make sure this is a *public post or public Reel*, or try again in a moment."
        )

    # 3. Server Errors (HTTP 500, 502, 503, 504)
    if any(k in err for k in ["http error 500", "http error 502", "http error 503", "http error 504", "internal server error", "service unavailable"]):
        return (
            f"⚠️ *{source_name} Server Issue*\n\n"
            f"{source_name}'s media servers returned a temporary server error (HTTP 500).\n"
            "💡 *Tip:* Please try downloading this item again in a moment."
        )

    # 4. Connection & Network Timeouts
    if any(k in err for k in ["network is unreachable", "errno 101", "connection reset", "remotedisconnected", "timed out", "timeouterror", "name resolution"]):
        return (
            "📡 *Connection Timeout*\n\n"
            "Lost connection to media servers during download.\n"
            "💡 *Tip:* Please check back and try again shortly."
        )

    # 5. Private or Deleted Content
    if any(k in err for k in ["private video", "this video has been removed", "video unavailable", "deleted by the uploader", "not found", "does not exist"]):
        return (
            "🔒 *Video Unavailable*\n\n"
            f"This post or video is private, removed, or no longer accessible on {source_name}."
        )

    # 6. Members-Only / Paid Content
    if any(k in err for k in ["join this channel", "members-only", "payment required", "subscribers-only"]):
        return (
            "👑 *Members-Only Content*\n\n"
            f"This media requires a {source_name} membership or subscription to access."
        )

    # 7. Copyright & Region Restrictions
    if any(k in err for k in ["not available in your country", "available in your country", "copyright grounds", "contains content from", "who has blocked it", "blocked in your country"]):
        return (
            "🌍 *Region Restricted*\n\n"
            "This media is blocked in our server's region due to copyright or geographic licensing."
        )

    # 8. Format / Media Unavailable
    if any(
        k in err
        for k in [
            "requested format is not available",
            "no video formats found",
            "no video found",
            "no video could be found",
            "no media found",
        ]
    ):
        return (
            "🎬 *Format Unavailable*\n\n"
            "The requested media or quality format could not be extracted for this link.\n"
            "💡 *Tip:* Make sure this is a *public post or Reel*, or try switching format / another link."
        )

    # 8b. Unsupported / Restricted Social URL (e.g., Facebook photo.php or friends-only post)
    if any(k in err for k in ["unsupported url", "no media files extracted"]):
        if platform == "facebook":
            return (
                "🔒 *Facebook Authentication Required*\n\n"
                "This Facebook post or photo cannot be extracted publicly because Facebook requires authentication for it "
                "(for example, a friend's post or private album).\n"
                "💡 *Tip:* Please send a *public Facebook post, public video, or public Reel* instead!"
            )
        return (
            f"⚠️ *Unsupported or Restricted {source_name} Link*\n\n"
            f"No downloadable public media was found at this {source_name} link (it may be private, removed, or require login).\n"
            "💡 *Tip:* Please send a direct link to a *public post, video, Reel, or photo*."
        )

    # 9. File Size Limit
    if any(k in err for k in ["exceeds limit", "exceeds_limit", "file too large"]):
        return (
            "⚠️ *File Too Large*\n\n"
            "The file exceeds Telegram's upload limits.\n"
            "💡 *Tip:* Try downloading in MP3 or 480p for a smaller file size."
        )

    # 10. Polished Generic Fallback (NO raw terminal text)
    return (
        "❌ *Download Failed*\n\n"
        "An unexpected error occurred while processing this link.\n"
        "💡 *Tip:* Please try again in a moment or try another link."
    )


def get_short_error_reason(exc: Union[Exception, str], platform: Optional[str] = None) -> str:
    """Returns a concise 2-4 word reason for playlist skip progress bars."""
    err = str(exc).lower()
    source_name = get_platform_display_name(platform) if platform else "YouTube"
    if any(k in err for k in ["live_stream_unsupported", "live stream"]):
        return "Live stream"
    if any(k in err for k in ["500", "502", "503", "504", "server error"]):
        return f"{source_name} server error"
    if any(k in err for k in ["unreachable", "errno 101", "timed out", "reset"]):
        return "Connection timeout"
    if any(k in err for k in ["age-restricted", "confirm your age"]):
        return "Age-restricted"
    if any(
        k in err
        for k in [
            "only available for registered users",
            "only available to registered users",
            "registered users",
            "account authentication is required",
            "quarantined subreddit",
            "private subreddit",
            "unable to access the reddit api",
            "without being logged-in",
            "login required",
            "media/set/?set=",
        ]
    ):
        return "Login required"
    if any(k in err for k in ["private", "removed", "unavailable"]):
        return "Video unavailable"
    if any(k in err for k in ["members-only", "join this channel"]):
        return "Members-only"
    if any(k in err for k in ["copyright", "country"]):
        return "Region-blocked"
    if any(k in err for k in ["format is not available"]):
        return "Format unavailable"
    if any(k in err for k in ["confirm you’re not a bot", "confirm you're not a bot", "bot verification", "429", "rate limit", "rate-limit"]):
        return "Bot verification required"
    return "Download error"


