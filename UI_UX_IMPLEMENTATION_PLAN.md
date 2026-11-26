# TubeTapper — Professional UI/UX & Single-Window Navigation Plan

> **Purpose:** Eliminate chat clutter and message jumping by turning TubeTapper's menus into a single-window in-place interface, smoothing picker-to-progress transitions, and adding smart message cleanup where Telegram permits.
> **Target Location:** Project Root (`/home/eyuel/Desktop/testAntigravity/UI_UX_IMPLEMENTATION_PLAN.md`)

---

## 1. UX Design Principles & Safety Boundaries

1. **Single-Window Navigation (Zero Stacked Menus)**:
   * Navigating between **Home (`/start`) ⇄ Settings ⇄ Help ⇄ Status** via buttons must **edit the existing panel in-place** instead of spawning new message blocks.
   * Every panel includes intuitive navigation (`🏠 Home`, `🔄 Refresh` on Status, and `✖️ Close` via `cb:dismiss`).
2. **Zero-Flicker Picker Transitions**:
   * Tapping a search result (`dl:`), playlist format (`plfmt:`), or text format picker (`fmt:`) must **edit the picker message directly** into the `"🔎 Preparing..."` / `"⬇️ Downloading..."` status box instead of `reply_text` + `delete` (which causes a visible jump).
   * **Exception (Preserve Delivered Media):** Tapping the 1-tap quick-switch button (`🎬 Get Video` / `🎧 Extract MP3`) attached to a delivered audio/video file must keep the delivered media intact and open a new temporary status message below it.
3. **Smart Chat Hygiene (Safe Deletion)**:
   * **Private Chats (DMs):** Safely delete the user's typed slash commands (`/start`, `/settings`, `/help`, `/status`) after opening the panel, and delete any previous unclosed bot menu panel in that chat so only **one** clean panel exists at a time.
   * **Group Chats:** Never attempt to delete user commands in non-private chats unless needed (and always wrap deletes in non-fatal `safe_delete_message` so missing admin permissions never fail).
   * **Preserve User Context:** **NEVER** delete a user's YouTube link or song search text, delivered media files, or final playlist summaries. Delivered files should reply directly to the user's original link/query message (`reply_to_message_id`) rather than a temporary status message.
4. **AI Agent Execution Protocol**:
   * Implement **one phase at a time**, preserving all existing functionality and passing all existing tests (`133+`).
   * Write dedicated tests for every new behavior in `tests/`.
   * Run `.venv/bin/pytest tests/ -v` after each phase and update `[ ]` ➔ `[x]` checkboxes in this document before requesting approval for the next phase.

---

## 2. Phase-by-Phase Implementation Plan

---

### Phase 1: Unified Panel Builders & In-Place Menu Navigation

**Objective:** Refactor `/start`, `/settings`, `/help`, and `/status` into pure panel builders and make all menu navigation buttons edit the active message in-place.

#### Technical Tasks
1. **Create Pure Panel Builders (`bot.py`)**:
   * `_build_start_panel() -> Tuple[str, InlineKeyboardMarkup]`:
     * Buttons: Row 0 `[⚙️ Settings] [📊 Status]`, Row 1 `[🆘 Help] [✖️ Close]` (`cmd_settings`, `cmd_status`, `cmd_help`, `cb:dismiss`).
   * `_build_help_panel() -> Tuple[str, InlineKeyboardMarkup]`:
     * Buttons: `[🏠 Home] [⚙️ Settings]`, `[✖️ Close]` (`cmd_start`, `cmd_settings`, `cb:dismiss`).
   * `_build_status_panel(user_id: int) -> Tuple[str, InlineKeyboardMarkup]`:
     * Preserves admin diagnostics vs. user summary logic.
     * Buttons: `[🔄 Refresh] [🏠 Home]`, `[✖️ Close]` (`cmd_status`, `cmd_start`, `cb:dismiss`).
   * Update `build_settings_keyboard()` (`bot.py`):
     * Keep Rows `0–3` (Mode, Audio Quality, Video Quality) **at exact unchanged row indices** so existing tests and muscle memory stay intact.
     * Append Row `4`: `[🏠 Home] [✖️ Close]` (`cmd_start`, `cb:dismiss`).
