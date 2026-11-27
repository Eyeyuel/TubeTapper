"""Fallback gallery & photo-carousel downloader powered by gallery-dl."""

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import httpx
import yt_dlp

from helpers.antibot import domain_guard, get_impersonate_targets
from helpers.logger import setup_logger
from helpers.platforms import detect_platform, is_gallery_capable_platform, is_safe_public_url

logger = setup_logger("gallery")

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}

GALLERY_FALLBACK_TRIGGERS = (
    "no video formats found",
    "no video found",
    "no video could be found",
    "no media found",
    "there is no video in this post",
    "requested format is not available",
    "no video in this post",
    "this post contains only images",
    "multi_item_carousel",
    "unsupported url",
)


def _find_gallery_dl_bin() -> Optional[str]:
    """Locates the gallery-dl executable in the active virtualenv or system PATH."""
    venv_candidate = Path(sys.executable).resolve().parent / "gallery-dl"
    if venv_candidate.exists() and venv_candidate.is_file():
        return str(venv_candidate)
    return shutil.which("gallery-dl")


def should_try_gallery_fallback(platform: str, exc: Any) -> bool:
    """Returns True if yt-dlp likely rejected an image post/carousel on a gallery platform."""
    if not is_gallery_capable_platform(platform):
        return False
    err = str(exc).lower()
    return any(trigger in err for trigger in GALLERY_FALLBACK_TRIGGERS)


def _build_gallery_command(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 10,
    max_file_size_mb: int = 50,
) -> List[str]:
    """Builds the bounded gallery-dl CLI argument list."""
    gallery_bin = _find_gallery_dl_bin()
    if not gallery_bin:
        raise FileNotFoundError("gallery-dl executable not found in environment")

    output_dir.mkdir(parents=True, exist_ok=True)
    cmd: List[str] = [
        gallery_bin,
        "--quiet",
        "--no-mtime",
        "-D",
        str(output_dir),
        "--range",
        f"1-{max(1, min(max_items, 20))}",
        "--filesize-max",
        f"{max_file_size_mb}M",
        "-o",
        "extractor.sleep-request=1",
    ]
    if cookies_file and Path(cookies_file).exists():
        cmd.extend(["--cookies", str(cookies_file)])
    if proxy:
        cmd.extend(["--proxy", str(proxy)])
    cmd.append(url)
    return cmd


def _collect_gallery_results(url: str, output_dir: Path, max_items: int = 10) -> Dict[str, Any]:
    """Collects downloaded image and video paths produced by gallery-dl."""
    platform = detect_platform(url)
    files = sorted(
        (
            p
            for p in output_dir.rglob("*")
            if p.is_file() and p.stat().st_size > 0
            and p.suffix.lower() in (IMAGE_EXTENSIONS | VIDEO_EXTENSIONS)
        ),
        key=lambda p: p.name,
    )[:max_items]

    if not files:
        raise FileNotFoundError(f"No media files extracted by gallery-dl for {url}")

    images = [str(p) for p in files if p.suffix.lower() in IMAGE_EXTENSIONS]
    videos = [str(p) for p in files if p.suffix.lower() in VIDEO_EXTENSIONS]

    return {
        "platform": platform,
        "media_paths": [str(p) for p in files],
        "images": images,
        "videos": videos,
    }


def download_gallery_media_sync(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 10,
    max_file_size_mb: int = 50,
    timeout: float = 45.0,
) -> Dict[str, Any]:
    """Synchronously downloads image posts, carousels, or fallback social videos via gallery-dl."""
    cmd = _build_gallery_command(
        url=url,
        output_dir=output_dir,
        cookies_file=cookies_file,
        proxy=proxy,
        max_items=max_items,
        max_file_size_mb=max_file_size_mb,
    )
    try:
        res = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"gallery-dl timed out after {timeout:.0f}s for {url}") from exc

    if res.returncode != 0:
        err_msg = res.stderr.decode("utf-8", errors="replace").strip() if res.stderr else "gallery-dl failed"
        raise RuntimeError(f"gallery-dl exited with code {res.returncode}: {err_msg[:240]}")

    return _collect_gallery_results(url, output_dir, max_items=max_items)


