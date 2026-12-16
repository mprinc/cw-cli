Synced with commit: 54ba53c

# Known Bugs & Fixes

States: `NEW` → `UNDERSTOOD` → `IN-PROGRESS` → `SOLVED`

---

## BUG-001: LayoutChangeMonitor never fires

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** Critical — state loss on crash  
**Fixed in:** `db8aa18`, `ea0fed4`, `c9e2559`, `16debe2`, `cb047ac`

**Reproduction:** Split a pane, wait 30+ seconds, run `cw windows -vv` — new pane not shown. Check `daemon.log` — no `layout change` entries ever.

**Problem:** `iterm2.LayoutChangeMonitor` class (async context manager with `async_get()`) never fires in AutoLaunch scripts. The monitor starts but blocks forever.

**Root cause:** iTerm2 Python API `LayoutChangeMonitor` uses async context manager pattern that doesn't receive notifications in `run_forever` AutoLaunch context. The callback subscription API (`async_subscribe_to_layout_change_notification`) uses the same underlying notification type but a different invocation mechanism that works.

**Fix (multi-layered defense):**
1. **Callback subscription** (`db8aa18`): `async_subscribe_to_layout_change_notification()` — works
2. **FocusMonitor** (`ea0fed4`): syncs on every tab/pane/window focus change
3. **Unconditional checkpoint** (`c9e2559`): always syncs, not only on `_changes_pending`
4. **5-second interval** (`16debe2`): max 5s data loss on crash
5. **Smart dedup** (`cb047ac`): skips checkpoint if monitor synced recently

**Verification:** `tail -f ~/.contextual-walker/daemon.log | grep layout` shows `Layout change detected (callback)` on every split/close/tab create.

---

## BUG-002: `cw windows -vv` shows stale DB data

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** Medium — misleading display  
**Fixed in:** `f585898`

**Reproduction:** Split a pane, immediately run `cw windows -vv` — shows old pane count.

**Problem:** CLI read from SQLite which lags behind live state (especially before BUG-001 fix).

**Fix:** `cw windows` now reads live iTerm state via daemon (`windows_live` command). Side effect: persists to DB, keeping it fresh.

---

## BUG-003: Tab titles not read correctly

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** Low — cosmetic  
**Fixed in:** `3d1789f`

**Reproduction:** Tab has a visible name in iTerm (from session name), but `cw windows -vv` shows `(tab 0)`.

**Problem:** Code read `titleOverride` which is only set on manual rename. Auto-generated tab titles use different variables.

**Fix:** Fallback chain: `titleOverride` → `title` → first session `autoName`.

---

## BUG-004: `cw move` to existing window crashes

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** High — command fails  
**Fixed in:** `b9afeec`

**Reproduction:** `cw move Context/ExistingWindow` — error about `iterm2.move_tab_to_window` function signature.

**Problem:** Used `Tab.async_invoke_function('iterm2.move_tab_to_window(window_id: ...)')` which doesn't exist as a scripting function.

**Fix:** Use `Window.async_set_tabs()` to append current tab to target window's tab list. This API supports cross-window tab moves.

---

## BUG-005: `cw move` to new window doesn't move tab

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** High — command fails  
**Fixed in:** `b86d445`, `4c63256`

**Reproduction:** `cw move Context/NewWindow` — creates empty new window, tab stays in original.

**Problem:** `Tab.async_move_to_window()` takes NO arguments (creates new window from tab). Code was passing target window as argument.

**Fix:** Call `async_move_to_window()` without arguments for new window case. Handle single-tab windows by re-registering instead of moving.

---

## BUG-006: Window title not set after `cw move`

**Status:** SOLVED  
**Discovered:** 2026-10-09  
**Severity:** Low — cosmetic  
**Fixed in:** `26cca63`

**Reproduction:** After `cw move`, new window shows tab name instead of `Context / Window`.

**Problem:** `async_set_title()` called too early — iTerm overwrites it with its own title during window creation.

**Fix:** Add 0.5s delay, refresh app reference, then set title.

---

## Open

### BUG-007: UNIQUE constraint failed: tabs.id on join/save

**Status:** SOLVED  
**Discovered:** 2026-10-13  
**Severity:** High — blocks join and save for already-tracked windows

**Reproduction:** `cw join OtherContext` when current window is already in a context, or `cw save` on some contexts. Error: `UNIQUE constraint failed: tabs.id`

