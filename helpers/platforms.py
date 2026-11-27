"""Platform detection, URL normalization, SSRF guards, and compact callback key generation."""

import hashlib
import ipaddress
import re
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx

# Explicit social & media domains supported without exposing arbitrary SSRF targets.
SUPPORTED_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
    "instagram.com",
    "instagr.am",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "x.com",
    "twitter.com",
    "reddit.com",
    "redd.it",
    "threads.net",
    "threads.com",
    "twitch.tv",
    "vimeo.com",
    "soundcloud.com",
    "bandcamp.com",
    "pinterest.com",
    "pin.it",
    "snapchat.com",
    "dailymotion.com",
    "dai.ly",
    "bilibili.com",
    "b23.tv",
    "kick.com",
    "rumble.com",
    "streamable.com",
    "vk.com",
    "vkvideo.ru",
)

GENERIC_URL_REGEX = re.compile(r"(https?://[^\s<>\"']+)", re.IGNORECASE)

# Tracking query parameters safe to strip for canonical cache deduplication.
TRACKING_QUERY_PARAMS = {
    "si",
    "pp",
    "feature",
    "igshid",
    "igsh",
    "fbclid",
    "mibextid",
    "tt_from",
    "tt_medium",
    "_r",
    "_t",
    "_d",
    "u_code",
    "share_app_id",
    "share_link_id",
    "share_item_id",
    "sender_device",
    "sender_web_id",
    "is_from_webapp",
    "is_copy_url",
    "ref",
    "ref_src",
    "ref_url",
    "context",
    "rdt",
    "share_id",
    "rdid",
    "share_url",
    "_rdc",
    "_rdr",
}

AUDIO_FIRST_PLATFORMS = {"soundcloud", "bandcamp"}
MUSIC_FIRST_PLATFORMS = {"youtube", "soundcloud", "bandcamp"}
GALLERY_CAPABLE_PLATFORMS = {"instagram", "tiktok", "twitter", "reddit", "pinterest", "threads", "facebook"}
FIXED_VIDEO_QUALITY_PLATFORMS = {"tiktok", "instagram", "threads", "pinterest", "snapchat"}


