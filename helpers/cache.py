"""High-performance audio caching layer supporting Redis with automatic SQLite fallback.

Caches Telegram file_id mappings for YouTube videos to enable instant (0.2s)
re-delivery of previously processed songs without downloading or CPU conversion.
"""

import asyncio
from collections import OrderedDict
import hashlib
import inspect
import json
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, Tuple, Union

from config import config as global_config
from helpers.logger import setup_logger
from helpers.metrics import metrics

logger = setup_logger("cache")

try:
    import redis.asyncio as aioredis
    from redis.exceptions import ConnectionError as RedisConnectionError, RedisError
    REDIS_AVAILABLE = True
except ImportError:
    aioredis = None
    RedisConnectionError = Exception
    RedisError = Exception
    REDIS_AVAILABLE = False


class AudioCacheManager:
    """Manages audio file_id caching using Redis or fallback SQLite database."""

    def __init__(
        self,
        redis_url: Optional[str] = None,
        cache_dir: Optional[Union[str, Path]] = None,
        ttl_days: Optional[int] = None,
        enable_sqlite_ttl: bool = False,
    ) -> None:
        self.redis_url = redis_url if redis_url is not None else global_config.redis_url
        self.enable_sqlite_ttl = enable_sqlite_ttl
        self.ttl_seconds = (ttl_days * 86400) if ttl_days is not None else (30 * 86400)
        self.cache_dir = Path(cache_dir or global_config.download_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.sqlite_path = self.cache_dir / "cache.db"

        self._redis_client: Optional[Any] = None
        self._is_redis_active: bool = False
        self._local_locks: Dict[str, asyncio.Lock] = {}
        self._local_lock_waiters: Dict[str, int] = {}
        self._lock_dict_mutex = asyncio.Lock()

        # Hot-path bounded TTL LRU caches (eliminate per-request SQLite disk reads)
        self._prefs_cache: OrderedDict[int, Tuple[float, Dict[str, str]]] = OrderedDict()
        self._max_prefs_cache = 25000
        self._prefs_ttl_seconds = 300.0
        self._known_sqlite_pref_users: Set[int] = set()

        self._meta_cache: OrderedDict[str, Tuple[float, Dict[str, Any]]] = OrderedDict()
        self._max_meta_cache = 5000
        self._meta_ttl_seconds = 1800.0

        self._search_cache: OrderedDict[str, Tuple[float, List[Dict[str, Any]]]] = OrderedDict()
        self._max_search_cache = 2000
        self._search_ttl_seconds = 900.0

        # Initialize SQLite schema and migration
        self._init_sqlite()

    def _init_sqlite(self) -> None:
        """Initializes SQLite database and tables for permanent caching and settings."""
        try:
            with sqlite3.connect(self.sqlite_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=5000")
                conn.executescript(
                    """
                    -- Legacy table support
                    CREATE TABLE IF NOT EXISTS audio_cache (
                        video_id TEXT PRIMARY KEY,
                        file_id TEXT NOT NULL,
                        title TEXT,
                        artist TEXT,
                        duration INTEGER,
                        created_at REAL
                    );

                    -- Modern permanent media cache with composite primary key
                    CREATE TABLE IF NOT EXISTS media_cache (
                        video_id TEXT NOT NULL,
                        format_id TEXT NOT NULL,
                        file_id TEXT NOT NULL,
                        title TEXT,
                        artist TEXT,
                        duration INTEGER,
                        file_size INTEGER DEFAULT 0,
                        created_at REAL,
                        PRIMARY KEY (video_id, format_id)
                    );

                    CREATE INDEX IF NOT EXISTS idx_media_lookup ON media_cache (video_id, format_id);
                    CREATE INDEX IF NOT EXISTS idx_media_title ON media_cache (title);

                    -- User preference settings (mode, format, quality)
                    CREATE TABLE IF NOT EXISTS user_settings (
                        user_id INTEGER NOT NULL,
                        setting_key TEXT NOT NULL,
                        setting_value TEXT NOT NULL,
                        PRIMARY KEY (user_id, setting_key)
                    );
                    """
                )

                # Migrate any existing records from legacy audio_cache to media_cache
                try:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO media_cache (video_id, format_id, file_id, title, artist, duration, file_size, created_at)
                        SELECT 
                            CASE 
                                WHEN INSTR(video_id, '_') > 0 THEN SUBSTR(video_id, 1, INSTR(video_id, '_') - 1)
                                ELSE video_id
                            END as video_id,
                            CASE 
                                WHEN INSTR(video_id, '_') > 0 THEN SUBSTR(video_id, INSTR(video_id, '_') + 1)
                                ELSE 'mp3'
                            END as format_id,
                            file_id, title, artist, duration, 0, created_at
                        FROM audio_cache;
                        """
                    )
                    # Clean up any video formats from legacy audio_cache table so it remains audio-only
                    conn.execute("DELETE FROM audio_cache WHERE video_id LIKE '%_mp4%'")

                    # Purge contaminated video cache records where different formats share the same file_size
                    conn.execute(
                        """
                        DELETE FROM media_cache 
                        WHERE format_id IN ('mp4_480', 'mp4_720', 'mp4_1080')
                          AND file_size > 0
                          AND video_id IN (
                              SELECT video_id FROM media_cache 
                              WHERE format_id LIKE 'mp4_%' AND file_size > 0
                              GROUP BY video_id, file_size 
                              HAVING count(*) > 1
                          )
                        """
                    )
                except Exception as mig_exc:
                    logger.debug(f"Cache migration notice: {mig_exc}")

                try:
                    rows = conn.execute("SELECT DISTINCT user_id FROM user_settings").fetchall()
                    self._known_sqlite_pref_users = {int(r[0]) for r in rows if r and r[0] is not None}
                except Exception:
                    self._known_sqlite_pref_users = set()

                conn.commit()
        except Exception as exc:
            logger.warning(f"Failed to initialize SQLite fallback cache: {exc}")

    async def purge_duplicate_video_cache(self) -> int:
        """Purges contaminated video cache entries where different formats share the same file_size."""
        deleted_count = 0
        try:
            with sqlite3.connect(self.sqlite_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT video_id, format_id FROM media_cache 
                    WHERE format_id IN ('mp4_480', 'mp4_720', 'mp4_1080')
                      AND file_size > 0
                      AND video_id IN (
                          SELECT video_id FROM media_cache 
                          WHERE format_id LIKE 'mp4_%' AND file_size > 0
                          GROUP BY video_id, file_size 
                          HAVING count(*) > 1
                      )
                    """
                )
                dup_rows = cursor.fetchall()
                if dup_rows:
                    cursor.execute(
                        """
                        DELETE FROM media_cache 
                        WHERE format_id IN ('mp4_480', 'mp4_720', 'mp4_1080')
                          AND file_size > 0
                          AND video_id IN (
                              SELECT video_id FROM media_cache 
                              WHERE format_id LIKE 'mp4_%' AND file_size > 0
                              GROUP BY video_id, file_size 
                              HAVING count(*) > 1
                          )
                        """
                    )
                    conn.commit()
                    deleted_count = len(dup_rows)
                    logger.info(f"Purged {deleted_count} duplicate contaminated video cache rows from SQLite.")

                    if self._is_redis_active and self._redis_client:
                        try:
                            for vid, fmt in dup_rows:
                                await self._redis_client.delete(f"media:{vid}:{fmt}")
                                await self._redis_client.delete(f"audio:{vid}_{fmt}")
                        except Exception as r_err:
                            logger.debug(f"Error purging duplicate keys from Redis: {r_err}")
        except Exception as exc:
            logger.warning(f"Error in purge_duplicate_video_cache: {exc}")
        return deleted_count

    async def initialize(self) -> None:
        """Attempts connection to Redis. Falls back to SQLite if unreachable."""
        if not REDIS_AVAILABLE or not self.redis_url:
            self._is_redis_active = False
            logger.info("Using SQLite fallback for audio caching (Redis not configured/installed).")
            await self.purge_duplicate_video_cache()
            return

        try:
            client = aioredis.from_url(
                self.redis_url,
                decode_responses=True,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                max_connections=200,
                retry_on_timeout=True,
            )
            await client.ping()
            self._redis_client = client
            self._is_redis_active = True
            logger.info(f"Connected to Redis cache at {self.redis_url}")
            await self.purge_duplicate_video_cache()
        except Exception as exc:
            self._is_redis_active = False
            self._redis_client = None
            logger.warning(
                f"Could not connect to Redis ({exc}). Falling back to SQLite cache at {self.sqlite_path}."
            )
            await self.purge_duplicate_video_cache()

    @property
    def is_redis_active(self) -> bool:
        """Returns True if connected to an active Redis instance."""
        return self._is_redis_active

    async def get(self, video_id: str, format_id: str = "mp3") -> Optional[Dict[str, Any]]:
        """Retrieves cached track info (file_id, metadata) by YouTube video ID and format."""
        if not video_id:
            return None

        cache_key = f"{video_id}_{format_id}"

        # 1. Attempt Redis lookup
        if self._is_redis_active and self._redis_client:
            try:
                key = f"tubetapper:cache:audio:{cache_key}"
                raw = await self._redis_client.get(key)
                if raw:
                    logger.debug(f"Redis cache HIT for {video_id} ({format_id})")
                    metrics.increment("cache_hits")
                    return json.loads(raw)
            except Exception as exc:
                logger.warning(f"Redis get error for {video_id}: {exc}. Checking SQLite...")

        # 2. SQLite lookup
        result = await asyncio.to_thread(self._get_sqlite, video_id, format_id)
        if result is None:
            metrics.increment("cache_misses")
        else:
            metrics.increment("cache_hits")
        return result

    def _get_sqlite(self, video_id: str, format_id: str = "mp3") -> Optional[Dict[str, Any]]:
        """Synchronous SQLite cache lookup with strict format isolation and permanent persistence."""
        cache_key = f"{video_id}_{format_id}"
        is_video_request = format_id.startswith("mp4")
        try:
            with sqlite3.connect(self.sqlite_path) as conn:
                cursor = conn.cursor()

                # 1. Exact match in media_cache by composite primary key (video_id, format_id)
                cursor.execute(
                    """
                    SELECT file_id, title, artist, duration, file_size, created_at 
                    FROM media_cache 
                    WHERE video_id = ? AND format_id = ?
                    """,
                    (video_id, format_id),
                )
                row = cursor.fetchone()

                # 2. Controlled fallbacks ONLY for generic formats (never cross audio/video boundaries)
                if not row:
                    if format_id == "mp3":
                        # If generic MP3 requested without bitrate, match any existing MP3 bitrate in media_cache
                        for alt in ("mp3_320", "mp3_192"):
                            cursor.execute(
                                "SELECT file_id, title, artist, duration, file_size, created_at FROM media_cache WHERE video_id = ? AND format_id = ?",
                                (video_id, alt),
                            )
                            row = cursor.fetchone()
                            if row:
                                break
                    elif format_id == "mp4":
                        # If generic MP4 requested without resolution, match any video resolution in media_cache
                        for alt in ("mp4_720", "mp4_1080", "mp4_480"):
                            cursor.execute(
                                "SELECT file_id, title, artist, duration, file_size, created_at FROM media_cache WHERE video_id = ? AND format_id = ?",
                                (video_id, alt),
                            )
                            row = cursor.fetchone()
                            if row:
                                break

                # 3. Check legacy audio_cache table ONLY for audio requests (never for videos)
                if not row and not is_video_request:
                    # Check exact composite key in audio_cache
                    cursor.execute(
                        "SELECT file_id, title, artist, duration, 0, created_at FROM audio_cache WHERE video_id = ?",
                        (cache_key,),
                    )
                    row = cursor.fetchone()

                    # For MP3 requests, check legacy MP3 bitrates or bare legacy video_id
                    if not row and format_id.startswith("mp3"):
                        candidates = [f"{video_id}_mp3"]
                        if format_id == "mp3":
                            candidates.extend([f"{video_id}_mp3_320", f"{video_id}_mp3_192", video_id])
                        for alt in candidates:
                            cursor.execute(
                                "SELECT file_id, title, artist, duration, 0, created_at FROM audio_cache WHERE video_id = ?",
                                (alt,),
                            )
                            row = cursor.fetchone()
                            if row:
                                break

                if not row:
                    return None

                file_id, title, artist, duration, file_size, created_at = row

                # Optional TTL check (disabled by default for permanent storage)
                if self.enable_sqlite_ttl and self.ttl_seconds > 0 and (time.time() - created_at > self.ttl_seconds):
                    cursor.execute("DELETE FROM media_cache WHERE video_id = ? AND format_id = ?", (video_id, format_id))
                    cursor.execute("DELETE FROM audio_cache WHERE video_id = ?", (cache_key,))
                    conn.commit()
                    return None

                logger.debug(f"SQLite cache HIT for {video_id} ({format_id})")
                return {
                    "file_id": file_id,
                    "title": title,
                    "artist": artist,
                    "duration": duration,
                    "file_size": file_size,
                    "created_at": created_at,
                }
        except Exception as exc:
            logger.warning(f"SQLite cache lookup error for {video_id}: {exc}")
            return None

    async def set(
        self,
        video_id: str,
        file_id: str,
        title: Optional[str] = None,
        artist: Optional[str] = None,
        duration: Optional[int] = None,
        format_id: str = "mp3",
        file_size: int = 0,
    ) -> None:
        """Saves a track's Telegram file_id and metadata permanently to cache."""
        if not video_id or not file_id:
            return

        cache_key = f"{video_id}_{format_id}"
        now = time.time()
        record = {
            "file_id": file_id,
            "title": title or "",
            "artist": artist or "",
            "duration": duration or 0,
            "file_size": file_size or 0,
            "created_at": now,
        }

        # 1. Attempt Redis write (with TTL to protect RAM) and broadcast stampede completion
        if self._is_redis_active and self._redis_client:
            try:
                key = f"tubetapper:cache:audio:{cache_key}"
                await self._redis_client.set(key, json.dumps(record), ex=self.ttl_seconds)
                try:
                    await self._maybe_await(
                        self._redis_client.publish(f"tubetapper:ready:{cache_key}", "1")
                    )
                except Exception:
                    pass
                logger.debug(f"Saved {cache_key} to Redis cache.")
            except Exception as exc:
                logger.warning(f"Redis set error for {cache_key}: {exc}. Writing to SQLite fallback...")

        # 2. Always persist permanently to SQLite
        await asyncio.to_thread(self._set_sqlite, video_id, format_id, record)

    def _set_sqlite(self, video_id: str, format_id: str, record: Dict[str, Any]) -> None:
        """Synchronous SQLite cache write across media_cache and legacy audio_cache."""
        cache_key = f"{video_id}_{format_id}"
        try:
            with sqlite3.connect(self.sqlite_path) as conn:
                # Insert to media_cache
                conn.execute(
                    """
                    INSERT OR REPLACE INTO media_cache (video_id, format_id, file_id, title, artist, duration, file_size, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        video_id,
                        format_id,
                        record["file_id"],
                        record["title"],
                        record["artist"],
                        record["duration"],
                        record.get("file_size", 0),
                        record["created_at"],
                    ),
                )

                # Maintain legacy audio_cache table for backwards compatibility ONLY for audio formats
                if not format_id.startswith("mp4"):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO audio_cache (video_id, file_id, title, artist, duration, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            cache_key,
                            record["file_id"],
                            record["title"],
                            record["artist"],
                            record["duration"],
                            record["created_at"],
                        ),
                    )
                conn.commit()
                logger.debug(f"Saved {video_id} ({format_id}) to permanent SQLite cache.")
        except Exception as exc:
            logger.warning(f"SQLite set error for {video_id}: {exc}")

    @asynccontextmanager
    async def acquire_lock(
        self,
        video_id: str,
        format_id: str = "mp3",
        timeout: int = 120,
        wait_timeout: float = 60.0,
    ) -> AsyncGenerator[bool, None]:
        """Distributed atomic stampede lock with Pub/Sub wakeup and Lua ownership release."""
        cache_key = f"{video_id}_{format_id}"
        lock_key = f"tubetapper:lock:audio:{cache_key}"
        ready_channel = f"tubetapper:ready:{cache_key}"
        lock_token = uuid.uuid4().hex
        acquired = False
        local_lock: Optional[asyncio.Lock] = None

        if self._is_redis_active and self._redis_client:
            try:
                acquired = bool(
                    await self._redis_client.set(lock_key, lock_token, nx=True, ex=timeout)
                )
                if not acquired:
                    await self._wait_for_stampede_completion(
                        video_id, format_id, ready_channel, wait_timeout=wait_timeout
                    )
            except Exception as exc:
                logger.debug(f"Redis lock acquisition error: {exc}")
                acquired = True
        else:
            # Local in-memory lock fallback isolated by format with bounded reference cleanup
            async with self._lock_dict_mutex:
                if cache_key not in self._local_locks:
                    self._local_locks[cache_key] = asyncio.Lock()
                local_lock = self._local_locks[cache_key]
                self._local_lock_waiters[cache_key] = self._local_lock_waiters.get(cache_key, 0) + 1

            await local_lock.acquire()
            acquired = True

        try:
            yield acquired
        finally:
            if self._is_redis_active and self._redis_client and acquired:
                release_lua = (
                    'if redis.call("get", KEYS[1]) == ARGV[1] then '
                    'return redis.call("del", KEYS[1]) else return 0 end'
                )
                released_via_lua = False
                try:
                    eval_res = await self._maybe_await(
                        self._redis_client.eval(release_lua, 1, lock_key, lock_token)
                    )
                    if isinstance(eval_res, int) and not isinstance(eval_res, bool):
                        released_via_lua = True
                except Exception:
                    pass
                if not released_via_lua:
                    try:
                        await self._maybe_await(self._redis_client.delete(lock_key))
                    except Exception:
                        pass
            elif not self._is_redis_active:
                async with self._lock_dict_mutex:
                    if acquired and local_lock and local_lock.locked():
                        local_lock.release()
                    remaining = max(0, self._local_lock_waiters.get(cache_key, 1) - 1)
                    if remaining == 0:
                        self._local_lock_waiters.pop(cache_key, None)
                        if local_lock and not local_lock.locked():
                            self._local_locks.pop(cache_key, None)
                    else:
                        self._local_lock_waiters[cache_key] = remaining

    async def _wait_for_stampede_completion(
        self,
        video_id: str,
        format_id: str,
        ready_channel: str,
        wait_timeout: float = 60.0,
    ) -> None:
        """Waits via Redis Pub/Sub notification (falling back to polling) until media is cached."""
        deadline = time.monotonic() + max(1.0, wait_timeout)
        pubsub = None
        if self._redis_client and hasattr(self._redis_client, "pubsub"):
            try:
                candidate_ps = self._redis_client.pubsub()
                if inspect.isawaitable(candidate_ps):
                    candidate_ps = await candidate_ps
                if hasattr(candidate_ps, "subscribe") and hasattr(candidate_ps, "get_message"):
                    sub_res = candidate_ps.subscribe(ready_channel)
                    if inspect.isawaitable(sub_res):
                        await sub_res
                    pubsub = candidate_ps
            except Exception:
                pubsub = None

        try:
            # Check immediately in case cache finished before Pub/Sub subscription completed
            if await self.get(video_id, format_id):
                return

            while time.monotonic() < deadline:
                if pubsub is not None:
                    try:
                        msg = await self._maybe_await(
                            pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                        )
                        if isinstance(msg, dict) and msg.get("type") == "message":
                            return
                    except Exception:
                        pubsub = None
                        await asyncio.sleep(1.0)
                else:
                    await asyncio.sleep(1.0)

                if await self.get(video_id, format_id):
                    return
        finally:
            if pubsub is not None:
                try:
                    await self._maybe_await(pubsub.unsubscribe(ready_channel))
                    await self._maybe_await(pubsub.close())
                except Exception:
                    pass

    @staticmethod
    def _ttl_lru_get(store: OrderedDict, key: Any) -> Optional[Any]:
        """Retrieves a non-expired value from a bounded TTL LRU dictionary."""
        entry = store.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if time.monotonic() >= expires_at:
            store.pop(key, None)
            return None
        store.move_to_end(key)
        return value

    @staticmethod
    def _ttl_lru_set(
        store: OrderedDict, max_items: int, ttl_seconds: float, key: Any, value: Any
    ) -> None:
        """Stores a value in a bounded TTL LRU dictionary, evicting oldest entries when full."""
        store[key] = (time.monotonic() + ttl_seconds, value)
        store.move_to_end(key)
        while len(store) > max_items:
            store.popitem(last=False)

    async def _maybe_await(self, res: Any) -> Any:
        """Awaits coroutines/futures cleanly while gracefully handling synchronous mocks."""
        if inspect.isawaitable(res):
            return await res
        return res

    def _read_user_prefs_sqlite(self, user_id: int) -> Dict[str, str]:
        """Reads all persisted preference keys for a single user from SQLite."""
        try:
            with sqlite3.connect(self.sqlite_path) as conn:
                rows = conn.execute(
                    "SELECT setting_key, setting_value FROM user_settings WHERE user_id = ?",
                    (user_id,),
                ).fetchall()
                return {str(k): str(v) for k, v in rows if k is not None}
        except Exception:
            return {}

    async def get_user_preferences_bundle(self, user_id: int) -> Dict[str, str]:
        """Fetches all user preferences with zero SQLite disk I/O on the Redis hot path."""
        if not user_id:
            return {}

        cached = self._ttl_lru_get(self._prefs_cache, user_id)
        if cached is not None:
            return dict(cached)

        hash_key = f"tubetapper:user:{user_id}:prefs"
        if self._is_redis_active and self._redis_client:
            try:
                raw_map = await self._maybe_await(self._redis_client.hgetall(hash_key))
                if isinstance(raw_map, dict) and raw_map:
                    cleaned = {
                        (k.decode("utf-8") if isinstance(k, bytes) else str(k)): (
                            v.decode("utf-8") if isinstance(v, bytes) else str(v)
                        )
                        for k, v in raw_map.items()
                    }
                    cleaned.pop("__default__", None)
                    self._ttl_lru_set(
                        self._prefs_cache, self._max_prefs_cache, self._prefs_ttl_seconds, user_id, cleaned
                    )
                    return dict(cleaned)

                if isinstance(raw_map, dict) and user_id not in self._known_sqlite_pref_users:
                    # Negative-cache empty defaults in Redis & RAM so future bursts do 0 SQLite opens
                    try:
                        await self._maybe_await(self._redis_client.hset(hash_key, "__default__", "1"))
                        await self._maybe_await(self._redis_client.expire(hash_key, 86400))
                    except Exception:
                        pass
                    self._ttl_lru_set(
                        self._prefs_cache, self._max_prefs_cache, self._prefs_ttl_seconds, user_id, {}
                    )
                    return {}
            except Exception as exc:
                logger.debug(f"Redis get_user_preferences_bundle error: {exc}")

        prefs = await asyncio.to_thread(self._read_user_prefs_sqlite, user_id)
        if self._is_redis_active and self._redis_client:
            try:
                payload = dict(prefs) if prefs else {"__default__": "1"}
                await self._maybe_await(self._redis_client.hset(hash_key, mapping=payload))
                await self._maybe_await(self._redis_client.expire(hash_key, 86400))
            except Exception:
                pass
        self._ttl_lru_set(
            self._prefs_cache, self._max_prefs_cache, self._prefs_ttl_seconds, user_id, prefs
        )
        return dict(prefs)

    async def get_user_setting(
        self, user_id: int, key: str, default: Optional[str] = None
    ) -> Optional[str]:
        """Gets a user preference setting (e.g., preferred audio format)."""
        if not user_id or not key:
            return default

        bundle = await self.get_user_preferences_bundle(user_id)
        return bundle.get(key, default)

    async def set_user_setting(self, user_id: int, key: str, value: str) -> None:
        """Saves a user preference setting to in-memory LRU, Redis Hash, and SQLite."""
        if not user_id or not key:
            return

        str_val = str(value)
        current = self._ttl_lru_get(self._prefs_cache, user_id)
        updated = dict(current) if isinstance(current, dict) else {}
        updated[key] = str_val
        self._ttl_lru_set(
            self._prefs_cache, self._max_prefs_cache, self._prefs_ttl_seconds, user_id, updated
        )
        self._known_sqlite_pref_users.add(user_id)

        # 1. Write to Redis Hash
        if self._is_redis_active and self._redis_client:
            hash_key = f"tubetapper:user:{user_id}:prefs"
            try:
                await self._maybe_await(self._redis_client.hset(hash_key, key, str_val))
                await self._maybe_await(self._redis_client.hdel(hash_key, "__default__"))
                await self._maybe_await(self._redis_client.set(f"tubetapper:user:{user_id}:{key}", str_val))
            except Exception as exc:
                logger.debug(f"Redis set_user_setting error: {exc}")

        # 2. Write to SQLite asynchronously for permanent persistence
        def _write_sqlite() -> None:
            try:
                with sqlite3.connect(self.sqlite_path) as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO user_settings (user_id, setting_key, setting_value)
                        VALUES (?, ?, ?)
                        """,
                        (user_id, key, str_val),
                    )
                    conn.commit()
            except Exception as exc:
                logger.debug(f"SQLite set_user_setting error: {exc}")

        await asyncio.to_thread(_write_sqlite)

    async def get_metadata_cache(self, media_key: str) -> Optional[Dict[str, Any]]:
        """Retrieves cached extraction metadata (title/duration) by media_key."""
        if not media_key:
            return None
        cached = self._ttl_lru_get(self._meta_cache, media_key)
        if cached is not None:
            return dict(cached)
        if self._is_redis_active and self._redis_client:
            try:
                raw = await self._maybe_await(self._redis_client.get(f"tubetapper:meta:{media_key}"))
                if isinstance(raw, str):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        self._ttl_lru_set(
                            self._meta_cache, self._max_meta_cache, self._meta_ttl_seconds, media_key, parsed
                        )
                        return dict(parsed)
            except Exception as exc:
                logger.debug(f"Redis get_metadata_cache notice: {exc}")
        return None

    async def set_metadata_cache(
        self, media_key: str, data: Dict[str, Any], ttl_sec: int = 1800
    ) -> None:
        """Caches extracted media metadata across RAM and Redis."""
        if not media_key or not isinstance(data, dict):
            return
        self._ttl_lru_set(
            self._meta_cache, self._max_meta_cache, float(ttl_sec), media_key, dict(data)
        )
        if self._is_redis_active and self._redis_client:
            try:
                await self._maybe_await(
                    self._redis_client.set(f"tubetapper:meta:{media_key}", json.dumps(data), ex=ttl_sec)
                )
            except Exception as exc:
                logger.debug(f"Redis set_metadata_cache notice: {exc}")

    @staticmethod
    def _search_cache_key(query: str) -> str:
        normalized = " ".join(query.strip().lower().split())
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
        return f"tubetapper:search:{digest}"

    async def get_search_cache(self, query: str) -> Optional[List[Dict[str, Any]]]:
        """Retrieves cached YouTube search results for repeated queries."""
        if not query or not query.strip():
            return None
        rkey = self._search_cache_key(query)
        cached = self._ttl_lru_get(self._search_cache, rkey)
        if cached is not None:
            return list(cached)
        if self._is_redis_active and self._redis_client:
            try:
                raw = await self._maybe_await(self._redis_client.get(rkey))
                if isinstance(raw, str):
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        self._ttl_lru_set(
                            self._search_cache, self._max_search_cache, self._search_ttl_seconds, rkey, parsed
                        )
                        return list(parsed)
            except Exception as exc:
                logger.debug(f"Redis get_search_cache notice: {exc}")
        return None

    async def set_search_cache(
        self, query: str, results: List[Dict[str, Any]], ttl_sec: int = 900
    ) -> None:
        """Caches search results in RAM and Redis."""
        if not query or not query.strip() or not isinstance(results, list):
            return
        rkey = self._search_cache_key(query)
        self._ttl_lru_set(
            self._search_cache, self._max_search_cache, float(ttl_sec), rkey, list(results)
        )
        if self._is_redis_active and self._redis_client:
            try:
                await self._maybe_await(self._redis_client.set(rkey, json.dumps(results), ex=ttl_sec))
            except Exception as exc:
                logger.debug(f"Redis set_search_cache notice: {exc}")

    async def close(self) -> None:
        """Closes Redis connections cleanly."""
        if self._redis_client:
            try:
                await self._redis_client.close()
            except Exception:
                pass
            self._redis_client = None
            self._is_redis_active = False


# Global singleton cache instance
cache_manager = AudioCacheManager()
