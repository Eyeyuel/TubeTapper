"""Audio downloader and playlist processing module using yt-dlp and ffmpeg for the YouTube to Telegram Music Downloader Bot."""

import asyncio
import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlparse

import yt_dlp

from config import AppConfig, config as global_config
from helpers.artwork import embed_metadata_and_artwork_to_mp3, resolve_album_art
from helpers.logger import setup_logger
from helpers.proxy_manager import proxy_manager
from helpers.title_cleaner import clean_music_title, parse_title_and_artist

logger = setup_logger("downloader")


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
        """Accurately detects if a URL is a YouTube playlist or Radio Mix."""
        if not url:
            return False
        try:
            parsed = urlparse(url)
            netloc = parsed.netloc.lower()
            if "youtube.com" not in netloc and "youtu.be" not in netloc:
                return False

            # Explicit /playlist endpoint
            if "/playlist" in parsed.path:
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

    def _apply_network_options(self, opts: Dict[str, Any], is_video: bool = False) -> Dict[str, Any]:
        """Injects cookies file, rotating proxy settings, and anti-bot mobile player clients."""
        # 1. Automatic cookie discovery
        if self.config.youtube_cookies_file and Path(self.config.youtube_cookies_file).exists():
            opts["cookiefile"] = str(self.config.youtube_cookies_file)
        elif Path("/app/cookies.txt").exists():
            opts["cookiefile"] = "/app/cookies.txt"
        elif Path("cookies.txt").exists():
            opts["cookiefile"] = "cookies.txt"

        # 2. Proxy configuration
        active_proxy = proxy_manager.get_proxy() or self.config.youtube_proxy
        if active_proxy:
            opts["proxy"] = str(active_proxy)

        # 3. Bypass YouTube bot verification / 429 sign-in via adaptive player clients
        extractor_args = opts.setdefault("extractor_args", {})
        youtube_args = extractor_args.setdefault("youtube", {})
        if "player_client" not in youtube_args:
            if is_video:
                youtube_args["player_client"] = ["android", "web", "ios"]
            else:
                youtube_args["player_client"] = ["android", "ios"]

        # 4. Explicitly register Node.js runtime for challenge solving & CDN handshakes
        if "js_runtimes" not in opts:
            opts["js_runtimes"] = {"node": {}}

        return opts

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
        vid_id = self.extract_video_id(url)
        oembed_data = None
        if vid_id:
            # Sub-second title & artist retrieval via public unthrottled endpoint
            oembed_data = self.fetch_youtube_oembed(url)

        ydl_opts = {
            "skip_download": True,
            "extract_flat": True,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        ydl_opts = self._apply_network_options(ydl_opts)
        extractor_args = ydl_opts.setdefault("extractor_args", {})
        youtube_args = extractor_args.setdefault("youtube", {})
        # Target single lightweight client for metadata to eliminate multi-client delay
        youtube_args["player_client"] = ["android"]

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(url, download=False)
            except Exception as e:
                logger.warning(f"Failed to extract info via yt-dlp for {url}: {e}")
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

            raw_title = info.get("title") or (oembed_data.get("title") if oembed_data else "Unknown Title")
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

            duration = int(info.get("duration") or 0)
            thumbnail_url = info.get("thumbnail") or (oembed_data.get("thumbnail_url") if oembed_data else None)
            webpage_url = info.get("webpage_url", url)
            is_live = bool(info.get("is_live", False))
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
        target_url, is_radio, playlist_id = self.normalize_playlist_url(url)

        ydl_opts = {
            "skip_download": True,
            "extract_flat": "in_playlist",
            "quiet": True,
            "no_warnings": True,
        }
        if is_radio:
            ydl_opts["playlist_items"] = f"1-{self.config.max_playlist_tracks}"

        ydl_opts = self._apply_network_options(ydl_opts)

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
                video_id = entry.get("id") or ""
                video_url = entry.get("url")
                if not video_url and video_id:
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
                "title": info.get("title", "YouTube Playlist"),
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

    def download_audio(
        self,
        url: str,
        output_dir: Optional[Union[str, Path]] = None,
        audio_format: Optional[str] = None,
        bitrate: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Downloads audio stream, converts to MP3 or native M4A, embeds thumbnail, and returns metadata."""
        if output_dir:
            target_dir = Path(output_dir).resolve()
        else:
            import os
            target_dir = self.download_dir / f"worker_{os.getpid()}"
            
        target_dir.mkdir(parents=True, exist_ok=True)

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
            postprocessors = []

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

        ydl_opts = {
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
            "noplaylist": True,
        }
        ydl_opts = self._apply_network_options(ydl_opts, is_video=(target_ext == "mp4"))

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(url, download=True)
            except Exception as e:
                logger.error(f"Failed to download audio for {url}: {e}")
                raise

            if not info:
                raise ValueError(f"Download failed for {url}")

            video_id = info.get("id", "")
            raw_title = info.get("title", "Unknown Title")
            raw_artist = (
                info.get("artist")
                or info.get("creator")
                or info.get("uploader")
                or "Unknown Artist"
            )
            display_title, artist, song_name = parse_title_and_artist(
                raw_title, raw_artist
            )
            duration = int(info.get("duration") or 0)

            # Locate the output media file
            audio_path = target_dir / f"{video_id}.{target_ext}"
            if not audio_path.exists():
                # Fallback: check for any audio/video file matching video_id in the directory
                candidates = list(target_dir.glob(f"*{video_id}*.{target_ext}"))
                if candidates:
                    audio_path = candidates[0]
                else:
                    candidates_all = list(target_dir.glob(f"*{video_id}*.*"))
                    audio_candidates = [
                        c for c in candidates_all if c.suffix in [".mp3", ".m4a", ".opus", ".mp4", ".mkv", ".webm"]
                    ]
                    if audio_candidates:
                        audio_path = audio_candidates[0]
                    else:
                        raise FileNotFoundError(f"Expected media file not found in {target_dir}")

            file_size = audio_path.stat().st_size

            # Locate any local candidate thumbnail left by yt-dlp on disk
            local_candidate_thumb = None
            for ext in [".jpg", ".jpeg", ".webp", ".png"]:
                candidate = target_dir / f"{video_id}{ext}"
                if candidate.exists():
                    local_candidate_thumb = candidate
                    break

            # Resolve best square cover/album artwork (iTunes -> Deezer -> Local -> YouTube Crop)
            thumb_target = target_dir / f"{video_id}_thumb.jpg"
            youtube_thumb_url = info.get("thumbnail")
            thumbnail_path = resolve_album_art(
                artist=artist,
                song_name=song_name,
                youtube_thumb_url=youtube_thumb_url,
                mp3_path=audio_path,
                output_thumb_path=thumb_target,
                fallback_thumb_path=local_candidate_thumb,
            )

            # Embed ID3 tags and square cover art into MP3 files
            if target_ext == "mp3" and thumbnail_path and Path(thumbnail_path).exists():
                embed_metadata_and_artwork_to_mp3(
                    mp3_path=audio_path,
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


def format_download_error(exc: Union[Exception, str]) -> str:
    """Formats raw yt-dlp, ffmpeg, or network exceptions into user-friendly Telegram markdown."""
    err = str(exc).lower()

    # 1. Age-Restricted Content (Check before general sign-in checks)
    if any(k in err for k in ["confirm your age", "age-restricted", "inappropriate for some users"]):
        return (
            "🔞 *Age-Restricted Track*\n\n"
            "This track is age-restricted on YouTube and requires account authentication to download."
        )

    # 2. Bot Verification & Captcha
    if any(k in err for k in ["confirm you’re not a bot", "confirm you're not a bot", "not a bot", "bot verification"]):
        return (
            "🛡 *Download Blocked by YouTube*\n\n"
            "YouTube is temporarily requesting bot verification for this track.\n"
            "💡 *Tip:* Please try another link or select a different format."
        )

    # 3. Server Errors (HTTP 500, 502, 503, 504)
    if any(k in err for k in ["http error 500", "http error 502", "http error 503", "http error 504", "internal server error", "service unavailable"]):
        return (
            "⚠️ *YouTube Server Issue*\n\n"
            "YouTube's media servers returned a temporary server error (HTTP 500).\n"
            "💡 *Tip:* Please try downloading this track again in a moment."
        )

    # 4. Connection & Network Timeouts
    if any(k in err for k in ["network is unreachable", "errno 101", "connection reset", "remotedisconnected", "timed out", "timeouterror", "name resolution"]):
        return (
            "📡 *Connection Timeout*\n\n"
            "Lost connection to media servers during download.\n"
            "💡 *Tip:* Please check back and try again shortly."
        )

    # 5. Private or Deleted Content
    if any(k in err for k in ["private video", "this video has been removed", "video unavailable", "deleted by the uploader"]):
        return (
            "🔒 *Video Unavailable*\n\n"
            "This video is private, removed, or no longer accessible on YouTube."
        )

    # 6. Members-Only / Paid Content
    if any(k in err for k in ["join this channel", "members-only", "payment required"]):
        return (
            "👑 *Members-Only Content*\n\n"
            "This track requires a YouTube channel membership to access."
        )

    # 7. Copyright & Region Restrictions
    if any(k in err for k in ["not available in your country", "available in your country", "copyright grounds", "contains content from", "who has blocked it", "blocked in your country"]):
        return (
            "🌍 *Region Restricted*\n\n"
            "This video is blocked in our server's region due to copyright or geographic licensing."
        )

    # 8. Format Unavailable
    if any(k in err for k in ["requested format is not available", "no video formats found"]):
        return (
            "🎬 *Format Unavailable*\n\n"
            "The requested quality format is not available for this track.\n"
            "💡 *Tip:* Try downloading in MP3 audio or 480p video."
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
        "An unexpected error occurred while processing this track.\n"
        "💡 *Tip:* Please try again in a moment or try another search result."
    )


def get_short_error_reason(exc: Union[Exception, str]) -> str:
    """Returns a concise 2-4 word reason for playlist skip progress bars."""
    err = str(exc).lower()
    if any(k in err for k in ["500", "502", "503", "504", "server error"]):
        return "YouTube server error"
    if any(k in err for k in ["unreachable", "errno 101", "timed out", "reset"]):
        return "Connection timeout"
    if any(k in err for k in ["age-restricted", "confirm your age"]):
        return "Age-restricted"
    if any(k in err for k in ["private", "removed", "unavailable"]):
        return "Video unavailable"
    if any(k in err for k in ["members-only", "join this channel"]):
        return "Members-only"
    if any(k in err for k in ["copyright", "country"]):
        return "Region-blocked"
    if any(k in err for k in ["format is not available"]):
        return "Format unavailable"
    if any(k in err for k in ["confirm you’re not a bot", "confirm you're not a bot", "bot verification"]):
        return "Bot verification required"
    return "Download error"