def is_safe_public_url(url: str) -> bool:
    """Rejects non-HTTP(S) schemes and loopback/private/link-local hosts to prevent SSRF."""
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").strip().lower()
        if not host or host in ("localhost", "localhost.localdomain"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        except ValueError:
            # Hostname rather than literal IP; require at least one dot and non-.local TLD
            if "." not in host or host.endswith((".local", ".internal", ".localhost")):
                return False
        return True
    except Exception:
        return False


def _host_matches_domain(host: str, domain: str) -> bool:
    return host == domain or host.endswith(f".{domain}")


def is_supported_platform_url(url: str) -> bool:
    """Returns True if url is a safe public URL on a supported social/media platform."""
    if not is_safe_public_url(url):
        return False
    try:
        host = (urlparse(url).hostname or "").strip().lower()
        return any(_host_matches_domain(host, domain) for domain in SUPPORTED_DOMAINS)
    except Exception:
        return False


def extract_supported_url(text: str) -> Optional[str]:
    """Extracts the first supported public social/media URL from arbitrary message text."""
    if not text:
        return None
    for match in GENERIC_URL_REGEX.finditer(text):
        candidate = match.group(1).rstrip(".,!?:;)>\"'")
        if is_supported_platform_url(candidate):
            return candidate
    return None


def detect_platform(url: str) -> str:
    """Maps a URL to its normalized platform identifier."""
    if not url:
        return "other"
    try:
        host = (urlparse(url).hostname or "").strip().lower()
    except Exception:
        return "other"

    if _host_matches_domain(host, "youtube.com") or _host_matches_domain(host, "youtu.be"):
        return "youtube"
    if _host_matches_domain(host, "tiktok.com"):
        return "tiktok"
    if _host_matches_domain(host, "instagram.com") or _host_matches_domain(host, "instagr.am"):
        return "instagram"
    if _host_matches_domain(host, "facebook.com") or _host_matches_domain(host, "fb.watch") or _host_matches_domain(host, "fb.com"):
        return "facebook"
    if _host_matches_domain(host, "x.com") or _host_matches_domain(host, "twitter.com"):
        return "twitter"
    if _host_matches_domain(host, "reddit.com") or _host_matches_domain(host, "redd.it"):
        return "reddit"
    if _host_matches_domain(host, "threads.net") or _host_matches_domain(host, "threads.com"):
        return "threads"
    if _host_matches_domain(host, "twitch.tv"):
        return "twitch"
    if _host_matches_domain(host, "vimeo.com"):
        return "vimeo"
    if _host_matches_domain(host, "soundcloud.com"):
        return "soundcloud"
    if _host_matches_domain(host, "bandcamp.com"):
        return "bandcamp"
    if _host_matches_domain(host, "pinterest.com") or _host_matches_domain(host, "pin.it"):
        return "pinterest"
    if _host_matches_domain(host, "snapchat.com"):
        return "snapchat"
    if _host_matches_domain(host, "dailymotion.com") or _host_matches_domain(host, "dai.ly"):
        return "dailymotion"
    if _host_matches_domain(host, "bilibili.com") or _host_matches_domain(host, "b23.tv"):
        return "bilibili"
    return "other"


def normalize_media_url(url: str) -> str:
    """Strips tracking parameters and fragments for consistent multi-user cache hits."""
    try:
        parsed = urlparse(url.strip())
        platform = detect_platform(url)
        filtered_params = []
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.lower()
            if kl.startswith("utm_") or kl in TRACKING_QUERY_PARAMS:
                continue
            if platform == "twitter" and kl in ("s", "t"):
                continue
            filtered_params.append((k, v))

        netloc = parsed.netloc.lower()
        if platform == "facebook" and netloc in ("web.facebook.com", "m.facebook.com", "mbasic.facebook.com", "facebook.com"):
            netloc = "www.facebook.com"

        query_str = urlencode(sorted(filtered_params), doseq=True)
        path = parsed.path.rstrip("/") if parsed.path not in ("/", "") else parsed.path
        return urlunparse((
            parsed.scheme.lower(),
            netloc,
            path,
            "",
            query_str,
            "",
        ))
    except Exception:
        return url.strip()


def compute_media_key(url: str, youtube_video_id: Optional[str] = None) -> Optional[str]:
    """Returns YouTube 11-char ID when available, else deterministic 18-char URL hash key.

    Keeping keys <= 18 characters ensures Telegram callback_data stays well below 64 bytes.
    """
    if youtube_video_id:
        return youtube_video_id
    if not url:
        return None
    canonical = normalize_media_url(url)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"m_{digest}"


def is_audio_first_url(url: str) -> bool:
    """Determines Smart Auto default (Audio vs Video) from platform & URL shape."""
    platform = detect_platform(url)
    if platform in AUDIO_FIRST_PLATFORMS:
        return True
    if platform == "youtube":
        lowered = url.lower()
        if "/shorts/" in lowered:
            return False
        return True
    # Social reels, TikTok, Instagram, Facebook, X, Reddit, Twitch, Vimeo default to Video
    return False


def is_youtube_watch_prompt_url(url: str) -> bool:
    """Returns True for standard YouTube watch URLs that offer an Audio vs Video choice in Smart Auto."""
    if detect_platform(url) != "youtube":
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        path = (parsed.path or "").lower()
        if host == "music.youtube.com" or "/shorts/" in path:
            return False
        return True
    except Exception:
        return False


def is_gallery_capable_platform(platform: str) -> bool:
    """Returns True if platform frequently hosts photo posts or carousels."""
    return platform in GALLERY_CAPABLE_PLATFORMS


def supports_resolution_selection(platform: str) -> bool:
    """Returns True if platform exposes multiple selectable video resolutions (480p/720p/1080p)."""
    return platform not in FIXED_VIDEO_QUALITY_PLATFORMS


def is_music_platform(platform: str) -> bool:
    """Returns True if tracks should query iTunes/Deezer music metadata databases for cover art."""
    return platform in MUSIC_FIRST_PLATFORMS


def is_unsupported_facebook_story_url(url: str) -> bool:
    """Returns True for ephemeral Facebook Stories (/stories/...) unsupported by public extractors."""
    if detect_platform(url) != "facebook":
        return False
    try:
        path = (urlparse(url).path or "").strip().lower()
        return path == "/stories" or path.startswith("/stories/")
    except Exception:
        return False


def get_platform_display_name(platform: str) -> str:
    """Human-friendly display name for status cards and error messages."""
    labels = {
        "youtube": "YouTube",
        "tiktok": "TikTok",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "twitter": "X / Twitter",
        "reddit": "Reddit",
        "threads": "Threads",
        "twitch": "Twitch",
        "vimeo": "Vimeo",
        "soundcloud": "SoundCloud",
        "bandcamp": "Bandcamp",
        "pinterest": "Pinterest",
        "snapchat": "Snapchat",
        "dailymotion": "Dailymotion",
        "bilibili": "Bilibili",
    }
    return labels.get(platform, "Media")


SHORTLINK_DOMAINS = (
    "vm.tiktok.com",
    "vt.tiktok.com",
    "instagr.am",
    "fb.watch",
    "pin.it",
    "t.co",
    "redd.it",
    "dai.ly",
    "b23.tv",
)


def is_shortlink_url(url: str) -> bool:
    """Returns True if url is a social shortlink or share-redirect URL needing resolution."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        if any(_host_matches_domain(host, d) for d in SHORTLINK_DOMAINS):
            return True
        path = (parsed.path or "").lower()
        if _host_matches_domain(host, "instagram.com") and (path == "/share" or path.startswith("/share/")):
            return True
        if _host_matches_domain(host, "tiktok.com") and path.startswith("/t/"):
            return True
        if (_host_matches_domain(host, "facebook.com") or _host_matches_domain(host, "fb.com")) and path.startswith("/share/"):
            return True
        if _host_matches_domain(host, "reddit.com") and "/s/" in path:
            return True
        return False
    except Exception:
        return False


def _is_login_redirect_target(url: str) -> bool:
    """Returns True if a redirect landed on a platform login gate rather than canonical media."""
    try:
        path = (urlparse(url).path or "").strip().lower()
        return path.startswith(("/accounts/login", "/account/login", "/login"))
    except Exception:
        return False


def normalize_facebook_host(url: str) -> str:
    """Normalizes mobile/web Facebook hosts to www.facebook.com for extractor compatibility."""
    try:
        parsed = urlparse(url)
        if parsed.netloc.lower() in ("web.facebook.com", "m.facebook.com", "mbasic.facebook.com", "facebook.com"):
            return urlunparse((parsed.scheme, "www.facebook.com", parsed.path, parsed.params, parsed.query, parsed.fragment))
    except Exception:
        pass
    return url


async def resolve_and_validate_redirect(
    url: str, timeout: float = 4.0, max_hops: int = 5
) -> str:
    """Safely resolves shortlink/share redirects hop-by-hop while rejecting SSRF targets."""
    if not is_safe_public_url(url):
        raise ValueError(f"Unsafe URL blocked: {url}")
    if not is_shortlink_url(url):
        return normalize_facebook_host(url)

    current = url
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, headers=headers) as client:
            for _ in range(max_hops):
                resp = await client.head(current)
                location = resp.headers.get("location") if resp.status_code in (301, 302, 303, 307, 308) else None
                if not location and callable(getattr(client, "get", None)):
                    # Some share links (Instagram/TikTok/Facebook) ignore HEAD and only 302 on GET
                    resp_get = await client.get(current)
                    if getattr(resp_get, "status_code", None) in (301, 302, 303, 307, 308):
                        location = getattr(resp_get, "headers", {}).get("location")
                if not location:
                    break
                next_url = urljoin(current, location)
                if not is_safe_public_url(next_url):
                    raise ValueError(f"Unsafe redirect target blocked: {next_url}")
                if _is_login_redirect_target(next_url):
                    break
                current = next_url
    except ValueError:
        raise
    except Exception:
        return normalize_facebook_host(current)
    return normalize_facebook_host(current)