async def download_gallery_media(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 10,
    max_file_size_mb: int = 50,
    timeout: float = 45.0,
) -> Dict[str, Any]:
    """Downloads image posts or carousels using gallery-dl with strict timeout and bounds."""
    cmd = _build_gallery_command(
        url=url,
        output_dir=output_dir,
        cookies_file=cookies_file,
        proxy=proxy,
        max_items=max_items,
        max_file_size_mb=max_file_size_mb,
    )

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise TimeoutError(f"gallery-dl timed out after {timeout:.0f}s for {url}")

    if proc.returncode != 0:
        err_msg = stderr_bytes.decode("utf-8", errors="replace").strip() if stderr_bytes else "gallery-dl failed"
        raise RuntimeError(f"gallery-dl exited with code {proc.returncode}: {err_msg[:240]}")

    return _collect_gallery_results(url, output_dir, max_items=max_items)


def _select_entry_video_urls(entry: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Extracts best progressive MP4 URL or (video_only, audio_only) DASH URLs from an entry."""
    formats = entry.get("formats")
    if not isinstance(formats, list):
        return None, None, None

    progressive: List[Tuple[int, str]] = []
    video_only: List[Tuple[int, str]] = []
    audio_only: List[Tuple[float, str]] = []

    for fmt in formats:
        if not isinstance(fmt, dict):
            continue
        f_url = fmt.get("url")
        if not isinstance(f_url, str) or not is_safe_public_url(f_url):
            continue
        lower_clean = f_url.split("?", 1)[0].lower()
        ext = str(fmt.get("ext") or "").lower()
        if lower_clean.endswith((".m3u8", ".mpd")) or ext in ("m3u8", "mpd"):
            continue

        vcodec = str(fmt.get("vcodec") or "").lower()
        acodec = str(fmt.get("acodec") or "").lower()
        fmt_id = str(fmt.get("format_id") or "").lower()
        score = int(fmt.get("height") or 0) * int(fmt.get("width") or 1)

        if vcodec == "none" and acodec != "none":
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
            audio_only.append((abr, f_url))
        elif acodec == "none" and vcodec != "none":
            video_only.append((score, f_url))
        elif fmt_id.startswith("dash-") and acodec in ("", "none"):
            video_only.append((score, f_url))
        elif vcodec != "none":
            progressive.append((score, f_url))

    best_prog = max(progressive, key=lambda x: x[0])[1] if progressive else None
    best_vid = max(video_only, key=lambda x: x[0])[1] if video_only else None
    best_aud = max(audio_only, key=lambda x: x[0])[1] if audio_only else None
    return best_prog, best_vid, best_aud


def _select_entry_image_url(entry: Dict[str, Any]) -> Optional[str]:
    """Selects highest-resolution safe thumbnail/image URL from a yt-dlp entry."""
    thumbs = entry.get("thumbnails")
    best_url: Optional[str] = None
    best_area = -1
    if isinstance(thumbs, list):
        for t in thumbs:
            if not isinstance(t, dict):
                continue
            t_url = t.get("url")
            if not isinstance(t_url, str) or not is_safe_public_url(t_url):
                continue
            area = int(t.get("width") or 0) * int(t.get("height") or 0)
            if area >= best_area:
                best_area = area
                best_url = t_url
    if best_url:
        return best_url
    fallback = entry.get("thumbnail") or entry.get("url")
    if isinstance(fallback, str) and is_safe_public_url(fallback):
        return fallback
    return None


def _download_cdn_asset_sync(
    asset_url: str,
    dest_path: Path,
    headers: Optional[Dict[str, str]],
    proxy: Optional[str],
    max_bytes: int,
    expect_image: bool = False,
) -> Path:
    """Downloads a single CDN media file safely within size bounds, validating redirects per hop."""
    if not is_safe_public_url(asset_url):
        raise ValueError("Unsafe asset URL blocked")

    client_kwargs: Dict[str, Any] = {
        "timeout": 30.0,
        "follow_redirects": False,
        "headers": headers or {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
    }
    if proxy:
        client_kwargs["proxy"] = proxy

    total = 0
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    current_url = asset_url
    with httpx.Client(**client_kwargs) as client:
        for _ in range(4):
            with client.stream("GET", current_url) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError("Empty redirect target")
                    next_url = urljoin(current_url, location)
                    if not is_safe_public_url(next_url):
                        raise ValueError("Unsafe redirected asset URL blocked")
                    current_url = next_url
                    continue
                resp.raise_for_status()
                with open(dest_path, "wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"Asset exceeds {max_bytes // (1024 * 1024)}MB limit")
                        fh.write(chunk)
                break

    if total == 0:
        dest_path.unlink(missing_ok=True)
        raise FileNotFoundError(f"Empty asset response from {asset_url}")

    if expect_image:
        head = dest_path.read_bytes()[:12]
        if (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP") or dest_path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                jpg_path = dest_path.with_suffix(".jpg")
                conv_target = jpg_path if jpg_path != dest_path else dest_path.with_suffix(".converted.jpg")
                res = subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(dest_path), "-q:v", "2", str(conv_target)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=15,
                )
                if res.returncode == 0 and conv_target.exists() and conv_target.stat().st_size > 0:
                    if conv_target != jpg_path:
                        conv_target.replace(jpg_path)
                    if jpg_path != dest_path:
                        dest_path.unlink(missing_ok=True)
                    return jpg_path

    return dest_path


def download_carousel_via_ytdlp_sync(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 20,
    max_file_size_mb: int = 50,
) -> Dict[str, Any]:
    """Downloads mixed photo/video social carousels via yt-dlp web GraphQL extraction (no-formats-safe)."""
    platform = detect_platform(url)
    output_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = max(1, max_file_size_mb) * 1024 * 1024

    targets = get_impersonate_targets(platform) if platform != "youtube" else []
    attempts = max(1, min(2, len(targets)))
    info: Optional[Dict[str, Any]] = None
    last_exc: Optional[Exception] = None

    domain_guard.wait_for_slot(platform, min_interval_sec=1.2, has_proxy_pool=bool(proxy))
    for attempt in range(attempts):
        opts: Dict[str, Any] = {
            "skip_download": True,
            "extract_flat": False,
            "ignore_no_formats_error": True,
            "noplaylist": False,
            "quiet": True,
            "no_warnings": True,
            "js_runtimes": {"node": {}},
        }
        if cookies_file and Path(cookies_file).exists():
            opts["cookiefile"] = str(cookies_file)
        if proxy:
            opts["proxy"] = str(proxy)
        if targets:
            opts["impersonate"] = targets[attempt % len(targets)]

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info:
                domain_guard.record_success(platform)
                break
        except Exception as exc:
            last_exc = exc

    if not info:
        if last_exc:
            raise last_exc
        raise FileNotFoundError(f"No carousel metadata extracted for {url}")

    raw_entries = info.get("entries") if isinstance(info.get("entries"), list) else [info]
    entries = [e for e in raw_entries if isinstance(e, dict)][: max(1, min(max_items, 20))]
    base_headers = info.get("http_headers") if isinstance(info.get("http_headers"), dict) else None
    ffmpeg_bin = shutil.which("ffmpeg")

    for idx, entry in enumerate(entries, start=1):
        slide_headers = entry.get("http_headers") if isinstance(entry.get("http_headers"), dict) else base_headers
        prog_url, vid_only_url, aud_only_url = _select_entry_video_urls(entry)
        slide_id = str(entry.get("id") or f"item{idx}").replace("/", "_")[:24]

        try:
            if prog_url:
                _download_cdn_asset_sync(
                    prog_url,
                    output_dir / f"{idx:03d}_{slide_id}.mp4",
                    headers=slide_headers,
                    proxy=proxy,
                    max_bytes=max_bytes,
                    expect_image=False,
                )
            elif vid_only_url and aud_only_url and ffmpeg_bin:
                v_tmp = output_dir / f".{idx:03d}_v.mp4"
                a_tmp = output_dir / f".{idx:03d}_a.m4a"
                out_mp4 = output_dir / f"{idx:03d}_{slide_id}.mp4"
                try:
                    _download_cdn_asset_sync(vid_only_url, v_tmp, headers=slide_headers, proxy=proxy, max_bytes=max_bytes)
                    _download_cdn_asset_sync(aud_only_url, a_tmp, headers=slide_headers, proxy=proxy, max_bytes=max_bytes)
                    mux = subprocess.run(
                        [ffmpeg_bin, "-y", "-i", str(v_tmp), "-i", str(a_tmp), "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=60,
                    )
                    if mux.returncode != 0 or not out_mp4.exists():
                        out_mp4.unlink(missing_ok=True)
                        shutil.move(str(v_tmp), str(out_mp4))
                finally:
                    v_tmp.unlink(missing_ok=True)
                    a_tmp.unlink(missing_ok=True)
            elif vid_only_url:
                _download_cdn_asset_sync(
                    vid_only_url,
                    output_dir / f"{idx:03d}_{slide_id}.mp4",
                    headers=slide_headers,
                    proxy=proxy,
                    max_bytes=max_bytes,
                )
            else:
                img_url = _select_entry_image_url(entry)
                if img_url:
                    _download_cdn_asset_sync(
                        img_url,
                        output_dir / f"{idx:03d}_{slide_id}.jpg",
                        headers=slide_headers,
                        proxy=proxy,
                        max_bytes=max_bytes,
                        expect_image=True,
                    )
        except Exception as slide_exc:
            logger.debug(f"Carousel slide {idx} skipped for {url}: {slide_exc}")

    return _collect_gallery_results(url, output_dir, max_items=max_items)


async def download_carousel_via_ytdlp(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 20,
    max_file_size_mb: int = 50,
    timeout: float = 75.0,
) -> Dict[str, Any]:
    """Async wrapper for yt-dlp photo/video carousel extraction."""
    return await asyncio.wait_for(
        asyncio.to_thread(
            download_carousel_via_ytdlp_sync,
            url,
            output_dir,
            cookies_file,
            proxy,
            max_items,
            max_file_size_mb,
        ),
        timeout=timeout,
    )


async def extract_gallery_or_carousel(
    url: str,
    output_dir: Path,
    cookies_file: Optional[str] = None,
    proxy: Optional[str] = None,
    max_items: int = 20,
    max_file_size_mb: int = 50,
    primary_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    """Extracts photo/video carousels via gallery-dl first, falling back to yt-dlp web extraction on 401/errors."""
    loader = primary_fn or download_gallery_media
    try:
        return await loader(
            url=url,
            output_dir=output_dir,
            cookies_file=cookies_file,
            proxy=proxy,
            max_items=max_items,
            max_file_size_mb=max_file_size_mb,
        )
    except Exception as primary_exc:
        if detect_platform(url) == "facebook":
            # yt-dlp's FacebookIE only extracts video metadata, not Facebook photo albums
            raise primary_exc
        logger.info(
            f"Primary gallery extractor unavailable for {url} ({primary_exc}); trying yt-dlp carousel fallback."
        )
        shutil.rmtree(output_dir, ignore_errors=True)
        return await download_carousel_via_ytdlp(
            url=url,
            output_dir=output_dir,
            cookies_file=cookies_file,
            proxy=proxy,
            max_items=max_items,
            max_file_size_mb=max_file_size_mb,
        )