2. **In-Place Callback Navigation (`bot.py` `handle_callback_query`)**:
   * Add `cmd_start` and `cmd_status` handlers alongside `cmd_settings` and `cmd_help`.
   * Introduce `_navigate_to_panel(query, text, reply_markup)` that edits `query.message` in-place via `update_or_reply_status(query.message, text, reply_markup=reply_markup, chat_id=..., bot=...)`.
   * Update `cmd_settings`, `cmd_help`, `cmd_start`, and `cmd_status` callbacks to call `_navigate_to_panel(...)` instead of calling `settings_command()` / `help_command()` (which previously sent new `reply_text` messages!).
   * Ensure `cmd_status` handles clicking `🔄 Refresh` cleanly (ignores `"Message is not modified"` gracefully and answers the callback query with `"Status refreshed"`).

#### Phase 1 Checklist
- [x] **1.1** Implemented `_build_start_panel()`, `_build_help_panel()`, and `_build_status_panel()` in `bot.py`.
- [x] **1.2** Added Row 4 (`🏠 Home` / `✖️ Close`) to `build_settings_keyboard()` while preserving Rows 0–3 indices.
- [x] **1.3** Added `_navigate_to_panel()` and updated `cmd_start`, `cmd_settings`, `cmd_help`, and `cmd_status` callbacks to edit the panel in-place.
- [x] **1.4** Verified `/status` `🔄 Refresh` button updates metrics in-place without error on identical text.
- [x] **1.5** Added unit tests covering all 4 panel builders and in-place callback navigation; `.venv/bin/pytest tests/ -v` passes (`exit code 0`).

---

### Phase 2: Zero-Flicker Picker Transitions & Smart `reply_to` Preservation

**Objective:** Replace `reply_text` + `delete` jumps on search results and format pickers with smooth in-place message morphing, while preserving accurate `reply_to_message_id` pointing to the user's original link/query.