**Problem:** `sync_window_layout` reuses existing tab UUIDs (from id_mappings) to preserve history file stability. But the same tab UUID can exist in the `tabs` table for a DIFFERENT window (from a previous sync of another context's window). `DELETE FROM tabs WHERE window_id = ?` only deletes tabs for the current window — the duplicate UUID in another window survives, causing INSERT to fail.

**Root cause analysis in progress:**
- `INSERT OR REPLACE` was added but daemon may not have picked it up via `cw reload`
- `cw reload` reloads Python modules but existing `CwDatabase` instance methods should update (methods are on class, not instance) — needs verification
- The fundamental issue: tab/pane UUID reuse across different CW windows when the same iTerm tab is mapped in multiple contexts

**Potential fixes:**
1. `INSERT OR REPLACE INTO tabs` — replaces existing row (may orphan panes in old window via CASCADE)
2. Delete tab from ALL windows before inserting (not just current window_id)
3. Don't reuse tab UUIDs — only reuse pane (session) UUIDs which are what matters for history files

---

### BUG-008: `cw reload` doesn't update all daemon code paths

**Status:** IN-PROGRESS  
**Discovered:** 2026-10-09 — 2026-10-13 (recurring)  
**Severity:** Medium — requires iTerm restart for some changes

**Reproduction:** Change daemon code, run `cw reload`, new code not active for some operations.

**Problem:** `importlib.reload` updates module-level function definitions, but:

1. **Socket handler closure** (fixed in `b89ab57`): `_handle_client` was a closure in `_socket_server` coroutine. After reload, the running coroutine still referenced old functions. Fixed by using `getattr(_self_module, '_dispatch_command')` for dynamic lookup.

4. **Database instance class** (fix pending): `importlib.reload` creates a NEW class object. Existing `database` instance keeps the OLD class — its methods are NOT updated. Fix: `database.__class__ = cw.db.CwDatabase` after reload. This was the root cause of `cw reload` not picking up db.py changes (e.g. INSERT OR REPLACE).

2. **Running coroutines**: Monitor coroutines (`_monitor_layout_changes`, `_periodic_checkpoint`, `_monitor_focus_changes`) are started at daemon startup via `asyncio.gather`. Reload changes the function definition but the RUNNING coroutine continues with old code. New sessions monitor behavior, checkpoint intervals, etc. require iTerm restart.

3. **Module-level state**: `_last_focused_context`, `_last_focused_window_per_context`, `_last_sync_time` are reset on reload, losing focus tracking state.

**Additional fix** (`17d5a03`): `_cmd_reload` now calls `database._run_migrations()` after updating `database.__class__`. New DB columns (e.g. `font`) are available immediately without iTerm restart.

**Lesson:** `cw reload` is useful for command handler changes (join, open, close, etc.) and DB schema migrations, but NOT for changes to:
- Monitor coroutines (layout, focus, session, checkpoint)
- Module-level state
- `_set_pane_histfile` or `_ensure_all_sessions_have_histfile` (startup-only)

For these, iTerm restart is required.

---

### BUG-009: Per-pane HISTFILE UUID instability

**Status:** SOLVED  
**Discovered:** 2026-10-13  
**Severity:** High — history lost across close/open cycles

**Reproduction:** 
1. `cw join` assigns UUID `A` to pane, sets `HISTFILE=A.history.txt`
2. User types commands → saved in `A.history.txt`
3. `cw close` → saves state
4. `cw open` → creates new iTerm session with new ID
5. Problem: `sync_window_layout` generated NEW UUID `B` → `HISTFILE=B.history.txt` → old history in `A` orphaned

**Root cause:** `sync_window_layout` deleted all tabs/panes and recreated with new UUIDs every time. Fixed in `9956a66` to reuse existing UUIDs by checking `id_mappings` first.

**Additional fix needed:** Pre-create mappings (OLD_UUID → NEW_SESSION_ID) in `_cmd_open` BEFORE calling `sync_window_layout`, so sync finds existing mapping and reuses old UUID. Fixed in `7ff4d66`.

**Final fix:** `set_mapping` now deactivates by BOTH `cw_id` AND `iterm_id` (`57b7709`). This prevents NewSessionMonitor from stealing the UUID during restore. E2e test `test_destructive.sh` verifies marker command preserved across close/open.

**Verification:** Unit tests `test_sync_preserves_existing_pane_uuids` and `test_sync_preserves_uuid_after_pre_mapping` pass.

---

### BUG-010: `cw move` doesn't sync source window

**Status:** SOLVED  
**Discovered:** 2026-10-29  
**Severity:** High — tab appears in both source and target contexts  
**Fixed in:** `c8de346`, `c09f3d2`

**Reproduction:** `cw move LitTerra/TalkingBooks` — tab moves in iTerm but source window's DB still shows the old tab.

**Problem:** `_cmd_move_tab` only synced the target window after move. Source window DB state was never updated.

**Fix:** Added `_sync_source_after_move` helper that re-syncs source window. If source iTerm window no longer exists (last tab moved out), marks window as `is_member=False` and deactivates mappings. Also updates `_last_focused_window_per_context` for the target context.

---

### BUG-011: `cw leave` crashes on window without iTerm window

**Status:** SOLVED  
**Discovered:** 2026-10-29  
**Severity:** Medium — command fails with NoneType error  
**Fixed in:** `c09f3d2`

**Reproduction:** `cw leave Дружба/TalkingBooks` when TalkingBooks has no iTerm window (tabs already moved). Error: `'NoneType' object has no attribute 'tabs'`

**Problem:** `_cmd_leave` iterated `iterm_window.tabs` without checking if `iterm_window` is None (happens when window exists in DB but has no iTerm mapping).

**Fix:** Early return if `iterm_window is None` — still removes membership and deactivates mappings, just skips clearing user variables.

---

### BUG-012: `sync_window_layout` deletes tabs when called with empty data

**Status:** SOLVED  
**Discovered:** 2026-12-11  
**Severity:** Critical — silent data loss  
**Fixed in:** `b228a90`

**Problem:** `sync_window_layout` unconditionally runs `DELETE FROM tabs WHERE window_id = ?` even when `tabs_data` is empty. If called for a window that doesn't exist in iTerm (e.g. during reconciliation), all saved tabs/panes are permanently deleted.

**Fix:** Early return when `tabs_data` is empty — never delete existing tabs without replacement data.

---

### BUG-013: Reconciliation runs before iTerm creates windows

**Status:** SOLVED  
**Discovered:** 2026-12-13  
**Severity:** Critical — all windows marked closed on restart  
**Fixed in:** `ee1b60b`

**Problem:** Daemon starts before iTerm restores windows. `app.terminal_windows` is empty → reconciliation marks all mapped windows as closed → mappings deactivated → `_ensure_all_sessions_have_histfile` generates new UUIDs → history lost.

**Fix:** Poll up to 10 seconds for at least one iTerm window to appear before running reconciliation.

---

### BUG-014: Snapshot restore uses conflicting tab/pane UUIDs

**Status:** SOLVED  
**Discovered:** 2026-12-12  
**Severity:** High — restored data deleted by checkpoint  
**Fixed in:** `b228a90`, `3d78560`

**Problem:** `cw health --fix` restored tabs/panes from snapshots using original UUIDs. If those UUIDs were also in use by live windows, checkpoint would sync the live window and CASCADE-delete the restored data.

**Fix:** Generate new tab UUIDs on restore. For pane UUIDs, check for conflicts — if pane ID is in another window, generate new UUID and copy the history file.

---

### BUG-015: Checkpoint auto-pairing too aggressive

**Status:** SOLVED  
**Discovered:** 2026-12-16  
**Severity:** High — grabs new windows into wrong contexts  
**Fixed in:** `5b40312`

**Problem:** Checkpoint (every 5s) auto-paired untracked windows using fallback matching (geometry/CWD). New windows were immediately grabbed into wrong contexts.

**Fix:** Removed auto-pairing from checkpoint. Only reconciliation (daemon startup) and `cw health --fix` pair windows.

---

### BUG-016: Hotkey Window profile causes transparent/titleless restore

**Status:** SOLVED  
**Discovered:** 2026-12-16  
**Severity:** High — restored windows invisible  
**Fixed in:** `f9d1a88`

**Problem:** Reconciliation fallback matched a normal window to a Hotkey Window profile. When restored, the window was transparent with no title bar.

**Fix:** `BLOCKED_PROFILES = {"Hotkey Window"}` — never use for restore. Reconciliation skips Hotkey Window when doing fallback matching. Health ignores it in unpaired reports.

---

### BUG-017: `_maximize_window` moves windows to laptop screen

**Status:** SOLVED  
**Discovered:** 2026-12-16  
**Severity:** Medium — windows moved between monitors  
**Fixed in:** `c1bf60d`

**Problem:** `_maximize_window` used hardcoded `Point(0, 25)` which is the laptop screen origin. Windows on external monitor were moved to laptop.

**Fix:** Uses `AppKit.NSScreen` to detect which screen the window is on, then maximizes to that screen's `visibleFrame()`. Never moves between screens.
