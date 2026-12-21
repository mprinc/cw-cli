"""
CW Reconciler — diffs live iTerm state against the CW database.

This is the safety net that runs:
1. On daemon startup (catch changes that happened while daemon was down)
2. On daemon reconnect after connection loss
3. Periodically as a checkpoint

The reconciler never trusts events alone — it reads the FULL iTerm state,
compares with what the DB says, and fixes any discrepancies atomically.

Principles:
- iTerm is the authority for "what exists right now"
- CW DB is the authority for "what belongs to which Context"
- Reconciler merges these two truths
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import iterm2

from cw.constants import (
    ITERM_VAR_CONTEXT_ID,
    ITERM_VAR_WINDOW_ID,
)
from cw.db import CwDatabase

if TYPE_CHECKING:
    pass

logger = logging.getLogger("cw.reconciler")


@dataclass
class ReconcileResult:
    """
    Summary of what reconciliation found and fixed.

    @param windows_marked_closed: Windows in DB that were open but missing in iTerm.
    @param windows_marked_open: Windows in DB that were closed but found in iTerm.
    @param windows_updated: Windows whose layout/geometry was refreshed.
    @param untracked_windows: iTerm windows not belonging to any Context.
    """
    windows_marked_closed: int = 0
    windows_marked_open: int = 0
    windows_updated: int = 0
    untracked_windows: int = 0


async def read_iterm_window_state(iterm_window: iterm2.Window) -> dict:
    """
    Read the full state of one iTerm window: geometry, tabs, panes, CWDs.

    @param iterm_window: An iTerm2 Window object from the API.
    @returns: Dict with window info including nested tabs and panes.
    """
    frame = await iterm_window.async_get_frame()
    fullscreen = await iterm_window.async_get_fullscreen()

    tabs_data = []
    for tab_index, iterm_tab in enumerate(iterm_window.tabs):
        # Find the active session in this tab
        active_session_id = None
        try:
            if iterm_tab.current_session:
                active_session_id = iterm_tab.current_session.session_id
        except Exception:
            pass

        # Build split direction map from tab's split tree
        split_map: dict[str, str] = {}  # session_id -> "vertical" or "horizontal"
        try:
            root = iterm_tab.root
            def _walk_splitter(splitter):
                direction = "vertical" if splitter.vertical else "horizontal"
                for child in splitter.children:
                    if hasattr(child, "session_id"):
                        split_map[child.session_id] = direction
                    elif hasattr(child, "children"):
                        _walk_splitter(child)
            _walk_splitter(root)
        except Exception:
            pass

        panes_data = []
        for iterm_session in iterm_tab.sessions:
            # Read pane/session properties safely
            try:
                session_cwd = await iterm_session.async_get_variable("path")
            except Exception:
                session_cwd = ""
            try:
                session_title = await iterm_session.async_get_variable("autoName")
            except Exception:
                session_title = ""
            try:
                session_hostname = await iterm_session.async_get_variable("hostname")
            except Exception:
                session_hostname = ""
            try:
                session_username = await iterm_session.async_get_variable("username")
            except Exception:
                session_username = ""
            try:
                profile_name = await iterm_session.async_get_variable("profileName")
            except Exception:
                profile_name = ""
            try:
                profile = await iterm_session.async_get_profile()
                font = profile.normal_font or ""
            except Exception:
                font = ""

            panes_data.append({
                "iterm_id": iterm_session.session_id,
                "title": session_title or "",
                "cwd": session_cwd or "",
                "hostname": session_hostname or "",
                "username": session_username or "",
                "profile": profile_name or "",
                "font": font,
                "split_direction": split_map.get(iterm_session.session_id),
                "relative_size": None,
                "is_active": iterm_session.session_id == active_session_id,
            })

        # Check if this tab is selected
        selected_tab = iterm_window.current_tab
        is_selected = (selected_tab is not None and iterm_tab.tab_id == selected_tab.tab_id)

        tabs_data.append({
            "iterm_id": iterm_tab.tab_id,
            "title": await _safe_tab_title(iterm_tab),
            "tab_order": tab_index,
            "is_selected": is_selected,
            "panes": panes_data,
        })

    return {
        "iterm_id": iterm_window.window_id,
        "frame_x": frame.origin.x if frame else None,
        "frame_y": frame.origin.y if frame else None,
        "frame_width": frame.size.width if frame else None,
        "frame_height": frame.size.height if frame else None,
        "fullscreen": fullscreen,
        "tabs": tabs_data,
    }


async def _safe_tab_title(iterm_tab: iterm2.Tab) -> str:
    """
    Read a tab's title using multiple fallbacks.

    Priority: titleOverride (user-set) → title → first session autoName.

    @param iterm_tab: An iTerm2 Tab object.
    @returns: Tab title string.
    """
    # 1. User-set title override
    try:
        title = await iterm_tab.async_get_variable("titleOverride")
        if title:
            return title
    except Exception:
        pass

    # 2. Tab's computed title
    try:
        title = await iterm_tab.async_get_variable("title")
        if title:
            return title
    except Exception:
        pass

    # 3. First session's auto name
    try:
        if iterm_tab.sessions:
            title = await iterm_tab.sessions[0].async_get_variable("autoName")
            if title:
                return title
    except Exception:
        pass

    return ""


async def reconcile(
    app: iterm2.App,
    database: CwDatabase,
) -> ReconcileResult:
    """
    Full reconciliation: compare DB state with live iTerm state.

    Algorithm:
    1. Read all iTerm windows and their CW user variables.
    2. For each iTerm window WITH a CW context variable:
       - Find the CW window in DB via id_mapping or user variable.
       - Update its layout, geometry, and mark as open.
    3. For each CW window marked open in DB but NOT found in iTerm:
       - Mark as closed (is_open=false). Do NOT remove from Context.
    4. Save a reconciliation snapshot for each affected Context.

    @param app: The iTerm2 App singleton.
    @param database: CW database instance.
    @returns: Summary of what changed.
    """
    result = ReconcileResult()

    # Gather all live iTerm window IDs and their CW associations
    live_iterm_window_ids: set[str] = set()
    iterm_windows_with_cw: dict[str, dict] = {}  # iterm_window_id -> state_dict

    for iterm_window in app.terminal_windows:
        live_iterm_window_ids.add(iterm_window.window_id)

        # Check if this window has CW user variables
        try:
            cw_context_id = await _get_window_cw_var(iterm_window, ITERM_VAR_CONTEXT_ID)
            cw_window_id = await _get_window_cw_var(iterm_window, ITERM_VAR_WINDOW_ID)
        except Exception:
            cw_context_id = None
            cw_window_id = None

        if cw_context_id and cw_window_id:
            # This window belongs to a CW Context
            window_state = await read_iterm_window_state(iterm_window)
            window_state["cw_context_id"] = cw_context_id
            window_state["cw_window_id"] = cw_window_id
            iterm_windows_with_cw[iterm_window.window_id] = window_state
        else:
            # Check by id_mapping (maybe user vars weren't set yet)
            cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
            if cw_id:
                window_state = await read_iterm_window_state(iterm_window)
                cw_window = database.get_window_by_id(cw_id)
                if cw_window:
                    window_state["cw_context_id"] = cw_window.context_id
                    window_state["cw_window_id"] = cw_id
                    iterm_windows_with_cw[iterm_window.window_id] = window_state
                else:
                    result.untracked_windows += 1
            else:
                # Fallback: try to match by title, geometry, tabs, CWD
                match = await _fallback_match_window(iterm_window, database, app)
                if match:
                    cw_window_id, cw_context_id = match
                    # Save per-pane fonts from DB BEFORE sync overwrites them
                    cw_win_pre = database.get_window_by_id(cw_window_id)
                    saved_fonts: dict[str, str] = {}  # cwd -> font
                    if cw_win_pre:
                        for tab in cw_win_pre.tabs:
                            for pane in tab.panes:
                                if pane.font and pane.cwd:
                                    saved_fonts[pane.cwd] = pane.font
                    window_state = await read_iterm_window_state(iterm_window)
                    window_state["cw_context_id"] = cw_context_id
                    window_state["cw_window_id"] = cw_window_id
                    window_state["_saved_fonts"] = saved_fonts
                    iterm_windows_with_cw[iterm_window.window_id] = window_state
                    # Re-establish mapping and user vars
                    database.set_mapping(cw_window_id, iterm_window.window_id, "window")
                    try:
                        cw_win = database.get_window_by_id(cw_window_id)
                        ctx = database.get_context_by_id(cw_context_id)
                        if cw_win and ctx:
                            await _set_window_cw_vars_reconcile(
                                iterm_window, cw_context_id, cw_window_id,
                                ctx.name, cw_win.name,
                            )
                    except Exception:
                        logger.exception("Failed to re-set CW vars after fallback match")
                    logger.info(
                        "Fallback matched iTerm window %s to CW window %s",
                        iterm_window.window_id, cw_window_id,
                    )
                else:
                    result.untracked_windows += 1

    # Update CW windows that are live in iTerm
    affected_context_ids: set[str] = set()
    for iterm_id, state in iterm_windows_with_cw.items():
        cw_window_id = state["cw_window_id"]
        cw_window = database.get_window_by_id(cw_window_id)
        if not cw_window:
            logger.warning(
                "iTerm window %s has CW ID %s but not found in DB — skipping",
                iterm_id, cw_window_id,
            )
            continue

        # Update mapping
        database.set_mapping(cw_window_id, iterm_id, "window")

        # Update geometry
        database.update_window_state(
            cw_window_id,
            is_open=True,
            frame_x=state["frame_x"],
            frame_y=state["frame_y"],
            frame_width=state["frame_width"],
            frame_height=state["frame_height"],
            fullscreen=state["fullscreen"],
        )

        # Sync tab/pane layout
        database.sync_window_layout(cw_window_id, state["tabs"])

        # Restore saved per-pane fonts (from before sync overwrote them)
        saved_fonts = state.get("_saved_fonts", {})
        if saved_fonts:
            iterm_window_obj = app.get_window_by_id(iterm_id)
            if iterm_window_obj:
                for iterm_tab in iterm_window_obj.tabs:
                    for iterm_session in iterm_tab.sessions:
                        try:
                            cwd = await iterm_session.async_get_variable("path")
                            if cwd and cwd in saved_fonts:
                                profile = await iterm_session.async_get_profile()
                                current_font = profile.normal_font or ""
                                saved_font = saved_fonts[cwd]
                                if current_font != saved_font:
                                    await profile.async_set_normal_font(saved_font)
                                    logger.info("Restored font '%s' for session in %s", saved_font, cwd)
                        except Exception:
                            pass

        # Maximize fallback-matched windows (may be tiny after restart)
        if state.get("_saved_fonts") is not None:  # was fallback-matched
            iterm_window_obj = app.get_window_by_id(iterm_id)
            if iterm_window_obj:
                from cw.daemon import _maximize_window
                try:
                    await _maximize_window(iterm_window_obj)
                except Exception:
                    pass

        if not cw_window.is_open:
            result.windows_marked_open += 1
        result.windows_updated += 1
        affected_context_ids.add(state["cw_context_id"])

    # Find CW windows that DB says are open but iTerm doesn't have
    all_active_window_mappings = database.get_all_active_mappings("window")
    for mapping in all_active_window_mappings:
        if mapping.iterm_id not in live_iterm_window_ids:
            # Window is gone from iTerm — mark as closed
            cw_window = database.get_window_by_id(mapping.cw_id)
            if cw_window and cw_window.is_open:
                # Save snapshot BEFORE marking closed (preserves tab/pane data)
                database.save_snapshot(cw_window.context_id, "before_reconcile_close")
                database.update_window_state(mapping.cw_id, is_open=False)
                database.deactivate_mappings_for_cw_id(mapping.cw_id)
                result.windows_marked_closed += 1
                affected_context_ids.add(cw_window.context_id)
                logger.info(
                    "Window %s (%s) no longer in iTerm — marked closed",
                    cw_window.name, mapping.cw_id,
                )

    # Save reconciliation snapshot for each affected context
    for context_id in affected_context_ids:
        database.save_snapshot(context_id, "reconciliation")

    logger.info(
        "Reconciliation complete: updated=%d, marked_closed=%d, "
        "marked_open=%d, untracked=%d",
        result.windows_updated, result.windows_marked_closed,
        result.windows_marked_open, result.untracked_windows,
    )
    return result


async def get_live_status(
    app: iterm2.App,
    database: CwDatabase,
) -> dict:
    """
    Build a live status report comparing DB state with iTerm reality.

    Used by `cw list` to show accurate status AND discrepancies.

    @param app: The iTerm2 App singleton.
    @param database: CW database instance.
    @returns: Dict with 'contexts' list and 'discrepancies' list.
    """
    # Gather live iTerm window IDs
    live_iterm_ids: set[str] = set()
    for iterm_window in app.terminal_windows:
        live_iterm_ids.add(iterm_window.window_id)

    contexts = database.list_contexts()
    discrepancies: list[str] = []
    context_reports: list[dict] = []

    for context in contexts:
        window_reports: list[dict] = []
        for window in context.windows:
            if not window.is_member:
                continue
            iterm_id = database.get_iterm_id_for_cw(window.id)
            actually_live = iterm_id in live_iterm_ids if iterm_id else False
            db_says_open = window.is_open

            # Check for discrepancy
            if db_says_open and not actually_live:
                discrepancies.append(
                    f"⚠ Window \"{window.name}\" in \"{context.name}\" — "
                    f"DB says OPEN but not found in iTerm"
                )
            elif not db_says_open and actually_live:
                discrepancies.append(
                    f"⚠ Window \"{window.name}\" in \"{context.name}\" — "
                    f"DB says CLOSED but found in iTerm"
                )

            window_reports.append({
                "name": window.name,
                "db_open": db_says_open,
                "actually_live": actually_live,
                "id": window.id,
            })

        # Compute real status based on live state
        live_open = sum(1 for w in window_reports if w["actually_live"])
        total = len(window_reports)
        if total == 0:
            live_status = "CLOSED"
        elif live_open == 0:
            live_status = "CLOSED"
        elif live_open == total:
            live_status = "OPEN"
        else:
            live_status = "PARTIAL"

        context_reports.append({
            "name": context.name,
            "status": live_status,
            "db_status": context.status,
            "open_windows": live_open,
            "total_windows": total,
            "updated_at": context.updated_at,
            "windows": window_reports,
        })

    return {
        "contexts": context_reports,
        "discrepancies": discrepancies,
    }


async def _fallback_match_window(
    iterm_window: iterm2.Window,
    database: CwDatabase,
    app: iterm2.App | None = None,
) -> tuple[str, str] | None:
    """
    Try to match an untracked iTerm window to a CW DB window using heuristics.

    Matching levels (in priority order):
    1. Window title — CW sets "Context / Window" format; parse and match.
    2. Window geometry — compare (x, y, w, h) with DB, fuzzy +/-20px.
    3. Tab structure — number of tabs + tab titles.
    4. CWD of first pane — match against DB.

    Only considers DB windows that are marked is_member=True and have no
    active iTerm mapping (i.e. orphaned after restart).

    @param iterm_window: Untracked iTerm window to identify.
    @param database: CW database instance.
    @returns: (cw_window_id, context_id) if matched, else None.
    """
    # Gather candidate DB windows: member windows not matched to a LIVE iTerm window
    live_iterm_ids = {w.window_id for w in app.terminal_windows} if app else set()
    candidates: list[tuple] = []  # (window, context)
    for context in database.list_contexts():
        for window in context.windows:
            if not window.is_member:
                continue
            # Skip only if mapping points to a LIVE iTerm window
            existing_iterm_id = database.get_iterm_id_for_cw(window.id)
            if existing_iterm_id and existing_iterm_id in live_iterm_ids:
                continue
            candidates.append((window, context))

    if not candidates:
        return None

    # Skip Hotkey Window (transparent, no title bar — not a normal window)
    try:
        first_session = iterm_window.current_tab.sessions[0] if iterm_window.current_tab else None
        if first_session:
            profile_name = await first_session.async_get_variable("profileName") or ""
            if profile_name == "Hotkey Window":
                return None
    except Exception:
        pass

    # Read iTerm window state for comparison
    iterm_state = await read_iterm_window_state(iterm_window)

    # Get iTerm window title
    iterm_title = ""
    try:
        iterm_title = await iterm_window.async_get_variable("titleOverride") or ""
    except Exception:
        pass

    # Level 1: Window title matching ("Context / Window" format)
    if iterm_title and " / " in iterm_title:
        parts = iterm_title.split(" / ", 1)
        title_ctx_name = parts[0].strip()
        title_win_name = parts[1].strip()
        for window, context in candidates:
            if context.name == title_ctx_name and window.name == title_win_name:
                logger.info("Fallback L1 (title): '%s' matched", iterm_title)
                return window.id, context.id

    # Level 2: Geometry matching (fuzzy +/-20px)
    GEOM_TOLERANCE = 20.0
    ix, iy = iterm_state.get("frame_x"), iterm_state.get("frame_y")
    iw, ih = iterm_state.get("frame_width"), iterm_state.get("frame_height")
    if ix is not None and iw is not None:
        for window, context in candidates:
            if window.frame_x is None or window.frame_width is None:
                continue
            if (abs((window.frame_x or 0) - (ix or 0)) <= GEOM_TOLERANCE
                    and abs((window.frame_y or 0) - (iy or 0)) <= GEOM_TOLERANCE
                    and abs((window.frame_width or 0) - (iw or 0)) <= GEOM_TOLERANCE
                    and abs((window.frame_height or 0) - (ih or 0)) <= GEOM_TOLERANCE):
                logger.info(
                    "Fallback L2 (geometry): matched CW window '%s' in '%s'",
                    window.name, context.name,
                )
                return window.id, context.id

    # Level 3: Tab structure (count + titles)
    iterm_tab_count = len(iterm_state.get("tabs", []))
    iterm_tab_titles = [t.get("title", "") for t in iterm_state.get("tabs", [])]
    best_tab_match = None
    best_tab_score = 0
    for window, context in candidates:
        if len(window.tabs) != iterm_tab_count or iterm_tab_count == 0:
            continue
        db_tab_titles = [t.title for t in window.tabs]
        matching_titles = sum(
            1 for a, b in zip(iterm_tab_titles, db_tab_titles)
            if a and b and a == b
        )
        score = matching_titles / iterm_tab_count if iterm_tab_count else 0
        if score > best_tab_score and score >= 0.5:
            best_tab_score = score
            best_tab_match = (window, context)
    if best_tab_match:
        window, context = best_tab_match
        logger.info(
            "Fallback L3 (tabs): matched CW window '%s' in '%s' (score=%.1f)",
            window.name, context.name, best_tab_score,
        )
        return window.id, context.id

    # Level 4: CWD of first pane
    iterm_tabs = iterm_state.get("tabs", [])
    first_cwd = ""
    if iterm_tabs:
        panes = iterm_tabs[0].get("panes", [])
        if panes:
            first_cwd = panes[0].get("cwd", "")
    if first_cwd:
        for window, context in candidates:
            if not window.tabs:
                continue
            first_tab = window.tabs[0]
            if not first_tab.panes:
                continue
            db_cwd = first_tab.panes[0].cwd
            if db_cwd and db_cwd == first_cwd:
                logger.info(
                    "Fallback L4 (CWD): matched CW window '%s' in '%s' via cwd='%s'",
                    window.name, context.name, first_cwd,
                )
                return window.id, context.id

    return None


async def _set_window_cw_vars_reconcile(
    iterm_window: iterm2.Window,
    context_id: str,
    window_id: str,
    context_name: str,
    window_name: str,
) -> None:
    """
    Re-set CW user variables on all sessions after fallback reconciliation.

    Same as daemon's _set_window_cw_vars but lives in reconciler to avoid
    circular imports.

    @param iterm_window: The iTerm2 Window to tag.
    @param context_id: CW Context UUID.
    @param window_id: CW Window UUID.
    @param context_name: Human-readable Context name.
    @param window_name: Human-readable Window name.
    """
    for tab in iterm_window.tabs:
        for session in tab.sessions:
            try:
                await session.async_set_variable(ITERM_VAR_CONTEXT_ID, context_id)
                await session.async_set_variable(ITERM_VAR_WINDOW_ID, window_id)
                await session.async_set_variable("user.cw_context_name", context_name)
                await session.async_set_variable("user.cw_window_name", window_name)
                badge = f"{context_name} / {window_name}" if window_name else context_name
                profile = await session.async_get_profile()
                await profile.async_set_badge_text(badge)
            except Exception:
                logger.exception("Failed to set CW vars on session %s", session.session_id)


async def _get_window_cw_var(
    iterm_window: iterm2.Window, variable_name: str,
) -> str | None:
    """
    Read a CW user variable from the first session in a window.

    iTerm user variables are set on sessions, so we check the first
    session of the first tab as the representative.

    @param iterm_window: An iTerm2 Window object.
    @param variable_name: Variable name (e.g. "user.cw_context_id").
    @returns: Variable value, or None.
    """
    for tab in iterm_window.tabs:
        for session in tab.sessions:
            try:
                value = await session.async_get_variable(variable_name)
                if value:
                    return value
            except Exception:
                continue
    return None
