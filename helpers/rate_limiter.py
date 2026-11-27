"""Per-user sliding window rate limiter supporting distributed Redis and bounded RAM fallback."""

from collections import OrderedDict
import inspect
import threading
import time
from typing import Any, List, Optional, Tuple
import uuid

from config import config
from helpers.metrics import metrics

# Atomic Redis sliding-window rate limiter script:
# KEYS[1] = sorted-set key, ARGV[1] = now_ms, ARGV[2] = window_ms, ARGV[3] = max_requests, ARGV[4] = unique_member
# Returns {allowed (1/0), retry_after_ms}
_REDIS_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local cutoff = now_ms - window_ms

redis.call("ZREMRANGEBYSCORE", key, 0, cutoff)
local count = redis.call("ZCARD", key)
if count < limit then
    redis.call("ZADD", key, now_ms, member)
    redis.call("PEXPIRE", key, window_ms)
    return {1, 0}
end

local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
local retry_ms = window_ms
if oldest and #oldest >= 2 then
    retry_ms = math.max(0, (tonumber(oldest[2]) + window_ms) - now_ms)
end
return {0, retry_ms}
"""


class UserRateLimiter:
    """Sliding-window rate limiter tracking request timestamps per user ID."""

    def __init__(
        self,
        max_requests: int = 5,
        window_seconds: int = 60,
        max_tracked_users: int = 50000,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_tracked_users = max_tracked_users
        self._user_requests: OrderedDict[int, List[float]] = OrderedDict()
        self._lock = threading.Lock()
        self._ops_counter = 0

    def _prune(self, user_id: int, now: float) -> None:
        """Removes expired timestamps for a single user and drops empty entries."""
        cutoff = now - self.window_seconds
        entries = self._user_requests.get(user_id)
        if not entries:
            return
        fresh = [ts for ts in entries if ts > cutoff]
        if fresh:
            self._user_requests[user_id] = fresh
            self._user_requests.move_to_end(user_id)
        else:
            self._user_requests.pop(user_id, None)

    def _evict_stale_if_needed(self, now: float) -> None:
        """Bounds RAM across high-churn 100k+ user traffic."""
        self._ops_counter += 1
        if self._ops_counter % 500 == 0:
            cutoff = now - self.window_seconds
            stale_ids = [
                uid for uid, ts_list in self._user_requests.items()
                if not ts_list or ts_list[-1] <= cutoff
            ]
            for uid in stale_ids:
                self._user_requests.pop(uid, None)
        while len(self._user_requests) > self.max_tracked_users:
            self._user_requests.popitem(last=False)

    def is_allowed(self, user_id: int) -> bool:
        """Determines if a user is permitted to make a request within the rate window."""
        now = time.time()
        with self._lock:
            self._evict_stale_if_needed(now)
            self._prune(user_id, now)
            entries = self._user_requests.get(user_id, [])
            if len(entries) < self.max_requests:
                entries.append(now)
                self._user_requests[user_id] = entries
                self._user_requests.move_to_end(user_id)
                return True
            metrics.increment("rate_limit_hits")
            return False

    def time_until_allowed(self, user_id: int) -> float:
        """Returns the number of seconds until the user is allowed to make another request."""
        now = time.time()
        with self._lock:
            self._prune(user_id, now)
            timestamps = self._user_requests.get(user_id, [])
            if len(timestamps) < self.max_requests:
                return 0.0
            oldest = timestamps[0]
            remaining = (oldest + self.window_seconds) - now
            return max(0.0, remaining)

    async def is_allowed_async(
        self, user_id: int, cache_mgr: Optional[Any] = None
    ) -> Tuple[bool, float]:
        """Enforces distributed Redis sliding-window rate limits across replicas with local fallback."""
        redis_client = getattr(cache_mgr, "_redis_client", None) if cache_mgr else None
        is_redis_active = bool(getattr(cache_mgr, "is_redis_active", False)) if cache_mgr else False

        if is_redis_active and redis_client:
            try:
                now_ms = int(time.time() * 1000)
                window_ms = int(self.window_seconds * 1000)
                member = f"{now_ms}:{uuid.uuid4().hex[:8]}"
                res = redis_client.eval(
                    _REDIS_SLIDING_WINDOW_LUA,
                    1,
                    f"tubetapper:rl:{user_id}",
                    now_ms,
                    window_ms,
                    self.max_requests,
                    member,
                )
                if inspect.isawaitable(res):
                    res = await res
                if isinstance(res, (list, tuple)) and len(res) >= 2:
                    allowed = bool(int(res[0]))
                    retry_sec = max(0.0, float(res[1]) / 1000.0)
                    if not allowed:
                        metrics.increment("rate_limit_hits")
                    return allowed, retry_sec
            except Exception:
                pass

        if self.is_allowed(user_id):
            return True, 0.0
        return False, self.time_until_allowed(user_id)

    def reset(self, user_id: int) -> None:
        """Resets rate limit counter for a specific user."""
        with self._lock:
            self._user_requests.pop(user_id, None)

    def clear(self) -> None:
        """Clears all stored rate limit history."""
        with self._lock:
            self._user_requests.clear()


# Global rate limiter instance initialized from config
rate_limiter = UserRateLimiter(
    max_requests=getattr(config, "user_rate_limit", 5),
    window_seconds=getattr(config, "user_rate_window", 60),
)
