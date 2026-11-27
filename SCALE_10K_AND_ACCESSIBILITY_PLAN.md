# TubeTapper 10k-Concurrency, Anti-Bot & Multi-Platform Accessibility Plan

> **Scope:** Pure codebase, Redis, Telegram API, and downloader engineering upgrades required before server/VPS/proxy infrastructure provisioning. Built strictly on top of the current architecture in `bot.py`, `worker.py`, `downloader.py`, `config.py`, and `helpers/`.

---

## Architecture Goals & Baseline Gaps

Scanning the current codebase against a simultaneous **10,000-user burst** revealed 7 pure code-level bottlenecks:

1. **SQLite Thread-Pool Stampede (`helpers/cache.py`):** `get_user_setting()` falls back to `asyncio.to_thread(_read_sqlite)` whenever Redis returns `None` (every default user triggers 3 SQLite reads per request). At 10k bursts, 30,000 SQLite opens saturate Python's `ThreadPoolExecutor`.
2. **Unbounded Metadata & Search Threads (`bot.py`):** `Ask` mode (`get_video_info`) and `execute_search` spawn `yt-dlp` via `asyncio.to_thread()` outside `queue_manager` / `worker.py`, allowing unbounded process/thread growth.
3. **Blocking Future-Timestamp Queue (`helpers/antibot.py`):** `DomainAntiBotGuard.wait_for_slot()` advances monotonic timestamps ahead and blocks threads with `time.sleep()`, turning 1,000+ queued requests into minutes of blocked worker threads.
4. **Stampede Lock 15s Timeout & Non-Atomic Delete (`helpers/cache.py`):** Waiters time out after 15s and start duplicate downloads; `redis.delete(lock_key)` lacks owner-token verification.
5. **Missing Global Telegram API Rate Limiter (`bot.py`, `helpers/telegram_retry.py`, `worker.py`):** No `AIORateLimiter` or cross-coroutine flood-freeze gate protects the bot token's ~30 req/s Telegram API limit.
6. **Unbounded Queue Enqueueing & In-Memory State (`bot.py`, `helpers/rate_limiter.py`):** No Redis `LLEN` queue-depth admission cap, small RAM LRUs (`500` / `1000`), and per-process `UserRateLimiter` dict never evicting idle users.
7. **Single Static Cookie & Single Impersonate Profile (`helpers/antibot.py`, `downloader.py`):** No cookie pool rotation (`CookiePoolManager`) on `429`/login walls, no fallback TLS impersonation profile, and no redirect SSRF re-validation on shortlinks (`vm.tiktok.com`, `fb.watch`, `t.co`).

---

## Phase 1: Hot-Path Zero-Disk Architecture & Metadata Caching
**Target files:** `config.py`, `helpers/cache.py`, `bot.py`, `downloader.py`

- [x] **1.1 Redis Hash + In-Memory TTL Cache for User Preferences (`helpers/cache.py`, `bot.py`)**
  - Add `get_user_preferences_bundle(user_id)` using a single Redis Hash (`HGETALL tubetapper:user:{user_id}:prefs`) plus a bounded in-memory TTL LRU (`MAX_PREFS_CACHE = 25000`, `ttl = 300s`).
  - Cache an explicit `"__default__": "1"` marker (or empty sentinel) when a user has no custom settings so subsequent checks **never hit SQLite** while Redis is healthy (`self._is_redis_active == True`).
  - Keep SQLite read fallback strictly for disconnected-Redis mode (`not self._is_redis_active`) and keep SQLite write-through asynchronous for persistence.

- [x] **1.2 Bounded Concurrency & Redis Cache for Metadata & Search (`bot.py`, `config.py`)**
  - Add `MAX_CONCURRENT_METADATA` (`config.max_concurrent_metadata`, default `25`) and guard `get_video_info` and `search_youtube` calls in `bot.py` with dedicated `asyncio.Semaphore` pools.
  - Cache extracted single-URL metadata in Redis (`tubetapper:meta:{media_key}`, 30-min TTL) and normalized search queries (`tubetapper:search:{sha256(norm_query)}`, 15-min TTL) inside `AudioCacheManager` so:
    - Repeat viral links and popular song searches return in `~1ms`.
    - `Ask` mode metadata fetches do not double-hit YouTube/TikTok/IG when users select a format immediately after.

---

