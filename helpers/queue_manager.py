"""Download concurrency limiter and job queue manager.

Guarantees server CPU, RAM, and FFmpeg transcoding processes are bounded
by MAX_CONCURRENT_DOWNLOADS while notifying queued users of live position updates.
"""

import asyncio
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Callable, Coroutine, Dict, List, Optional

from config import config as global_config
from helpers.logger import setup_logger
from helpers.metrics import metrics

logger = setup_logger("queue")


async def _safe_notify(
    callback: Callable[[int], Coroutine[None, None, None]],
    position: int,
) -> None:
    """Safely invokes a queue position callback without propagating Telegram edit errors."""
    try:
        await callback(position)
    except Exception as exc:
        logger.debug(f"Queue notification callback error: {exc}")


class DownloadQueueManager:
    """Manages bounded download concurrency, waiter tracking, and throttled live position updates."""

    def __init__(
        self,
        max_concurrent: Optional[int] = None,
        min_update_interval: float = 3.0,
    ) -> None:
        self.max_concurrent = (
            max_concurrent
            if max_concurrent is not None
            else global_config.max_concurrent_downloads
        )
        self.min_update_interval = min_update_interval
        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._lock = asyncio.Lock()
        self._active_count: int = 0
        self._waiting_count: int = 0
        self._waiters: List[Dict[str, Any]] = []

    @property
    def active_count(self) -> int:
        """Returns the number of downloads currently in progress."""
        return self._active_count

    @property
    def waiting_count(self) -> int:
        """Returns the number of jobs currently waiting in line."""
        return self._waiting_count

    @property
    def available_slots(self) -> int:
        """Returns the number of free download slots."""
        return max(0, self.max_concurrent - self._active_count)

    def _snapshot_position_updates(self, now: float) -> List[tuple]:
        """Collects (callback, new_position) pairs for waiters whose position improved outside throttle window."""
        updates = []
        for pos, waiter in enumerate(self._waiters, start=1):
            cb = waiter.get("callback")
            if not cb:
                continue
            if pos < waiter["last_notified_pos"] and (
                now - waiter["last_notified_at"] >= self.min_update_interval
            ):
                waiter["last_notified_pos"] = pos
                waiter["last_notified_at"] = now
                updates.append((cb, pos))
        return updates

    @asynccontextmanager
    async def acquire_slot(
        self,
        notify_callback: Optional[Callable[[int], Coroutine[None, None, None]]] = None,
    ) -> AsyncGenerator[None, None]:
        """Acquires a download slot, notifying the user on queue entry and position improvements."""
        waiter: Optional[Dict[str, Any]] = None
        queue_pos = 0

        async with self._lock:
            if self._active_count >= self.max_concurrent or self._waiters:
                now = time.monotonic()
                waiter = {
                    "callback": notify_callback,
                    "last_notified_pos": 0,
                    "last_notified_at": now,
                }
                self._waiters.append(waiter)
                self._waiting_count = len(self._waiters)
                queue_pos = self._waiting_count
                waiter["last_notified_pos"] = queue_pos
                metrics.set_gauge("queue_depth", self._waiting_count)
                logger.info(
                    f"Download queued: position #{queue_pos} (active: {self._active_count}/{self.max_concurrent})"
                )

        if waiter is not None and notify_callback:
            await _safe_notify(notify_callback, queue_pos)

        # Wait for available semaphore slot; clean up waiter if cancelled
        try:
            await self._semaphore.acquire()
        except BaseException:
            if waiter is not None:
                async with self._lock:
                    if waiter in self._waiters:
                        self._waiters.remove(waiter)
                        self._waiting_count = len(self._waiters)
                        metrics.set_gauge("queue_depth", self._waiting_count)
            raise

        position_updates: List[tuple] = []
        async with self._lock:
            if waiter is not None and waiter in self._waiters:
                self._waiters.remove(waiter)
            self._waiting_count = len(self._waiters)
            metrics.set_gauge("queue_depth", self._waiting_count)
            self._active_count += 1
            metrics.set_gauge("active_downloads", self._active_count)
            position_updates = self._snapshot_position_updates(time.monotonic())
            logger.debug(
                f"Slot acquired (active: {self._active_count}/{self.max_concurrent}, waiting: {self._waiting_count})"
            )

        for cb, new_pos in position_updates:
            asyncio.create_task(_safe_notify(cb, new_pos))

        try:
            yield
        finally:
            async with self._lock:
                self._active_count = max(0, self._active_count - 1)
                metrics.set_gauge("active_downloads", self._active_count)
                logger.debug(
                    f"Slot released (active: {self._active_count}/{self.max_concurrent}, waiting: {self._waiting_count})"
                )
            self._semaphore.release()


# Global singleton queue manager
queue_manager = DownloadQueueManager()
