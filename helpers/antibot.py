"""Multi-platform anti-bot defense: cookie pool rotation, TLS impersonation, and distributed cooldowns."""

import inspect
import itertools
import random
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from helpers.logger import setup_logger
from helpers.metrics import metrics

logger = setup_logger("antibot")

try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    import curl_cffi  # noqa: F401
    IMPERSONATE_AVAILABLE = True
except Exception:
    ImpersonateTarget = None
    IMPERSONATE_AVAILABLE = False

IMPERSONATE_PLATFORMS = {
    "tiktok",
    "instagram",
    "twitter",
    "reddit",
    "facebook",
    "threads",
    "pinterest",
    "snapchat",
    "other",
}

BOT_OR_RATE_LIMIT_KEYWORDS = (
    "confirm you’re not a bot",
    "confirm you're not a bot",
    "sign in to confirm",
    "http error 429",
    "too many requests",
    "rate-limit",
    "rate limit",
    "login required",
    "challenge_required",
    "please wait a few minutes",
    "http error 403",
    "cloudflare",
)

TRANSIENT_PROXY_RETRY_KEYWORDS = BOT_OR_RATE_LIMIT_KEYWORDS + (
    "timed out",
    "timeouterror",
    "connection reset",
    "remotedisconnected",
    "network is unreachable",
    "proxy",
)


def is_bot_or_rate_limit_error(exc: Any) -> bool:
    """Returns True if an exception indicates upstream bot challenge or rate-limiting."""
    err = str(exc).lower()
    return any(keyword in err for keyword in BOT_OR_RATE_LIMIT_KEYWORDS)


def should_retry_with_next_proxy(exc: Any) -> bool:
    """Returns True when an upstream error warrants cooling down the active proxy and rotating."""
    err = str(exc).lower()
    return any(keyword in err for keyword in TRANSIENT_PROXY_RETRY_KEYWORDS)


class CookiePoolManager:
    """Rotates multiple Netscape cookie files per platform with per-cookie cooldowns."""

    def __init__(self, cooldown_seconds: int = 300) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._lock = threading.Lock()
        self._iterators: Dict[str, Any] = {}
        self._cached_pools: Dict[str, List[str]] = {}
        self._cooldowns: Dict[str, float] = {}

    def _discover_pool(self, platform: str, cfg: Any) -> List[str]:
        """Collects deduplicated existing cookie files for a platform in priority order."""
        candidates: List[str] = []

        multi_attr_map = {
            "youtube": "youtube_cookies_files",
            "instagram": "instagram_cookies_files",
            "tiktok": "tiktok_cookies_files",
            "facebook": "facebook_cookies_files",
            "twitter": "twitter_cookies_files",
        }
        single_attr_map = {
            "youtube": "youtube_cookies_file",
            "instagram": "instagram_cookies_file",
            "tiktok": "tiktok_cookies_file",
            "facebook": "facebook_cookies_file",
            "twitter": "twitter_cookies_file",
        }

        # 1. Explicit comma-separated pool env (e.g. INSTAGRAM_COOKIES_FILES)
        multi_attr = multi_attr_map.get(platform)
        if multi_attr:
            raw_list = getattr(cfg, multi_attr, None)
            if isinstance(raw_list, str) and raw_list.strip():
                for part in raw_list.replace("\n", ",").split(","):
                    cleaned = part.strip()
                    if cleaned and Path(cleaned).exists():
                        candidates.append(cleaned)

        # 2. Explicit single-file env (e.g. INSTAGRAM_COOKIES_FILE)
        single_attr = single_attr_map.get(platform)
        if single_attr:
            configured = getattr(cfg, single_attr, None)
            if configured and Path(configured).exists():
                candidates.append(str(configured))

        # 3. Auto-discovered platform-specific cookie files (cookies_<platform>.txt & cookies_<platform>_*.txt)
        if platform and platform != "other":
            for base_dir in (Path("/app"), Path(".")):
                exact = base_dir / f"cookies_{platform}.txt"
                if exact.exists():
                    candidates.append(str(exact))
                for matched in sorted(base_dir.glob(f"cookies_{platform}_*.txt")):
                    if matched.is_file():
                        candidates.append(str(matched))

        # 4. Generic fallback only if no platform-specific cookies were configured
        if not candidates:
            generic_configured = getattr(cfg, "cookies_file", None) or getattr(cfg, "youtube_cookies_file", None)
            if generic_configured and Path(generic_configured).exists():
                candidates.append(str(generic_configured))
            for fallback in (Path("/app/cookies.txt"), Path("cookies.txt")):
                if fallback.exists():
                    candidates.append(str(fallback))

        deduped: List[str] = []
        seen = set()
        for item in candidates:
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        return deduped

    def total_cookies(self, platform: str, cfg: Any) -> int:
        """Returns number of available cookie files discovered for the platform."""
        return len(self._discover_pool(platform, cfg))

    def get_cookie(self, platform: str, cfg: Any) -> Optional[str]:
        """Returns the next healthy non-cooled cookie file path for a platform."""
        pool = self._discover_pool(platform, cfg)
        if not pool:
            return None

        with self._lock:
            cache_sig = "|".join(pool)
            prev_pool = self._cached_pools.get(platform)
            if prev_pool != pool:
                self._cached_pools[platform] = pool
                self._iterators[platform] = itertools.cycle(pool)

            iterator = self._iterators[platform]
            now = time.monotonic()
            for _ in range(len(pool)):
                candidate = next(iterator)
                if now >= self._cooldowns.get(f"{platform}:{candidate}", 0.0):
                    return candidate
            return next(iterator)

    def report_failure(self, platform: str, cookie_path: Optional[str]) -> None:
        """Places a flagged/rate-limited cookie file into temporary cooldown."""
        if not cookie_path:
            return
        with self._lock:
            self._cooldowns[f"{platform}:{cookie_path}"] = time.monotonic() + self.cooldown_seconds
            logger.warning(
                f"Cookie '{Path(cookie_path).name}' for {platform} placed into {self.cooldown_seconds}s cooldown."
            )

    def report_success(self, platform: str, cookie_path: Optional[str]) -> None:
        """Clears cooldown on a working cookie file."""
        if not cookie_path:
            return
        with self._lock:
            self._cooldowns.pop(f"{platform}:{cookie_path}", None)

    def reset(self) -> None:
        """Resets pool iterators and cookie cooldown state."""
        with self._lock:
            self._iterators.clear()
            self._cached_pools.clear()
            self._cooldowns.clear()