## Phase 2: Global Telegram Bot API Flood Protection & Fast Delivery
**Target files:** `requirements.txt`, `bot.py`, `helpers/telegram_retry.py`, `helpers/delivery.py`, `worker.py`

- [x] **2.1 Native `AIORateLimiter` & Coordinated Bot-Token Flood Gate (`requirements.txt`, `bot.py`, `helpers/telegram_retry.py`)**
  - Add `python-telegram-bot[rate-limiter]>=21.0` (`aiolimiter`) to `requirements.txt` and configure `ApplicationBuilder().rate_limiter(AIORateLimiter(overall_max_rate=28, overall_time_period=1, group_max_rate=18, group_time_period=60, max_retries=4))` in `create_bot_app()`.
  - Add a shared async global flood-freeze timestamp (`_global_flood_until`) inside `helpers/telegram_retry.py` so **ARQ `worker.py` nodes** (which use standalone `telegram.Bot` outside PTB `Application`) automatically pause outbound Telegram uploads together whenever `RetryAfter(N)` occurs instead of amplifying API floods.

- [x] **2.2 Coalesce Redundant Status Edits Under Load (`bot.py`, `worker.py`)**
  - On instant cache hits (`deliver_cached_media`), skip unnecessary intermediate `"⚡ Found in cache!"` message edits before sending the audio/video and deleting `status_msg` — cutting Telegram API round-trips per cache hit by ~33%.
  - Skip non-critical progress bar edits when `Telegram` returns `RetryAfter` or `TimedOut` instead of blocking delivery.

---

## Phase 3: Distributed Rate Limiting, Admission Control & Atomic Stampede Locks
**Target files:** `helpers/rate_limiter.py`, `helpers/cache.py`, `bot.py`, `worker.py`, `config.py`

- [x] **3.1 Redis-Backed Sliding Window Rate Limiter with Bounded RAM Fallback (`helpers/rate_limiter.py`)**
  - Upgrade `UserRateLimiter` to support async Redis-backed atomic rate checks (`tubetapper:ratelimit:{user_id}` via Redis sorted-set or pipeline `INCR`/`EXPIRE`) when Redis is active so multiple webhook instances share exact quotas.
  - Bound the in-memory `_user_requests` dictionary (`MAX_TRACKED_USERS = 50000`, periodic idle user pruning) so process RAM stays flat across hundreds of thousands of users.

- [x] **3.2 Queue Depth Admission Control & Expanded Routing LRUs (`bot.py`, `config.py`)**
  - Add `MAX_QUEUE_DEPTH` (`config.max_queue_depth`, default `3000`).
  - Before `redis_pool.enqueue_job()` in `bot.py`, read Redis queue depth (`await redis_pool.zcard("arq:queue")` / fallback check):
    - Include live approximate queue rank (`⏳ Queued in worker pool (#N)...`) in the user's status message.
    - If `queue_depth >= config.max_queue_depth`, shed excess **uncached** jobs gracefully with a polite `"⏳ High traffic — please retry in ~60s"` message while **always allowing cached hits through immediately**.
  - Increase `MAX_ACTIVE_MENUS` (`1000 -> 20000`) and `MAX_PENDING_PLAYLIST_URLS` (`500 -> 5000`) for fallback parity when Redis is offline.

- [x] **3.3 Atomic Lock Ownership & Pub/Sub Stampede Wakeup (`helpers/cache.py`)**
  - Replace non-atomic lock deletion with a UUID lock token + Lua compare-and-delete script (`if redis.call("get", KEYS[1]) == ARGV[1] then return redis.call("del", KEYS[1]) else return 0 end`).
  - Publish completion notifications via Redis Pub/Sub (`tubetapper:ready:{cache_key}`) in `set()` and let `acquire_lock` waiters subscribe with an extended wait budget (up to `60s`, fallback polling every `1s` if Pub/Sub unavailable) so 1,000 concurrent users asking for the same viral TikTok/YouTube link wake up simultaneously and receive instant cache delivery from **1** download.
  - Clean up unlocked idle entries from `_local_locks` in `finally` to prevent unbounded local dict growth.

---

## Phase 4: Non-Blocking Anti-Bot Pacing, Cookie Pools & Platform Accessibility
**Target files:** `helpers/antibot.py`, `helpers/platforms.py`, `helpers/gallery.py`, `downloader.py`, `worker.py`, `config.py`

