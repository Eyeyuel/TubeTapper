"""Telegram API retry wrapper with exponential backoff and rate limit handling."""

import asyncio
import time
from typing import Any, Callable, Optional, TypeVar

import telegram.error
from helpers.logger import setup_logger

logger = setup_logger("telegram_retry")

T = TypeVar("T")

_GLOBAL_FLOOD_UNTIL: float = 0.0


def trigger_global_flood_freeze(delay_seconds: float) -> float:
    """Extends the shared per-process Telegram API freeze deadline upon RetryAfter."""
    global _GLOBAL_FLOOD_UNTIL
    bounded = min(max(0.0, float(delay_seconds)), 60.0)
    target = time.monotonic() + bounded
    if target > _GLOBAL_FLOOD_UNTIL:
        _GLOBAL_FLOOD_UNTIL = target
    return target


async def wait_for_global_flood_gate() -> None:
    """Waits cleanly if another coroutine recently triggered a Telegram RetryAfter freeze."""
    remaining = _GLOBAL_FLOOD_UNTIL - time.monotonic()
    if remaining > 0.0:
        await asyncio.sleep(min(remaining, 60.0))


def reset_global_flood_gate() -> None:
    """Resets the shared flood gate deadline (primarily for tests)."""
    global _GLOBAL_FLOOD_UNTIL
    _GLOBAL_FLOOD_UNTIL = 0.0


async def send_with_retry(
    coro_func: Callable[..., Any],
    *args: Any,
    max_retries: int = 3,
    base_delay: float = 1.0,
    **kwargs: Any,
) -> Any:
    """Executes a Telegram API call with automatic retry on rate limits and network errors.

    Args:
        coro_func: The async Telegram API method or coroutine-returning callable.
        *args: Positional arguments to pass to coro_func.
        max_retries: Maximum number of retry attempts before raising.
        base_delay: Initial delay multiplier in seconds for exponential backoff.
        **kwargs: Keyword arguments to pass to coro_func.

    Returns:
        The result returned by coro_func.

    Raises:
        The last caught exception if all retry attempts are exhausted.
    """
    last_exc: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            if attempt == 0:
                await wait_for_global_flood_gate()

            # Reset file stream pointers if retrying file uploads
            if attempt > 0:
                for arg in args:
                    if hasattr(arg, "seek") and callable(arg.seek):
                        try:
                            arg.seek(0)
                        except Exception:
                            pass
                for v in kwargs.values():
                    if hasattr(v, "seek") and callable(v.seek):
                        try:
                            v.seek(0)
                        except Exception:
                            pass

            res = coro_func(*args, **kwargs)
            if asyncio.iscoroutine(res):
                return await res
            return res
        except telegram.error.RetryAfter as exc:
            last_exc = exc
            retry_val = exc.retry_after
            if hasattr(retry_val, "total_seconds"):
                delay = retry_val.total_seconds() + 0.5
            else:
                delay = float(retry_val) + 0.5
            freeze_target = trigger_global_flood_freeze(delay)
            if attempt >= max_retries:
                logger.error(
                    f"Telegram RetryAfter limit reached after {max_retries} retries: {exc}"
                )
                raise
            logger.warning(
                f"Telegram rate limited (RetryAfter: {retry_val}s). "
                f"Retrying attempt {attempt + 1}/{max_retries} in {delay:.1f}s..."
            )
            await asyncio.sleep(delay)
            if _GLOBAL_FLOOD_UNTIL <= freeze_target:
                reset_global_flood_gate()
        except telegram.error.BadRequest:
            # Client errors (invalid parameters, parse errors, etc.) should not be retried
            raise
        except (telegram.error.TimedOut, telegram.error.NetworkError) as exc:
            last_exc = exc
            if attempt >= max_retries:
                logger.error(
                    f"Telegram network/timeout error after {max_retries} retries: {exc}"
                )
                raise
            delay = base_delay * (2 ** attempt)
            logger.warning(
                f"Telegram request failed ({exc.__class__.__name__}: {exc}). "
                f"Retrying attempt {attempt + 1}/{max_retries} in {delay:.1f}s..."
            )
            await asyncio.sleep(delay)

    if last_exc:
        raise last_exc