cookie_pool = CookiePoolManager()


def resolve_cookies_for_platform(platform: str, cfg: Any) -> Optional[str]:
    """Resolves the best healthy Netscape cookie file for a target platform."""
    return cookie_pool.get_cookie(platform, cfg)


def build_youtube_extractor_args(
    has_cookies: bool,
    is_video: bool,
    po_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Selects cookie-compatible YouTube player clients and optional PO Token."""
    if has_cookies:
        # Mobile clients ignore web cookies in yt-dlp; use web/mweb/tv clients when authenticated
        youtube_args: Dict[str, Any] = {"player_client": ["web", "mweb", "tv"]}
    elif is_video:
        youtube_args = {"player_client": ["android", "web", "ios"]}
    else:
        youtube_args = {"player_client": ["android", "ios"]}

    if po_token:
        youtube_args["po_token"] = [po_token]

    return youtube_args


def get_impersonate_targets(platform: str) -> List[Any]:
    """Returns ordered curl_cffi browser impersonation targets (primary -> secondary fallbacks)."""
    if not IMPERSONATE_AVAILABLE or not ImpersonateTarget or platform not in IMPERSONATE_PLATFORMS:
        return []
    return [
        ImpersonateTarget(client="chrome"),
        ImpersonateTarget(client="safari", os="ios"),
        ImpersonateTarget(client="firefox"),
    ]


def get_impersonate_target(platform: str) -> Optional[Any]:
    """Returns the primary curl_cffi browser impersonation target for social platforms."""
    targets = get_impersonate_targets(platform)
    return targets[0] if targets else None


class DomainAntiBotGuard:
    """Non-blocking per-platform pacing guard and distributed Redis cooldown circuit breaker."""

    def __init__(self, default_min_interval: float = 1.2, max_sync_wait: float = 1.5) -> None:
        self.default_min_interval = default_min_interval
        self.max_sync_wait = max_sync_wait
        self._lock = threading.Lock()
        self._last_request_ts: Dict[str, float] = {}
        self._cooldown_until: Dict[str, float] = {}
        self._consecutive_blocks: Dict[str, int] = {}

    def cooldown_remaining(self, platform: str) -> float:
        """Returns remaining local backoff seconds for a platform, if any."""
        with self._lock:
            until = self._cooldown_until.get(platform, 0.0)
            return max(0.0, until - time.monotonic())

    def wait_for_slot(
        self,
        platform: str,
        min_interval_sec: Optional[float] = None,
        has_proxy_pool: bool = False,
    ) -> float:
        """Applies bounded jittered pacing without accumulating multi-minute thread backlog."""
        interval = self.default_min_interval if min_interval_sec is None else max(0.0, min_interval_sec)
        if has_proxy_pool:
            interval = min(interval, 0.25)

        sleep_for = 0.0
        with self._lock:
            now = time.monotonic()
            last_ts = self._last_request_ts.get(platform)
            if last_ts is not None and interval > 0.0:
                jittered = interval * random.uniform(0.8, 1.25)
                next_allowed = last_ts + jittered
                if next_allowed > now:
                    # Strictly bound sync sleep so worker threads never starve under 10k bursts
                    sleep_for = min(next_allowed - now, self.max_sync_wait)

            self._last_request_ts[platform] = now

        if sleep_for > 0:
            time.sleep(sleep_for)
        return sleep_for

    def record_success(self, platform: str) -> None:
        """Clears consecutive block state after a clean upstream response."""
        with self._lock:
            self._consecutive_blocks.pop(platform, None)
            self._cooldown_until.pop(platform, None)

    def record_block(self, platform: str) -> float:
        """Records an upstream 429/bot block and returns applied cooldown seconds."""
        metrics.increment(f"antibot_blocks_{platform}")
        with self._lock:
            count = self._consecutive_blocks.get(platform, 0) + 1
            self._consecutive_blocks[platform] = count
            cooldown = min(8.0 * (2 ** min(count - 1, 3)), 45.0)
            self._cooldown_until[platform] = time.monotonic() + cooldown
            logger.warning(
                f"Anti-bot/rate-limit signal on {platform} (streak={count}); "
                f"applying {cooldown:.1f}s outbound cooldown."
            )
            return cooldown

    async def get_distributed_cooldown(self, platform: str, cache_mgr: Any = None) -> float:
        """Returns remaining cooldown from Redis (shared across workers) or local state."""
        local_rem = self.cooldown_remaining(platform)
        redis_client = getattr(cache_mgr, "_redis_client", None) if cache_mgr else None
        is_redis_active = bool(getattr(cache_mgr, "is_redis_active", False)) if cache_mgr else False
        if is_redis_active and redis_client:
            try:
                ttl_fn = getattr(redis_client, "ttl", None)
                if ttl_fn:
                    res = ttl_fn(f"tubetapper:antibot:cooldown:{platform}")
                    if inspect.isawaitable(res):
                        res = await res
                    if isinstance(res, int) and res > 0:
                        return max(float(res), local_rem)
            except Exception:
                pass
        return local_rem

    async def set_distributed_cooldown(
        self, platform: str, cooldown_sec: float, cache_mgr: Any = None
    ) -> None:
        """Publishes a temporary platform cooldown to Redis so all workers respect it non-blockingly."""
        ttl = max(5, min(int(cooldown_sec), 60))
        redis_client = getattr(cache_mgr, "_redis_client", None) if cache_mgr else None
        is_redis_active = bool(getattr(cache_mgr, "is_redis_active", False)) if cache_mgr else False
        if is_redis_active and redis_client:
            try:
                res = redis_client.set(f"tubetapper:antibot:cooldown:{platform}", "1", ex=ttl)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass

    async def clear_distributed_cooldown(self, platform: str, cache_mgr: Any = None) -> None:
        """Clears distributed Redis cooldown on successful extraction."""
        self.record_success(platform)
        redis_client = getattr(cache_mgr, "_redis_client", None) if cache_mgr else None
        is_redis_active = bool(getattr(cache_mgr, "is_redis_active", False)) if cache_mgr else False
        if is_redis_active and redis_client:
            try:
                res = redis_client.delete(f"tubetapper:antibot:cooldown:{platform}")
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass

    def reset(self) -> None:
        """Resets all domain pacing and cooldown state."""
        with self._lock:
            self._last_request_ts.clear()
            self._cooldown_until.clear()
            self._consecutive_blocks.clear()


domain_guard = DomainAntiBotGuard()