- [x] **4.1 Non-Blocking Distributed Domain Cooldowns (`helpers/antibot.py`, `worker.py`, `downloader.py`)**
  - Eliminate long blocking `time.sleep()` queues in `DomainAntiBotGuard.wait_for_slot()` (strict cap `<= 1.5s` on local jitter, **zero** unbounded monotonic future timestamp booking).
  - Persist platform cooldown keys in Redis (`tubetapper:antibot:cooldown:{platform}`) so all distributed worker containers share rate-limit state.
  - When a platform enters active cooldown and no healthy proxy remains, raise `arq.Retry(defer=cooldown_seconds)` inside `worker.py` so the ARQ worker immediately releases its job slot to process other platforms (`TikTok` keeps running even while `Instagram` waits 15s!).

- [x] **4.2 Rotating Multi-Account Cookie Pool Manager (`helpers/antibot.py`, `config.py`)**
  - Implement `CookiePoolManager` (mirroring `ProxyManager`):
    - Accepts comma-separated cookie file lists (`YOUTUBE_COOKIES_FILES`, `INSTAGRAM_COOKIES_FILES`, `TIKTOK_COOKIES_FILES`, etc.) or auto-discovers `cookies_<platform>_*.txt` alongside single-file configs.
    - Tracks per-cookie cooldowns (`report_failure` / `report_success`) and rotates to the next healthy cookie automatically on `login_required`, `challenge_required`, or `429` before marking a platform blocked.

- [x] **4.3 Multi-Platform Fallback Ladders & Redirect SSRF Validation (`helpers/platforms.py`, `downloader.py`, `helpers/gallery.py`)**
  - Add multi-target TLS impersonation retry in `_extract_with_resilience()`: on `403` / Cloudflare blocks on social platforms, retry once with secondary browser fingerprint (`Safari-18.4:Ios` or `Firefox-147`) alongside proxy/cookie rotation.
  - Resolve shortlinks (`vm.tiktok.com`, `vt.tiktok.com`, `fb.watch`, `pin.it`, `t.co`) safely via `is_safe_public_url` validation before passing final targets, protecting against malicious open-redirect SSRF.
  - Add Telegram `file_id` caching for single-image `gallery-dl` extractions (`format_id="img_single"`) and clean temporary gallery directories reliably on cancellations/timeouts.
  - Add platform metrics counters (`downloads_platform_{platform}`) and expose worker concurrency knob `WORKER_MAX_JOBS` (`config.worker_max_jobs`).

---

## Phase 5: Chaos / Concurrency Stress Tests, Integration & Documentation
**Target files:** `tests/test_scale_resilience.py`, `tests/test_rate_limiter.py`, `tests/test_cache.py`, `.env.example`, `README.md`

- [x] **5.1 High-Concurrency & Stampede Simulation Tests (`tests/test_scale_resilience.py`)**
  - **500-way viral stampede test:** Launch 500 concurrent coroutines for the same URL against mocked Redis/Telegram; verify only **1** `download_audio` invocation runs and all 500 receive the cached `file_id` via Pub/Sub / post-lock hit.
  - **Zero SQLite storm test:** Run concurrent `get_user_preferences_bundle` calls with active Redis and assert `sqlite3.connect` is invoked `0` times for default users.
  - **Lua atomic lock safety test:** Verify an expired/non-owner worker cannot delete another worker's active lock token.
  - **Admission control test:** Verify uncached requests shed gracefully at `queue_depth >= MAX_QUEUE_DEPTH` while cached requests still deliver cleanly.
  - **Non-blocking cooldown deferment & CookiePoolManager test:** Verify `arq.Retry` deferral triggers during platform cooldown without sleeping inside worker threads, and `CookiePoolManager` rotates around flagged cookies cleanly.
  - **Redirect SSRF test:** Verify shortened URLs redirecting to `127.0.0.1` / `169.254.169.254` are rejected cleanly.

- [x] **5.2 Full Suite & Documentation Verification**
  - Run `.venv/bin/python3 -m py_compile` across all modules and tests.
  - Run `.venv/bin/pytest tests/ -v` expecting `100%` pass rate.
  - Sync `.env.example` and `README.md` with new scalability variables (`MAX_QUEUE_DEPTH`, `MAX_CONCURRENT_METADATA`, `WORKER_MAX_JOBS`, `*_COOKIES_FILES`) and updated architecture overview.