#### Technical Tasks
1. **Determine Original User `reply_to_message_id` Helper (`bot.py`)**:
   * Add `_resolve_origin_reply_id(update: Update) -> Optional[int]`:
     * When triggered by a callback (`update.callback_query`): if `query.message.reply_to_message` exists, return `query.message.reply_to_message.message_id` (the user's original YouTube URL or search text!). If `query.message` is itself a delivered audio/video (`is_delivered_media`), return `query.message.message_id`. Otherwise return `None` so media doesn't try to reply to a deleted temporary status box.
     * When triggered by a regular message: return `update.effective_message.message_id`.
   * Use `_resolve_origin_reply_id(update)` inside `handle_single_track()`.
2. **Smooth In-Place Morphing on `dl:` and `plfmt:` (`bot.py`)**:
   * In `dl:`: replace `reply_text` + `safe_delete_message(query.message)` with:
     `status_msg = await update_or_reply_status(query.message, "🔎 *Analyzing YouTube track...*", chat_id=..., bot=context.bot)`
   * In `plfmt:`: replace `reply_text` + `safe_delete_message(query.message)` with:
     `status_msg = await update_or_reply_status(query.message, f"🔎 *Preparing {media_kind} ({fmt_clean}) playlist download...*", chat_id=..., bot=context.bot)`
3. **Smart `fmt:` Handling (`bot.py`)**:
   * If `is_delivered_media` is `True` (clicked `🎬 Get Video` / `🎧 Extract MP3` on a delivered song/video): keep `status_msg = await query.message.reply_text(...)` so the delivered media stays untouched.
   * If `is_delivered_media` is `False` (clicked inside the 6-button text format picker): morph `query.message` directly in-place via `status_msg = await update_or_reply_status(query.message, ...)` with zero delete/re-send flash.
4. **Defensive `cancel_pl:` Validation (`bot.py`)**:
   * Safely parse `int(data.split("cancel_pl:", 1)[1])` inside `try/except ValueError` so malformed callback payloads can never raise an unhandled error.

#### Phase 2 Checklist
- [x] **2.1** Implemented `_resolve_origin_reply_id(update)` and wired it into `handle_single_track()`.
- [x] **2.2** Updated `dl:` and `plfmt:` callbacks to morph `query.message` in-place via `update_or_reply_status()`.
- [x] **2.3** Updated `fmt:` to morph text pickers in-place while preserving delivered audio/video messages via `reply_text()`.
- [x] **2.4** Added `ValueError` guard to `cancel_pl:` callback parsing.
- [x] **2.5** Updated & added tests in `tests/test_cancellation_and_settings.py` and `tests/test_bot.py`; `.venv/bin/pytest tests/ -v` passes (`exit code 0`).

---

### Phase 3: Smart Message Deletion & Single Active Menu Hygiene

**Objective:** Keep the chat clean when users run `/start`, `/settings`, `/help`, or `/status` by removing previous stale menus and cleaning typed command clutter in private chats.

#### Technical Tasks
1. **Bounded Active Menu Registry (`bot.py`)**:
   * Add `MAX_ACTIVE_MENUS = 1000` and `ACTIVE_MENU_MESSAGES: OrderedDict[int, int] = OrderedDict()` mapping `chat_id -> menu_message_id`.
   * Helper `_track_active_menu(chat_id: int, message_id: int) -> None` with LRU eviction.
2. **Single-Panel Command Dispatch Helper (`bot.py`)**:
   * Add `_send_clean_menu(update, context, text, reply_markup)`:
     1. Look up and pop any previous menu `prev_msg_id` for `chat_id` in `ACTIVE_MENU_MESSAGES` and safely delete it via `await _safe_delete_by_id(context.bot, chat_id, prev_msg_id)`.
     2. Send the new menu via `sent = await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=reply_markup)` and record `sent.message_id` in `ACTIVE_MENU_MESSAGES` (if `sent` has an integer `message_id`).
     3. If the chat is a private DM (`getattr(update.effective_chat, "type", None) == "private"`) and `update.effective_message`: safely delete the user's typed `/command` message via `await safe_delete_message(update.effective_message)` so typed `/settings`, `/help`, `/start`, `/status` messages vanish cleanly.
   * Update `start_command`, `help_command`, `status_command`, and `settings_command` to use `_send_clean_menu(...)`.
   * Update `cb:dismiss` in `handle_callback_query` to pop `chat_id` from `ACTIVE_MENU_MESSAGES` when dismissed.
   * Update `_navigate_to_panel()` to keep `ACTIVE_MENU_MESSAGES[chat_id]` synced if `update_or_reply_status` ever falls back to sending a new `message_id`.

#### Phase 3 Checklist
- [x] **3.1** Added bounded `ACTIVE_MENU_MESSAGES` LRU registry and `_safe_delete_by_id()` helper in `bot.py`.
- [x] **3.2** Implemented `_send_clean_menu()` deleting previous stale bot menus and cleaning typed `/command` messages in private chats only.
- [x] **3.3** Wired `start_command`, `help_command`, `status_command`, and `settings_command` through `_send_clean_menu()`.
- [x] **3.4** Synced `ACTIVE_MENU_MESSAGES` on `cb:dismiss` and `_navigate_to_panel()`.
- [x] **3.5** Added unit tests verifying previous menu cleanup, private-chat command deletion, group-chat command preservation, and dismiss cleanup; `.venv/bin/pytest tests/ -v` passes (`exit code 0`).

---

### Phase 4: Final Polish, Integration Verification & Documentation

**Objective:** Verify every user flow end-to-end, ensure zero test regressions, and verify code quality and docs are up to date.

#### Technical Tasks
1. **End-to-End Flow Audit**:
   * Verify `py_compile` passes across all `.py` files.
   * Verify `test_rate_limiter.py` exempts `cmd_start`, `cmd_status`, `cmd_settings`, `cmd_help`, and `cb:dismiss`.
   * Verify YouTube URL messages and plain-text search queries are **never** deleted by the bot.
2. **Documentation & Full Test Suite**:
   * Update [README.md](file:///home/eyuel/Desktop/testAntigravity/README.md) test badge count if total tests increased.
   * Run `.venv/bin/pytest tests/ -v` and confirm 100% pass rate.

#### Phase 4 Checklist
- [x] **4.1** Verified `.venv/bin/python3 -m py_compile` passes on all Python files.
- [x] **4.2** Verified rate-limiter exemptions for all UI navigation callbacks (`cmd_start`, `cmd_status`, `cmd_settings`, `cmd_help`, `cb:dismiss`).
- [x] **4.3** Confirmed user YouTube links and search queries are never deleted and delivered media replies to the original message.
- [x] **4.4** Updated [README.md](file:///home/eyuel/Desktop/testAntigravity/README.md) test count if changed and verified `.venv/bin/pytest tests/ -v` passes 100% (`exit code 0`).

---

## 3. Ready-to-Use AI Execution Prompt

```text
Implement Phase <N> from UI_UX_IMPLEMENTATION_PLAN.md in the project root.

Mandatory Rules:
1. Read UI_UX_IMPLEMENTATION_PLAN.md and every target file before making changes.
2. Preserve all existing features, comments/docstrings, and test compatibility.
3. Never delete user YouTube links, search queries, or delivered media files.
4. Write/update tests in tests/ covering every behavior in Phase <N>.
5. Run `.venv/bin/pytest tests/ -v` and confirm 100% pass rate (exit code 0).
6. Mark completed Phase <N> checklist items from [ ] to [x] in UI_UX_IMPLEMENTATION_PLAN.md.
7. Stop after Phase <N>, present a concise summary + pytest results, and wait for approval.
```
