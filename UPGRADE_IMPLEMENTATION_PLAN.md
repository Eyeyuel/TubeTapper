# TubeTapper — Upgrade & UI/UX Implementation Plan

> **Purpose:** Master engineering and UI/UX roadmap to fix existing codebase gaps, complete distributed worker parity, optimize performance, and polish the Telegram user experience.
> **Target Location:** Project Root (`/home/eyuel/Desktop/testAntigravity/UPGRADE_IMPLEMENTATION_PLAN.md`)

---

## 1. AI Agent Execution Guide & Mandatory Rules

Any AI agent (or developer) executing a phase from this plan **MUST** follow this exact protocol:

1. **One Phase at a Time**: Execute **only** the phase requested by the user. Do not jump ahead to subsequent phases unless explicitly instructed.
2. **Read Target Files First**: Before editing any file, read the relevant functions and tests in full so edits match existing patterns, type hints, and docstrings.
3. **Engineering Best Practices**:
   * **DRY (No Duplicated Logic)**: Extract shared helpers instead of duplicating upload, retry, or cache logic across `bot.py` and `worker.py`.
   * **Clean Structure**: Keep functions focused and small with early returns and shallow nesting.
   * **Preserve Existing Documentation**: Keep existing comments and docstrings intact unless directly updating changed behavior.
   * **Resilience & Safety**: Never let Telegram formatting (`Markdown` characters like `_`, `*`, `[`, `` ` ``) or missing messages crash a handler. Always escape user/YouTube strings or use `update_status_message` safely.
4. **Mandatory Testing After Every Phase**:
   * Write or update tests in `tests/` covering every bug fix, new helper, and UI/UX change made in the phase.
   * Run the full test suite before marking anything complete:
     ```bash
     .venv/bin/pytest tests/ -v
     ```
   * **Zero regressions**: All existing tests (112+) plus all newly added tests **must pass** (`exit code 0`).
5. **Checklist Tracking (Mandatory)**:
   * As soon as a task and its verification pass, update the corresponding `[ ]` checkbox to `[x]` directly in this file (`UPGRADE_IMPLEMENTATION_PLAN.md`).
   * Never mark an item `[x]` unless you actually implemented it and verified it via code inspection and test output.
6. **Phase Evaluation Gate**:
   * Stop at the end of the phase, summarize the files modified, show the `pytest` results, and ask the user for approval before moving to the next phase.

---

## 2. Current Gaps & Planned Upgrades Overview

| Area | Current State / Gap Found | Planned Upgrade | Phase |
| :--- | :--- | :--- | :---: |
| **Prometheus `/metrics`** | `helpers/metrics.py` joins lines with literal `"\\n"` instead of `"\n"` | Fix newline serialization + add structured error/duration counters | **1** |
| **Disk Cleanup** | `helpers/cleanup.py` skips `downloads/worker_<pid>/` subdirectories | Recursively scan worker subdirs and prune stale files & empty dirs | **1** |
| **Playlist Cache & URLs** | `PENDING_PLAYLIST_URLS` dict in `bot.py` grows unboundedly in memory | Move to Redis with TTL (fallback to bounded LRU dict) + pop after use | **1** |
| **Playlist Video Action** | Cached playlist videos send `ChatAction.UPLOAD_VOICE` instead of video | Pass `is_video=is_video` to `send_upload_action()` | **1** |
| **Media Upload DRY** | Upload + retry + cache-set logic duplicated in `bot.py` and `worker.py` | Extract unified `helpers/delivery.py` helper used by both | **1** |
| **Worker Stampede Lock** | `bot.py` releases `acquire_lock` right after ARQ enqueue; worker has no lock | Move/enforce `acquire_lock` + post-lock cache check inside `worker.py` | **2** |
| **Worker Failure UX** | Exhausted ARQ retries log silently without notifying waiting user | Notify user cleanly on final `max_tries` failure + drain gracefully on shutdown | **2** |
| **ID3 Tagging Speed** | `embed_metadata_and_artwork_to_mp3()` copies whole MP3 via FFmpeg | Use `mutagen` in-place ID3v2.3 + `APIC` tagging (`<1ms`), FFmpeg fallback | **3** |
| **Subprocess Timeouts** | Synchronous FFmpeg subprocess calls lack explicit execution timeouts | Add safe timeouts and async handling to prevent thread starvation | **3** |
| **1-Tap Quick-Switch** | `build_delivery_switch_keyboard()` exists in `bot.py` but is never wired up | Attach quick-switch keyboard on all delivered tracks (cached, fresh, worker) | **4** |
| **Live Queue Updates** | `queue_manager.py` notifies user only once on entry | Emit throttled live queue position updates (`#3 ➔ #2 ➔ #1`) as slots free | **4** |
| **Picker & Search UX** | Format pickers/search lack `Cancel` button; some titles lack Markdown escaping | Add `❌ Cancel` buttons, consistent `escape_markdown`, and cleaner `/settings` view | **4** |
| **Production Validation** | Docker Compose stack & monitoring endpoints not yet live-verified | Validate Compose profiles, `/metrics` endpoint, Redis LRU, and run load check | **5** |

---

## 3. Detailed Phase-by-Phase Implementation Plan

---

### Phase 1: Critical Bug Fixes, Memory Hygiene & DRY Delivery

**Objective:** Fix active bugs in metrics, disk cleanup, memory leaks, and chat actions, and unify duplicated upload/caching code into a single tested helper.

#### Technical Tasks
1. **Fix Prometheus Metrics Formatting (`helpers/metrics.py`)**:
   * Change `"\\n".join(lines) + "\\n"` on line 59 to `"\n".join(lines) + "\n"` so Prometheus parses valid OpenMetrics/text exposition format.
   * Ensure metric names follow `tubetapper_<metric_name>` consistently and add unit test verification for `/metrics` HTTP response formatting.
2. **Fix Recursive Worker Subdirectory Cleanup (`helpers/cleanup.py`)**:
   * Update `cleanup_orphaned_downloads()` to scan both root `download_dir` and nested `worker_*` subdirectories (`rglob("*")` or recursive walk).
   * Continue strictly protecting `cache.db`, `cache.db-wal`, `cache.db-shm`, and `.gitignore`.
   * Remove empty `worker_*` subdirectories left behind after orphaned files are purged (never delete `download_dir` itself).
3. **Eliminate Unbounded `PENDING_PLAYLIST_URLS` Memory Leak (`bot.py`)**:
   * Store temporary `plfmt` URL mappings in `cache_manager` (Redis with a 1-hour TTL under `tubetapper:pl_url:{pl_key}`) when Redis is active, with a bounded in-memory fallback (`collections.OrderedDict` capped at e.g. 500 entries) so memory never leaks and multi-worker/webhook restarts resolve URLs reliably.
   * Clean up the key once consumed or expired.
4. **Fix Cached Playlist Chat Action (`bot.py`)**:
   * In `handle_playlist()` cached track delivery, pass `is_video=is_video` to `await send_upload_action(context, chat_id, is_video=is_video)` instead of defaulting to `UPLOAD_VOICE`.
5. **Create Unified Media Delivery Helper (`helpers/delivery.py`)**:
   * Extract duplicated Telegram `send_audio` / `send_video` upload + `send_with_retry` + `cache_manager.set` + cached-media re-delivery logic from `bot.py` and `worker.py` into a clean shared module (`helpers/delivery.py`).
   * Ensure both `bot.py` (in-process & playlist) and `worker.py` use this single source of truth.

#### Phase 1 Checklist
- [x] **1.1** Fixed `\n` line endings in `helpers/metrics.py` `MetricsHandler.do_GET()` and added HTTP `/metrics` format test in `tests/test_metrics.py`.
- [x] **1.2** Updated `helpers/cleanup.py` to recursively prune stale files inside `worker_*` subdirectories and remove empty worker folders, with tests in `tests/test_safeguards.py`.
- [x] **1.3** Replaced unbounded `PENDING_PLAYLIST_URLS` dict in `bot.py` with TTL/bounded lookup so memory cannot leak.
- [x] **1.4** Fixed `send_upload_action(context, chat_id, is_video=is_video)` for cached playlist videos in `bot.py`.
- [x] **1.5** Created `helpers/delivery.py` unifying cached + fresh media delivery for `bot.py` and `worker.py` with zero logic duplication.
- [x] **1.6** Ran `.venv/bin/pytest tests/ -v` — all existing and new tests pass (`exit code 0`).

---

### Phase 2: Distributed Worker Stampede Lock & Lifecycle Resilience

**Objective:** Make `WORKER_MODE=true` truly production-safe under high concurrency with proper distributed locking, user failure notifications, and graceful shutdown.

#### Technical Tasks
1. **Enforce Distributed Stampede Lock Inside `worker.py`**:
   * In `bot.py` `handle_single_track()`, avoid releasing the stampede lock prematurely when dispatching to ARQ. Instead, enqueue the ARQ job cleanly (or pass lock responsibility to the worker).
   * In `worker.py` `process_download_job()`, wrap the download + upload flow inside `async with cache_manager.acquire_lock(video_id, format_id=audio_format):` and re-check `cache_manager.get(video_id, audio_format)` immediately after acquiring the lock.
   * Ensure `worker.py` calls `metrics.increment(...)` consistently for worker hits, downloads, and failures.
2. **User-Friendly Final Failure Feedback on Exhausted Retries (`worker.py`)**:
   * When `process_download_job()` fails on its final ARQ attempt (`ctx.get("job_try", 1) >= WorkerSettings.max_tries`), ensure the user's status message is updated via `format_download_error(exc)` instead of leaving a hanging `"⏳ Queued in worker pool..."` message.
3. **Graceful Drain on Shutdown (`bot.py`)**:
   * In `on_shutdown()`, signal any `ACTIVE_PLAYLIST_CANCELLATIONS` events cleanly so active playlist loops exit gracefully, wait briefly (with bounded timeout) for in-flight tasks, and close `cache_manager` + `arq_pool`.

#### Phase 2 Checklist
- [x] **2.1** Moved/enforced `cache_manager.acquire_lock()` + post-lock cache re-check inside `worker.py` `process_download_job()`.
- [x] **2.2** Verified `bot.py` ARQ dispatch does not hold/drop a premature lock across async queue handoff.
- [x] **2.3** Added final-attempt failure message editing in `worker.py` so users are never stuck on "Queued..." if all retries fail.
- [x] **2.4** Enhanced `on_shutdown()` in `bot.py` to cancel active playlist events and drain cleanly.
- [x] **2.5** Updated `tests/test_worker.py` and `tests/test_bot.py` covering worker locking, post-lock cache hits, and shutdown cleanup.
- [x] **2.6** Ran `.venv/bin/pytest tests/ -v` — all tests pass (`exit code 0`).

---

### Phase 3: Performance Optimization (In-Place Tagging & Subprocess Safety)

**Objective:** Eliminate full-file MP3 re-copying during ID3 tagging and protect worker threads against hung FFmpeg processes.

#### Technical Tasks
1. **Sub-Millisecond In-Place ID3 Tagging via `mutagen` (`requirements.txt`, `helpers/artwork.py`)**:
   * Add `mutagen>=1.47.0` to `requirements.txt` and install in `.venv`.
   * Refactor `embed_metadata_and_artwork_to_mp3()` in `helpers/artwork.py` to use `mutagen.id3` (`TIT2`, `TPE1`, `APIC` front cover JPEG) in-place (`<1ms`, zero extra disk I/O).
   * Keep the existing `ffmpeg` command as a safe fallback if `mutagen` encounters a malformed ID3 header.
2. **Subprocess Timeout & Async Safety (`downloader.py`, `helpers/artwork.py`)**:
   * Add explicit `timeout=30` to synchronous `subprocess.run` fallback calls (`extract_telegram_thumbnail`, FFmpeg tag fallback) so a corrupted stream can never hang a thread pool worker indefinitely.
   * Add timeout protection (`asyncio.wait_for(..., timeout=20.0)`) around `proc.wait()` / `proc.communicate()` in `crop_to_square_jpeg_async()`.

#### Phase 3 Checklist
- [x] **3.1** Added `mutagen>=1.47.0` to `requirements.txt` and installed in `.venv`.
- [x] **3.2** Upgraded `embed_metadata_and_artwork_to_mp3()` in `helpers/artwork.py` to write ID3v2.3 tags + front cover in-place with `mutagen` (and FFmpeg fallback).
- [x] **3.3** Added explicit execution timeouts to all FFmpeg subprocess calls in `helpers/artwork.py` and `downloader.py`.
- [x] **3.4** Updated `tests/test_artwork.py` to verify `mutagen` in-place tagging (title, artist, APIC cover) and FFmpeg fallback behavior.
- [x] **3.5** Ran `.venv/bin/pytest tests/ -v` — all tests pass (`exit code 0`).

---

### Phase 4: Professional Telegram UI/UX Overhaul

**Objective:** Deliver a cohesive, intuitive, clutter-free Telegram experience with consistent buttons, live queue updates, safe formatting, and polished interactive menus.

#### Technical Tasks
1. **Wire 1-Tap Quick-Switch Buttons Across All Deliveries (`bot.py`, `worker.py`, `helpers/delivery.py`)**:
   * Attach `build_delivery_switch_keyboard(video_id, current_format=audio_format, default_audio=..., default_video=...)` as `reply_markup` on single-track uploads and instant cache deliveries (both in `bot.py` and via `worker.py` job payload preferences).
   * Result: Users who receive audio immediately see `🎬 Get Video (720p HD)` (or their preferred video quality); users who receive a video/Short immediately see `🎧 Extract MP3 (320k)` (or their preferred audio format).
2. **Live Queue Position Updates (`helpers/queue_manager.py`, `bot.py`)**:
   * Upgrade `DownloadQueueManager` to maintain an ordered list of waiting callbacks (`asyncio.Future` / waiter registry) so when an active slot finishes, waiting users receive live updated position notifications (e.g., `⏳ Queue position updated: #2 ➔ #1...`).
   * Throttle position edits (e.g., minimum `3.0s` interval or only when position changes significantly) to stay well within Telegram's message edit rate limits.
3. **Interactive Cancel / Dismiss Controls & Chat Hygiene (`bot.py`)**:
   * Add a `✖️ Cancel` (`cb:dismiss`) button at the bottom of:
     * The 6-button **Format Picker** (`build_format_picker_keyboard`)
     * The 5-result **Search Menu** (`build_search_keyboard`)
   * Handle `dismiss` callback in `handle_callback_query` to cleanly delete the prompt message (`safe_delete_message(query.message)`).
   * When a user clicks a format in `fmt:` or `plfmt:`, edit or delete the old picker message instead of leaving stale inline keyboards cluttering the chat.
4. **Consistent Markdown Escaping & Polished Copy (`bot.py`, `helpers/progress.py`)**:
   * Apply `escape_markdown(text, version=1)` consistently to every dynamic YouTube title, artist, playlist name, and search query inserted into status messages and captions (fixing potential Markdown crashes on titles containing `_`, `*`, `[`, `` ` ``).
   * Enhance `/settings` message header to display a concise **Current Active Summary** box at the top (e.g., `Active: 🤖 Smart Auto • 🎧 MP3 320k • 🎬 720p HD`) that updates live as the user taps buttons.
   * Update `/help` copy so it accurately mentions **MP3 (192k/320k), M4A, MP4 Video (480p/720p/1080p), and Shorts** (currently `/help` only mentions MP3 and M4A).

#### Phase 4 Checklist
- [x] **4.1** Wired `build_delivery_switch_keyboard()` into single-track cached, fresh, and worker deliveries.
- [x] **4.2** Implemented live queue position updates in `helpers/queue_manager.py` with flood-safe throttling and updated `bot.py` callback.
- [x] **4.3** Added `✖️ Cancel` / `dismiss` buttons and stale-picker cleanup for format pickers and search results in `bot.py`.
- [x] **4.4** Applied `escape_markdown(..., version=1)` across all dynamic titles/queries/playlist names in `bot.py`.
- [x] **4.5** Added live active-profile summary in `/settings` and updated `/help` text to reflect all audio, video, and Shorts features.
- [x] **4.6** Added comprehensive UI/UX tests in `tests/test_cancellation_and_settings.py`, `tests/test_search.py`, `tests/test_queue_manager.py`, and `tests/test_progress_resilience.py`.
- [x] **4.7** Ran `.venv/bin/pytest tests/ -v` — all tests pass (`exit code 0`).

---

### Phase 5: Production Hardening, Security & Live Verification

**Objective:** Validate the complete Docker stack, observability endpoints, security posture, and documentation.

#### Technical Tasks
1. **Security & Credential Verification**:
   * Confirm `.env`, `cookies*.txt`, `*.db`, and `docs/` remain strictly ignored by Git (`git status --ignored`).
   * Verify user has rotated `TELEGRAM_BOT_TOKEN` via `@BotFather` if an older commit ever exposed it publicly.
2. **Docker Compose & Observability Verification**:
   * Run `docker compose config` to validate all service definitions (`redis`, `bot`, `worker`, `local-api`, `production`, `monitoring`).
   * Test `docker compose up -d --build` (if Docker daemon is available) and verify:
     * `redis`, `bot`, `worker` reach `Up (healthy)`
     * `curl -s http://localhost:9090/metrics` outputs valid Prometheus exposition lines (`# TYPE tubetapper_...`)
     * `redis-cli CONFIG GET maxmemory-policy` reports `allkeys-lru`
3. **Documentation Sync**:
   * Update [README.md](file:///home/eyuel/Desktop/testAntigravity/README.md) only if any newly added user-facing commands or settings (like `mutagen` or live queue updates) warrant a note.

#### Phase 5 Checklist
- [x] **5.1** Verified `.env`, `docs/`, `cookies*.txt`, and `*.db` are excluded via `git status --ignored` and `git grep` shows zero exposed secrets.
- [x] **5.2** Validated `docker compose config` passes with exit code `0` across default and optional profiles.
- [x] **5.3** Verified `/metrics` HTTP endpoint produces valid Prometheus line format (`\n`-delimited).
- [x] **5.4** Verified full automated test suite passes (`.venv/bin/pytest tests/ -v`).
- [x] **5.5** Confirmed `README.md` accurately reflects the final upgraded system.

---

## 4. Ready-to-Use AI Prompts (Copy-Paste Per Phase)

To execute any phase cleanly, copy and paste the prompt template below and specify the phase number:

```text
Implement Phase <N> from UPGRADE_IMPLEMENTATION_PLAN.md in the project root.

Mandatory Rules:
1. Read UPGRADE_IMPLEMENTATION_PLAN.md and every file touched in Phase <N> before editing.
2. Follow best practices: no duplicated code (DRY), shallow nesting, full type hints, clean docstrings, and safe Markdown escaping.
3. Do NOT break existing features or remove unrelated comments/docstrings.
4. Write/update unit tests in tests/ covering every change in Phase <N>.
5. Run `.venv/bin/pytest tests/ -v` and confirm 100% pass rate (exit code 0).
6. Update UPGRADE_IMPLEMENTATION_PLAN.md by marking completed Phase <N> checklist items from [ ] to [x].
7. Stop after Phase <N>, show a concise summary of changes + pytest results, and wait for my approval before starting the next phase.
```
