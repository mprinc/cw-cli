"""
CW Daemon — long-running iTerm2 script that continuously watches
terminal state and persists it to SQLite.

This script is designed to run as an iTerm2 AutoLaunch script:
    ~/Library/Application Support/iTerm2/Scripts/AutoLaunch/cw_daemon.py

Architecture:
    1. Connects to iTerm2 via Python API
    2. Runs initial reconciliation (catch up on missed changes)
    3. Starts three concurrent monitors (layout, session termination, new session)
    4. Runs a Unix socket server for CLI commands
    5. Runs periodic checkpoints

CRITICAL SAFETY RULE:
    Every event handler is wrapped in try/except. If CW crashes,
    iTerm must continue working normally. CW is a parasite that
    observes — it must never break the host.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import iterm2

from cw.constants import (
    CHECKPOINT_INTERVAL_SECONDS,
    CW_HOME,
    DAEMON_LOG_PATH,
    HISTORY_DIR,
    DEFAULT_HISTORY_MAX_COMMANDS,
    ITERM_VAR_CONTEXT_ID,
    ITERM_VAR_WINDOW_ID,
    SOCKET_BUFFER_SIZE,
    SOCKET_PATH,
)
from cw.db import CwDatabase
from cw.reconciler import (
    get_live_status,
    read_iterm_window_state,
    reconcile,
)

# ─── Logging setup ─────────────────────────────────────────────────

CW_HOME.mkdir(parents=True, exist_ok=True)

from logging.handlers import RotatingFileHandler
from cw.constants import DAEMON_LOG_MAX_BYTES, DAEMON_LOG_BACKUP_COUNT

_log_handler = RotatingFileHandler(
    str(DAEMON_LOG_PATH),
    maxBytes=DAEMON_LOG_MAX_BYTES,
    backupCount=DAEMON_LOG_BACKUP_COUNT,
)
_log_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
logging.basicConfig(handlers=[_log_handler], level=logging.INFO)
logger = logging.getLogger("cw.daemon")


# ─── Global state ──────────────────────────────────────────────────

import time as _time

# Timestamp of last sync (used to avoid redundant checkpoint if a
# monitor already synced recently)
_last_sync_time: float = 0


def _mark_synced():
    """Record that a sync just happened."""
    global _last_sync_time
    _last_sync_time = _time.monotonic()


def _seconds_since_last_sync() -> float:
    """How many seconds since the last sync."""
    return _time.monotonic() - _last_sync_time


# ─── Main entry point ─────────────────────────────────────────────

async def main(connection: iterm2.Connection) -> None:
    """
    Main daemon coroutine. Called by iterm2.run_forever().

    Sets up the database, runs reconciliation, then starts all
    monitors and the socket server concurrently.

    @param connection: iTerm2 API connection object.
    """
    logger.info("CW daemon starting")

    # Initialize database
    database = CwDatabase()
    database.init_schema()
    logger.info("Database ready at %s", database.db_path)

    # Get the iTerm App singleton
    app = await iterm2.async_get_app(connection)

    # Wait for iTerm to finish restoring windows before reconciliation.
    # At daemon startup, app.terminal_windows may be empty because iTerm
    # hasn't created windows yet. Poll until at least one window appears.
    import asyncio as _asyncio
    for _attempt in range(10):
        app = await iterm2.async_get_app(connection)
        if app.terminal_windows:
            break
        logger.info("Waiting for iTerm windows to appear (%d/10)...", _attempt + 1)
        await _asyncio.sleep(1)

    # Run initial reconciliation to catch up on anything missed
    try:
        app = await iterm2.async_get_app(connection)
        result = await reconcile(app, database)
        logger.info("Initial reconciliation: %s", result)
    except Exception:
        logger.exception("Initial reconciliation failed — continuing anyway")

    # Set HISTFILE on ALL existing sessions (tracked and untracked)
    try:
        await _ensure_all_sessions_have_histfile(app, database)
    except Exception:
        logger.exception("Failed to set HISTFILE on existing sessions")

    # Auto-start menu bar app if not already running
    try:
        import subprocess as _sp
        from cw.constants import CW_HOME
        pid_file = CW_HOME / "menubar.pid"
        menu_running = False
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, 0)
                menu_running = True
            except (ValueError, OSError):
                pid_file.unlink(missing_ok=True)
        if not menu_running:
            menu_app = Path(__file__).parent.parent.parent / "CW Menu.app"
            if menu_app.exists():
                cmd = [str(menu_app / "Contents" / "MacOS" / "CW Menu")]
            else:
                import sys as _sys
                cmd = [_sys.executable, "-m", "cw.menubar"]
            proc = _sp.Popen(cmd, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True)
            pid_file.write_text(str(proc.pid))
            logger.info("Auto-started CW Menu (PID %d)", proc.pid)
    except Exception:
        logger.debug("Failed to auto-start CW Menu")

    # Start all concurrent tasks
    await asyncio.gather(
        _monitor_layout_changes(connection, app, database),
        _monitor_session_termination(connection, app, database),
        _monitor_new_sessions(connection, app, database),
        _monitor_focus_changes(connection, app, database),
        _periodic_checkpoint(app, database),
        _socket_server(app, database),
    )


# ─── Layout change monitor ────────────────────────────────────────

async def _monitor_layout_changes(
    connection: iterm2.Connection,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Watch for layout changes (tabs moved, panes split/closed, windows resized).

    Uses callback-style subscription instead of LayoutChangeMonitor class,
    which doesn't fire reliably in AutoLaunch scripts.
    """
    async def _on_layout_change(connection, notification):
        try:
            logger.info("Layout change detected (callback)")
            await _handle_layout_change(app, database)
            _mark_synced()
        except Exception:
            logger.exception("Error handling layout change")

    try:
        token = await iterm2.notifications.async_subscribe_to_layout_change_notification(
            connection, _on_layout_change,
        )
        logger.info("Layout change subscription active (callback style)")
        # Keep alive — if this coroutine ends, gather() would finish
        while True:
            await asyncio.sleep(3600)
    except Exception:
        logger.exception("Layout change subscription failed")


async def _handle_layout_change(
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Called when iTerm layout changes. Re-reads all tracked windows
    and updates their layout in the database.

    @param app: iTerm2 App singleton.
    @param database: CW database instance.
    """
    app = await iterm2.async_get_app(app.connection)

    # Track which window is currently focused (for "cw focus" last-used logic)
    current_iterm_window = app.current_terminal_window
    if current_iterm_window:
        current_cw_id = database.get_cw_id_for_iterm(current_iterm_window.window_id)
        if current_cw_id:
            cw_win = database.get_window_by_id(current_cw_id)
            if cw_win:
                ctx = database.get_context_by_id(cw_win.context_id)
                if ctx:
                    _last_focused_window_per_context[ctx.name] = current_cw_id

    active_mappings = database.get_all_active_mappings("window")
    live_window_ids = {w.window_id for w in app.terminal_windows}

    for mapping in active_mappings:
        if mapping.iterm_id in live_window_ids:
            # Window still exists — update its layout
            iterm_window = app.get_window_by_id(mapping.iterm_id)
            if iterm_window:
                window_state = await read_iterm_window_state(iterm_window)
                database.update_window_state(
                    mapping.cw_id,
                    frame_x=window_state["frame_x"],
                    frame_y=window_state["frame_y"],
                    frame_width=window_state["frame_width"],
                    frame_height=window_state["frame_height"],
                    fullscreen=window_state["fullscreen"],
                )
                if window_state["tabs"]:
                    database.sync_window_layout(mapping.cw_id, window_state["tabs"])
                else:
                    logger.warning("Layout callback: window %s has 0 tabs — skipping sync", mapping.cw_id)
        else:
            # Window disappeared — mark as closed
            cw_window = database.get_window_by_id(mapping.cw_id)
            if cw_window and cw_window.is_open:
                # Save snapshot BEFORE marking closed
                database.save_snapshot(cw_window.context_id, "window_close")
                database.update_window_state(mapping.cw_id, is_open=False)
                database.deactivate_mappings_for_cw_id(mapping.cw_id)
                logger.info("Window '%s' closed (detected by layout change)", cw_window.name)

    _mark_synced()


# ─── Session termination monitor ──────────────────────────────────

async def _monitor_session_termination(
    connection: iterm2.Connection,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Watch for session (pane) termination events.

    When a session ends, we update the parent tab/window layout.
    """
    try:
        async with iterm2.SessionTerminationMonitor(connection) as monitor:
            logger.info("SessionTerminationMonitor started")
            while True:
                session_id = await monitor.async_get()
                try:
                    cw_id = database.get_cw_id_for_iterm(session_id)
                    if cw_id:
                        database.deactivate_mappings_for_cw_id(cw_id)
                        logger.info("Session %s terminated (CW pane %s)", session_id, cw_id)
                    _mark_synced()
                except Exception:
                    logger.exception("Error handling session termination %s", session_id)
    except Exception:
        logger.exception("SessionTerminationMonitor crashed — will not restart")


# ─── New session monitor ──────────────────────────────────────────

async def _monitor_new_sessions(
    connection: iterm2.Connection,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Watch for new sessions being created.

    If a new session appears in a tracked window, update the layout.
    """
    try:
        async with iterm2.NewSessionMonitor(connection) as monitor:
            logger.info("NewSessionMonitor started")
            while True:
                session_id = await monitor.async_get()
                try:
                    _mark_synced()
                    # Immediately set up HISTFILE for EVERY new session
                    # (even untracked ones — so history is preserved if later joined)
                    await _setup_session_histfile(app, database, session_id)
                except Exception:
                    logger.exception("Error handling new session %s", session_id)
    except Exception:
        logger.exception("NewSessionMonitor crashed — will not restart")


# ─── Focus change monitor ─────────────────────────────────────────

async def _monitor_focus_changes(
    connection: iterm2.Connection,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Watch for focus changes (window/tab/session switches).

    On each focus change, sync the focused window's layout to DB.
    This compensates for LayoutChangeMonitor not firing reliably.
    """
    try:
        async with iterm2.FocusMonitor(connection) as monitor:
            logger.info("FocusMonitor started")
            while True:
                update = await monitor.async_get_next_update()
                try:
                    # On any focus change, sync the now-focused window
                    current_window = app.current_terminal_window
                    if current_window:
                        cw_id = database.get_cw_id_for_iterm(current_window.window_id)
                        if cw_id:
                            window_state = await read_iterm_window_state(current_window)
                            database.update_window_state(
                                cw_id,
                                frame_x=window_state["frame_x"],
                                frame_y=window_state["frame_y"],
                                frame_width=window_state["frame_width"],
                                frame_height=window_state["frame_height"],
                                fullscreen=window_state["fullscreen"],
                            )
                            database.sync_window_layout(cw_id, window_state["tabs"])
                            # Track last focused window per context
                            cw_win = database.get_window_by_id(cw_id)
                            if cw_win:
                                ctx = database.get_context_by_id(cw_win.context_id)
                                if ctx:
                                    _last_focused_window_per_context[ctx.name] = cw_id
                            _mark_synced()
                except Exception:
                    logger.exception("Error handling focus change")
    except Exception:
        logger.exception("FocusMonitor crashed — will not restart")


# ─── Periodic checkpoint ──────────────────────────────────────────

async def _periodic_checkpoint(
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Every CHECKPOINT_INTERVAL_SECONDS, if changes have occurred,
    re-read full state of all tracked windows and persist.

    This is the safety net — even if an event was missed, the
    checkpoint will catch the drift.
    """
    while True:
        try:
            await asyncio.sleep(CHECKPOINT_INTERVAL_SECONDS)
            # Skip if a monitor already synced recently (within 4s)
            if _seconds_since_last_sync() < CHECKPOINT_INTERVAL_SECONDS - 1:
                continue
            await _do_checkpoint(app, database)
            _mark_synced()
        except Exception:
            logger.exception("Checkpoint error")


async def _do_checkpoint(
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Perform a full checkpoint: sync tracked windows + ensure HISTFILE health.

    @param app: iTerm2 App singleton.
    @param database: CW database instance.
    """
    app = await iterm2.async_get_app(app.connection)

    # 1. Sync all tracked windows
    active_mappings = database.get_all_active_mappings("window")
    for mapping in active_mappings:
        iterm_window = app.get_window_by_id(mapping.iterm_id)
        if iterm_window:
            window_state = await read_iterm_window_state(iterm_window)
            database.update_window_state(
                mapping.cw_id,
                frame_x=window_state["frame_x"],
                frame_y=window_state["frame_y"],
                frame_width=window_state["frame_width"],
                frame_height=window_state["frame_height"],
                fullscreen=window_state["fullscreen"],
            )
            if window_state["tabs"]:
                database.sync_window_layout(mapping.cw_id, window_state["tabs"])
            else:
                logger.warning("Checkpoint: window %s has 0 tabs — skipping sync", mapping.cw_id)

    # 2. Ensure every session has HISTFILE + try to pair untracked windows
    tracked_iterm_ids = {m.iterm_id for m in active_mappings}
    for iterm_window in app.terminal_windows:
        # Ensure every session has HISTFILE (but do NOT auto-pair — that's only for reconciliation)
        for tab in iterm_window.tabs:
            for session in tab.sessions:
                cw_pane_id = database.get_cw_id_for_iterm(session.session_id)
                if not cw_pane_id:
                    await _setup_session_histfile(app, database, session.session_id)

    if active_mappings:
        logger.info("Checkpoint: synced %d window(s)", len(active_mappings))


# ─── Unix socket server for CLI communication ─────────────────────

async def _socket_server(
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Listen for CLI commands on a Unix domain socket.

    Protocol: client sends JSON line, server responds with JSON line.
    Each request: {"cmd": "...", "args": {...}}
    Each response: {"ok": true, "data": ...} or {"ok": false, "error": "..."}
    """
    # Remove stale socket file
    if SOCKET_PATH.exists():
        SOCKET_PATH.unlink()

    server = await asyncio.start_unix_server(
        lambda r, w: _handle_client(r, w, app, database),
        path=str(SOCKET_PATH),
    )
    # Make socket accessible
    os.chmod(str(SOCKET_PATH), 0o600)
    logger.info("Socket server listening at %s", SOCKET_PATH)

    async with server:
        await server.serve_forever()


async def _handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Handle a single CLI client connection.

    Reads one JSON command, executes it, sends back one JSON response.
    """
    try:
        data = await asyncio.wait_for(
            reader.read(SOCKET_BUFFER_SIZE),
            timeout=10,
        )
        if not data:
            return

        request = json.loads(data.decode("utf-8"))
        command = request.get("cmd", "")
        args = request.get("args", {})

        # Use module-level lookup so cw reload takes effect
        import cw.daemon as _self_module
        dispatch = getattr(_self_module, '_dispatch_command', _dispatch_command)
        response = await dispatch(command, args, app, database)
        writer.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))
        await writer.drain()
    except Exception as exc:
        logger.exception("Error handling client request")
        try:
            error_response = {"ok": False, "error": str(exc)}
            writer.write(json.dumps(error_response).encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _dispatch_command(
    command: str,
    args: dict,
    app: iterm2.App,
    database: CwDatabase,
) -> dict:
    """
    Route a CLI command to the appropriate handler.

    @param command: Command name (e.g. "create", "join", "list", "close").
    @param args: Command arguments dict.
    @param app: iTerm2 App singleton.
    @param database: CW database instance.
    @returns: Response dict with "ok" and optional "data"/"error".
    """
    # "reload" is handled here directly — it reloads all CW modules
    # so code changes take effect without restarting iTerm2
    if command == "reload":
        return await _cmd_reload(args, app, database)

    # Dispatch to handler — uses dynamic import so reload takes effect
    handler = _get_handler(command)
    if not handler:
        return {"ok": False, "error": f"Unknown command: {command}"}
    return await handler(args, app, database)


def _get_handler(command: str):
    """
    Look up a command handler by name.

    This is a function (not a dict literal) so that after _cmd_reload()
    reloads the module, new/changed handlers are picked up.
    """
    handlers = {
        "create": _cmd_create,
        "join": _cmd_join,
        "open": _cmd_open,
        "close": _cmd_close,
        "save": _cmd_save,
        "list": _cmd_list,
        "status": _cmd_status,
        "current": _cmd_current,
        "all_windows": _cmd_all_windows,
        "focus": _cmd_focus,
        "focus_ref": _cmd_focus_ref,
        "focus_title": _cmd_focus_title,
        "leave": _cmd_leave,
        "close_current": _cmd_close_current,
        "rename": _cmd_rename,
        "refresh": _cmd_refresh,
        "pane_history_info": _cmd_pane_history_info,
        "windows_live": _cmd_windows_live,
        "move_tab": _cmd_move_tab,
        "health": _cmd_health,
        "merge": _cmd_merge,
        "delete_context": _cmd_delete_context,
        "search": _cmd_search,
        "_complete_iterm_titles": _cmd_complete_iterm_titles,
        "_check_hotkey_window": _cmd_check_hotkey_window,
    }
    return handlers.get(command)


async def _cmd_search(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Search through CW hierarchy (contexts, windows, tabs, panes, history, content).

    @param args: {"query": str, "depth": str, "match": str}
    """
    import re

    query = args.get("query", "")
    depth = args.get("depth", "history")
    match_type = args.get("match", "fuzzy")

    if not query:
        return {"ok": False, "error": "query is required"}

    # Depth levels in order
    LEVELS = ["context", "window", "tab", "pane", "history", "content"]
    try:
        max_depth = LEVELS.index(depth)
    except ValueError:
        return {"ok": False, "error": f"Invalid depth: {depth}"}

    # Build match function
    def _build_matcher(query_str: str, match_type: str):
        if match_type == "exact":
            q = query_str.lower()
            return lambda text: q in text.lower()
        elif match_type == "regex":
            try:
                pattern = re.compile(query_str, re.IGNORECASE)
            except re.error as e:
                return None, str(e)
            return lambda text: bool(pattern.search(text))
        else:  # fuzzy
            q_lower = query_str.lower()
            # Latin → Cyrillic transliteration (Serbian)
            lat2cyr = {
                'a': 'а', 'b': 'б', 'v': 'в', 'g': 'г', 'd': 'д', 'đ': 'ђ',
                'e': 'е', 'ž': 'ж', 'z': 'з', 'i': 'и', 'j': 'ј', 'k': 'к',
                'l': 'л', 'lj': 'љ', 'm': 'м', 'n': 'н', 'nj': 'њ', 'o': 'о',
                'p': 'п', 'r': 'р', 's': 'с', 't': 'т', 'ć': 'ћ', 'u': 'у',
                'f': 'ф', 'h': 'х', 'c': 'ц', 'č': 'ч', 'dž': 'џ', 'š': 'ш',
                'dj': 'ђ', 'zh': 'ж', 'sh': 'ш', 'ch': 'ч', 'dzh': 'џ',
            }
            cyr2lat = {
                'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'ђ': 'đ',
                'е': 'e', 'ж': 'ž', 'з': 'z', 'и': 'i', 'ј': 'j', 'к': 'k',
                'л': 'l', 'љ': 'lj', 'м': 'm', 'н': 'n', 'њ': 'nj', 'о': 'o',
                'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'ћ': 'ć', 'у': 'u',
                'ф': 'f', 'х': 'h', 'ц': 'c', 'ч': 'č', 'џ': 'dž', 'ш': 'š',
            }

            def transliterate_lat2cyr(text):
                result = ''
                i = 0
                t = text.lower()
                while i < len(t):
                    if i + 3 <= len(t) and t[i:i+3] in lat2cyr:
                        result += lat2cyr[t[i:i+3]]
                        i += 3
                    elif i + 2 <= len(t) and t[i:i+2] in lat2cyr:
                        result += lat2cyr[t[i:i+2]]
                        i += 2
                    elif t[i] in lat2cyr:
                        result += lat2cyr[t[i]]
                        i += 1
                    else:
                        result += t[i]
                        i += 1
                return result

            def transliterate_cyr2lat(text):
                result = ''
                for ch in text.lower():
                    result += cyr2lat.get(ch, ch)
                return result

            q_cyr = transliterate_lat2cyr(query_str)
            q_lat = transliterate_cyr2lat(query_str)

            def fuzzy_match(text):
                t = text.lower()
                if q_lower in t:
                    return True
                if q_cyr in t:
                    return True
                t_lat = transliterate_cyr2lat(text)
                if q_lat in t_lat:
                    return True
                return False

            return fuzzy_match

    matcher = _build_matcher(query, match_type)
    if isinstance(matcher, tuple):
        return {"ok": False, "error": f"Invalid regex: {matcher[1]}"}

    matches = []

    try:
        contexts = database.list_contexts()
        for ctx in contexts:
            ctx_path = [ctx.name]

            # context level
            if max_depth >= 0 and matcher(ctx.name):
                matches.append({
                    "path": list(ctx_path),
                    "level": "context",
                    "text": ctx.name,
                    "line": None,
                })

            if max_depth < 1:
                continue

            for win in ctx.windows:
                win_path = ctx_path + [win.name]

                if matcher(win.name):
                    matches.append({
                        "path": list(win_path),
                        "level": "window",
                        "text": win.name,
                        "line": None,
                    })

                if max_depth < 2:
                    continue

                for tab in win.tabs:
                    tab_path = win_path + [tab.title]

                    if matcher(tab.title):
                        matches.append({
                            "path": list(tab_path),
                            "level": "tab",
                            "text": tab.title,
                            "line": None,
                        })

                    if max_depth < 3:
                        continue

                    for pane in tab.panes:
                        pane_path = tab_path + [pane.cwd or pane.title or pane.id]

                        for field in [pane.cwd, pane.title]:
                            if field and matcher(field):
                                matches.append({
                                    "path": list(pane_path),
                                    "level": "pane",
                                    "text": field,
                                    "line": None,
                                })

                        if max_depth >= 4:
                            # history
                            history_file = HISTORY_DIR / f"{pane.id}.history.txt"
                            if history_file.exists():
                                try:
                                    lines = history_file.read_text(
                                        encoding="utf-8", errors="replace"
                                    ).splitlines()
                                    for line_num, line in enumerate(lines, 1):
                                        if line.strip() and matcher(line):
                                            matches.append({
                                                "path": list(pane_path),
                                                "level": "history",
                                                "text": line.strip(),
                                                "line": line_num,
                                            })
                                except OSError:
                                    pass

                        if max_depth >= 5:
                            # content — read from live iTerm session
                            try:
                                session = app.get_session_by_id(pane.id)
                                if session:
                                    contents = await session.async_get_contents()
                                    for line_num, line_obj in enumerate(contents, 1):
                                        line_text = line_obj.string
                                        if line_text.strip() and matcher(line_text):
                                            matches.append({
                                                "path": list(pane_path),
                                                "level": "content",
                                                "text": line_text.strip(),
                                                "line": line_num,
                                            })
                            except Exception:
                                pass

    except Exception as exc:
        logging.exception("search failed")
        return {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "data": {
            "matches": matches,
            "query": query,
            "match_type": match_type,
        },
    }


async def _cmd_reload(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Reload all CW Python modules so code changes take effect
    without restarting iTerm2.

    Also detects new .py files that weren't loaded at daemon start —
    those require a full iTerm restart since importlib.reload can only
    reload already-imported modules.

    Usage from CLI: `cw reload`
    """
    import importlib
    import sys as _sys

    # Modules the daemon actually uses (not CLI-only ones like cli.py, completion.py)
    DAEMON_MODULES = {"cw.constants", "cw.models", "cw.db", "cw.reconciler", "cw.daemon"}

    # Discover all .py files in src/cw/ that could be daemon modules
    cw_package_dir = Path(__file__).parent
    files_on_disk = {
        f"cw.{p.stem}"
        for p in cw_package_dir.glob("*.py")
        if p.stem != "__pycache__" and not p.stem.startswith("_")
    }
    # Only consider files that look like daemon modules (not cli, completion, etc.)
    # A "new daemon module" is one that exists on disk, is NOT in our known set,
    # and is also NOT already loaded (i.e. truly new)
    loaded_cw_modules = {
        name for name in _sys.modules if name.startswith("cw.") and not name.startswith("cw.__")
    }

    # CLI-only modules that the daemon never imports — ignore these
    cli_only_modules = files_on_disk - DAEMON_MODULES - loaded_cw_modules

    # New daemon-relevant files on disk that aren't loaded
    new_modules = (files_on_disk - loaded_cw_modules - cli_only_modules)
    # Daemon modules that were loaded but no longer exist on disk
    removed_modules = (DAEMON_MODULES & loaded_cw_modules) - files_on_disk

    # Reload all currently loaded cw.* modules
    modules_reloaded = []
    reload_errors = []
    for module_name in sorted(loaded_cw_modules):
        module = _sys.modules.get(module_name)
        if module:
            try:
                importlib.reload(module)
                modules_reloaded.append(module_name)
            except Exception as exc:
                logger.exception("Failed to reload %s", module_name)
                reload_errors.append(f"{module_name}: {exc}")

    if reload_errors:
        return {"ok": False, "error": f"Reload failed: {'; '.join(reload_errors)}"}

    # Update database instance's class to the reloaded version
    # (importlib.reload creates a new class object; existing instances keep the old one)
    import cw.db as _db_module
    database.__class__ = _db_module.CwDatabase
    # Run any pending migrations (e.g. new columns added in this reload)
    database._run_migrations()

    # Build warnings for user
    warnings = []
    if new_modules:
        names = ", ".join(sorted(new_modules))
        warnings.append(
            f"New modules detected ({names}) — these require iTerm restart to load"
        )
    if removed_modules:
        names = ", ".join(sorted(removed_modules))
        warnings.append(
            f"Removed modules still in memory ({names}) — iTerm restart recommended"
        )

    logger.info("Reloaded %d modules, warnings: %s", len(modules_reloaded), warnings)
    return {
        "ok": True,
        "data": {
            "reloaded": modules_reloaded,
            "warnings": warnings,
        },
    }


# ─── Command handlers ─────────────────────────────────────────────

async def _cmd_create(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Create a new empty Context.

    Does NOT automatically add the current window — use `cw join` for that.

    @param args: {"name": "MyProject", "description": "..."}
    """
    name = args.get("name", "").strip()
    if not name:
        return {"ok": False, "error": "Context name is required"}

    existing = database.get_context_by_name(name)
    if existing:
        return {"ok": False, "error": f"Context '{name}' already exists"}

    context = database.create_context(name, args.get("description", ""))
    database.save_snapshot(context.id, "context_created")

    logger.info("Created context '%s'", name)
    return {"ok": True, "data": {"context_id": context.id}}


async def _cmd_join(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Add the currently focused window to an existing Context.

    @param args: {"name": "MyProject", "window_name": "optional window name"}
    """
    name = args.get("name", "").strip()
    if not name:
        return {"ok": False, "error": "Context name is required"}

    context = database.get_context_by_name(name)
    if not context:
        return {"ok": False, "error": f"Context '{name}' not found"}

    # Determine target window: ref number, iTerm title, or current focused window
    ref = args.get("ref")
    iterm_title_query = args.get("iterm_title")

    if ref is not None:
        # Find window by ref number (1-based index into app.terminal_windows)
        try:
            ref_index = int(ref) - 1
            windows_list = list(app.terminal_windows)
            if ref_index < 0 or ref_index >= len(windows_list):
                return {"ok": False, "error": f"Invalid ref {ref} — use `cw windows --all` to see refs"}
            iterm_window = windows_list[ref_index]
        except (ValueError, TypeError):
            return {"ok": False, "error": f"Invalid ref: {ref}"}
    elif iterm_title_query:
        # Find window by iTerm title (case-insensitive substring match)
        iterm_window = None
        query_lower = iterm_title_query.lower()
        for w in app.terminal_windows:
            try:
                title = await w.async_get_variable("titleOverride") or ""
            except Exception:
                title = ""
            if title.lower() == query_lower or query_lower in title.lower():
                iterm_window = w
                break
        if not iterm_window:
            return {"ok": False, "error": f"No iTerm window with title matching '{iterm_title_query}'"}
    else:
        iterm_window = app.current_terminal_window
        if not iterm_window:
            return {"ok": False, "error": "No focused iTerm window found"}

    # Check if this window is already tracked
    existing_cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
    if existing_cw_id:
        return {"ok": False, "error": "This window already belongs to a Context"}

    window_state = await read_iterm_window_state(iterm_window)
    # Default window name: use iTerm window title, fall back to context name
    iterm_title = ""
    try:
        iterm_title = await iterm_window.async_get_variable("titleOverride") or ""
    except Exception:
        pass
    window_name = args.get("window_name", "").strip() or iterm_title or name

    cw_window = database.create_window(
        context_id=context.id,
        name=window_name,
        frame_x=window_state["frame_x"],
        frame_y=window_state["frame_y"],
        frame_width=window_state["frame_width"],
        frame_height=window_state["frame_height"],
        fullscreen=window_state["fullscreen"],
    )
    database.set_mapping(cw_window.id, iterm_window.window_id, "window")
    database.sync_window_layout(cw_window.id, window_state["tabs"], allow_shrink=True)
    await _set_window_cw_vars(iterm_window, context.id, cw_window.id, context.name, window_name)
    # Set window title to "Context / Window"
    try:
        title = f"{context.name} / {window_name}"
        await iterm_window.async_set_title(title)
    except Exception:
        pass
    database.save_snapshot(context.id, "window_joined")

    # Set per-pane HISTFILE for all sessions in the window
    for tab in iterm_window.tabs:
        for session in tab.sessions:
            cw_pane_id = database.get_cw_id_for_iterm(session.session_id)
            if cw_pane_id:
                await _set_pane_histfile(session, cw_pane_id, database)

    logger.info("Window '%s' joined context '%s'", window_name, name)
    return {"ok": True, "data": {"window_id": cw_window.id}}


async def _cmd_leave(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Remove a window from its Context (explicit membership change).

    The window stays open in iTerm but CW stops tracking it.
    Requires confirmation unless args["confirm"] is True.

    Target resolution (in order):
    - args["ref"]: ref number from cw windows --all
    - args["context_window"]: "Context/Window" path
    - args["iterm_title"]: iTerm window title
    - (default): current focused window

    @param args: {"confirm": bool, "ref": int?, "context_window": str?, "iterm_title": str?}
    """
    # Resolve which window to remove
    ref = args.get("ref")
    context_window = args.get("context_window")
    iterm_title_query = args.get("iterm_title")

    cw_id = None
    iterm_window = None

    if ref is not None:
        # By ref number
        try:
            ref_index = int(ref) - 1
            windows_list = list(app.terminal_windows)
            if ref_index < 0 or ref_index >= len(windows_list):
                return {"ok": False, "error": f"Invalid ref {ref}"}
            iterm_window = windows_list[ref_index]
            cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
        except (ValueError, TypeError):
            return {"ok": False, "error": f"Invalid ref: {ref}"}
    elif context_window:
        # By Context/Window path
        ctx_name, _, win_name = context_window.partition("/")
        context = database.get_context_by_name(ctx_name)
        if not context:
            return {"ok": False, "error": f"Context '{ctx_name}' not found"}
        for w in context.windows:
            if w.name == win_name and w.is_member:
                cw_id = w.id
                iterm_id = database.get_iterm_id_for_cw(w.id)
                if iterm_id:
                    iterm_window = app.get_window_by_id(iterm_id)
                break
        if not cw_id:
            return {"ok": False, "error": f"Window '{win_name}' not found in '{ctx_name}'"}
    elif iterm_title_query:
        # By iTerm title
        query_lower = iterm_title_query.lower()
        for w in app.terminal_windows:
            try:
                title = await w.async_get_variable("titleOverride") or ""
            except Exception:
                title = ""
            if title.lower() == query_lower or query_lower in title.lower():
                iterm_window = w
                cw_id = database.get_cw_id_for_iterm(w.window_id)
                break
        if not cw_id:
            return {"ok": False, "error": f"No tracked window matching '{iterm_title_query}'"}
    else:
        # Default: current focused window
        iterm_window = app.current_terminal_window
        if not iterm_window:
            return {"ok": False, "error": "No focused iTerm window found"}
        cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)

    if not cw_id:
        return {"ok": False, "error": "Window is not tracked by any Context"}

    cw_window = database.get_window_by_id(cw_id)
    if not cw_window:
        return {"ok": False, "error": "Window not found in database"}

    context = database.get_context_by_id(cw_window.context_id)
    context_name = context.name if context else "?"

    # Ask for confirmation if not already confirmed
    if not args.get("confirm"):
        return {
            "ok": False,
            "error": "confirm",
            "data": {
                "context_name": context_name,
                "window_name": cw_window.name,
            },
        }

    # Save snapshot before removing
    if context:
        database.save_snapshot(context.id, "before_leave")

    # Remove membership
    database.update_window_state(cw_id, is_member=False, is_open=False)
    database.deactivate_mappings_for_cw_id(cw_id)

    # Clear CW user variables from all sessions in this window
    if not iterm_window:
        logger.info("Window '%s' left context '%s' (no iTerm window)", cw_window.name, context_name)
        return {"ok": True, "data": {"context_name": context_name, "window_name": cw_window.name}}
    for tab in iterm_window.tabs:
        for session in tab.sessions:
            try:
                await session.async_set_variable(ITERM_VAR_CONTEXT_ID, "")
                await session.async_set_variable(ITERM_VAR_WINDOW_ID, "")
                await session.async_set_variable("user.cw_context_name", "")
                await session.async_set_variable("user.cw_window_name", "")
                # Clear badge
                profile = await session.async_get_profile()
                await profile.async_set_badge_text("")
            except Exception:
                pass

    logger.info("Window '%s' left context '%s'", cw_window.name, context_name)
    return {"ok": True, "data": {"context_name": context_name, "window_name": cw_window.name}}


async def _sync_source_after_move(
    source_cw_id: str | None,
    source_iterm_window,
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    After moving a tab out of a window, sync the source window's DB state.

    If the source iTerm window no longer exists (last tab was moved out),
    mark it closed and remove membership. If it still exists, re-sync layout.
    """
    if not source_cw_id:
        return
    app = await iterm2.async_get_app(app.connection)
    source_iterm = app.get_window_by_id(source_iterm_window.window_id)
    if source_iterm:
        src_state = await read_iterm_window_state(source_iterm)
        database.sync_window_layout(source_cw_id, src_state["tabs"], allow_shrink=True)
    else:
        # Source window was closed (last tab moved out) — remove from context
        database.update_window_state(source_cw_id, is_open=False, is_member=False)
        database.deactivate_mappings_for_cw_id(source_cw_id)
        logger.info("Source window removed from context (all tabs moved out)")


async def _cmd_move_tab(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Move the current tab to a Context/Window.

    If the Context or Window don't exist, asks for confirmation
    before creating them.

    @param args: {
        "context_name": str,
        "window_name": str,
        "confirm_create": bool,
        "create_context": bool (optional),
        "create_window": bool (optional),
    }
    """
    context_name = args.get("context_name", "").strip()
    window_name = args.get("window_name", "").strip()
    confirm_create = args.get("confirm_create", False)

    if not context_name or not window_name:
        return {"ok": False, "error": "Both context_name and window_name are required"}

    # Get the current tab and session
    current_window = app.current_terminal_window
    if not current_window:
        return {"ok": False, "error": "No focused iTerm window found"}
    current_tab = current_window.current_tab
    if not current_tab:
        return {"ok": False, "error": "No current tab found"}

    # Remember source window for cleanup after move
    source_iterm_window = current_window
    source_cw_id = database.get_cw_id_for_iterm(current_window.window_id)

    # Check if context exists
    context = database.get_context_by_name(context_name)
    if not context:
        if not confirm_create:
            return {"ok": False, "error": "confirm_context"}
        # Create the context
        context = database.create_context(context_name)
        database.save_snapshot(context.id, "context_created")
        logger.info("Created context '%s' for move_tab", context_name)

    # Find target window in the context
    target_cw_window = None
    target_iterm_window = None
    for w in context.windows:
        if w.name == window_name and w.is_member:
            target_cw_window = w
            if w.is_open:
                iterm_id = database.get_iterm_id_for_cw(w.id)
                if iterm_id:
                    target_iterm_window = app.get_window_by_id(iterm_id)
            break

    if not target_cw_window:
        if not confirm_create and not args.get("create_window"):
            return {"ok": False, "error": "confirm_window"}
        # Move tab to its own new window using iTerm2 native API
        # async_move_to_window() takes NO arguments — it creates a new window
        try:
            # Tab must not be the only tab in the window
            source_window = None
            for w in app.terminal_windows:
                for t in w.tabs:
                    if t.tab_id == current_tab.tab_id:
                        source_window = w
                        break
                if source_window:
                    break

            if source_window and len(source_window.tabs) < 2:
                # Only 1 tab — can't "move" it, it's already alone.
                # Just register this window in the new context instead
                target_iterm_window = source_window
            else:
                target_iterm_window = await current_tab.async_move_to_window()

            if not target_iterm_window:
                return {"ok": False, "error": "Failed to move tab to new window"}

        except Exception as exc:
            logger.exception("Failed to move tab to new window")
            return {"ok": False, "error": f"Failed to move tab: {exc}"}

        # Register the new window in CW
        window_state = await read_iterm_window_state(target_iterm_window)
        target_cw_window = database.create_window(
            context_id=context.id,
            name=window_name,
            frame_x=window_state["frame_x"],
            frame_y=window_state["frame_y"],
            frame_width=window_state["frame_width"],
            frame_height=window_state["frame_height"],
            fullscreen=window_state["fullscreen"],
        )
        database.set_mapping(target_cw_window.id, target_iterm_window.window_id, "window")
        database.sync_window_layout(target_cw_window.id, window_state["tabs"], allow_shrink=True)
        await _set_window_cw_vars(
            target_iterm_window, context.id, target_cw_window.id,
            context.name, window_name,
        )
        # Set window title — wait for iTerm to finish its own title setup first
        await asyncio.sleep(0.5)
        try:
            # Refresh reference after move
            app = await iterm2.async_get_app(app.connection)
            fresh_window = app.get_window_by_id(target_iterm_window.window_id)
            if fresh_window:
                await fresh_window.async_set_title(f"{context_name} / {window_name}")
        except Exception:
            pass
        await _sync_source_after_move(source_cw_id, source_iterm_window, app, database)

        # Track last-focused window in target context
        _last_focused_window_per_context[context_name] = target_cw_window.id

        database.save_snapshot(context.id, "tab_moved")
        logger.info("Moved tab to new window '%s' in context '%s'", window_name, context_name)
        return {"ok": True}

    # Target window exists — move tab into it
    if not target_iterm_window:
        return {"ok": False, "error": f"Window '{window_name}' exists but is not open. Open it first with: cw open {context_name}/{window_name}"}

    try:
        # Move tab to existing window using async_set_tabs
        # This appends the current tab to the target window's tab list
        existing_tabs = list(target_iterm_window.tabs)
        existing_tabs.append(current_tab)
        await target_iterm_window.async_set_tabs(existing_tabs)
    except Exception as exc:
        logger.exception("Failed to move tab to existing window")
        return {"ok": False, "error": f"Failed to move tab: {exc}"}

    # Re-sync target window layout
    window_state = await read_iterm_window_state(target_iterm_window)
    database.sync_window_layout(target_cw_window.id, window_state["tabs"], allow_shrink=True)

    await _sync_source_after_move(source_cw_id, source_iterm_window, app, database)

    # Track last-focused window in target context
    _last_focused_window_per_context[context_name] = target_cw_window.id

    database.save_snapshot(context.id, "tab_moved")
    logger.info("Moved tab to existing window '%s' in context '%s'", window_name, context_name)
    return {"ok": True}


async def _cmd_windows_live(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Read LIVE window/tab/pane state from iTerm for a specific context.

    Unlike reading from DB, this always reflects the current iTerm state.
    Also persists the state to DB as a side effect (keeps DB fresh).

    @param args: {"context_name": str}
    """
    context_name = args.get("context_name", "").strip()
    if not context_name:
        return {"ok": False, "error": "context_name is required"}

    context = database.get_context_by_name(context_name)
    if not context:
        return {"ok": False, "error": f"Context '{context_name}' not found"}

    # Determine which window `cw go <context>` would jump to
    # (last focused window in this context, or first open)
    last_focused_cw_id = _last_focused_window_per_context.get(context_name)

    windows_data = []
    first_open_cw_id = None
    for cw_window in context.windows:
        if not cw_window.is_member:
            continue

        window_info = {
            "id": cw_window.id,
            "name": cw_window.name,
            "is_open": cw_window.is_open,
            "is_current": False,
            "tabs": [],
        }

        # Try to find live iTerm window regardless of DB is_open flag
        iterm_id = database.get_iterm_id_for_cw(cw_window.id)
        iterm_window = app.get_window_by_id(iterm_id) if iterm_id else None
        if iterm_window:
            window_info["is_open"] = True
            if first_open_cw_id is None:
                first_open_cw_id = cw_window.id
            # Mark as current if this is where `cw go` would jump
            if last_focused_cw_id:
                window_info["is_current"] = (cw_window.id == last_focused_cw_id)
            else:
                window_info["is_current"] = (cw_window.id == first_open_cw_id)
            # Read live state
            window_state = await read_iterm_window_state(iterm_window)
            # Persist to DB as side effect
            database.sync_window_layout(cw_window.id, window_state["tabs"])

            for tab_data in window_state["tabs"]:
                tab_info = {
                    "title": tab_data.get("title", ""),
                    "tab_order": tab_data.get("tab_order", 0),
                    "is_selected": tab_data.get("is_selected", False),
                    "panes": [],
                }
                for pane_data in tab_data.get("panes", []):
                    iterm_sid = pane_data.get("iterm_id", "")
                    cw_pid = database.get_cw_id_for_iterm(iterm_sid) if iterm_sid else None
                    hist_file = str(HISTORY_DIR / f"{cw_pid}.history.txt") if cw_pid else ""
                    tab_info["panes"].append({
                        "title": pane_data.get("title", ""),
                        "cwd": pane_data.get("cwd", ""),
                        "profile": pane_data.get("profile", ""),
                        "is_active": pane_data.get("is_active", False),
                        "iterm_id": iterm_sid,
                        "cw_pane_id": cw_pid or "",
                        "history_file": hist_file,
                    })
                window_info["tabs"].append(tab_info)
        else:
            # Window not found in iTerm — mark as closed in DB if needed
            if cw_window.is_open:
                database.update_window_state(cw_window.id, is_open=False)
                if iterm_id:
                    database.deactivate_mappings_for_cw_id(cw_window.id)
                window_info["is_open"] = False
            # Use DB state for tabs/panes
            for tab in cw_window.tabs:
                tab_info = {
                    "title": tab.title,
                    "tab_order": tab.tab_order,
                    "is_selected": tab.is_selected,
                    "panes": [],
                }
                for pane in tab.panes:
                    tab_info["panes"].append({
                        "title": pane.title,
                        "cwd": pane.cwd,
                        "profile": pane.profile,
                        "is_active": pane.is_active,
                    })
                window_info["tabs"].append(tab_info)

        windows_data.append(window_info)

    return {"ok": True, "data": {"context_name": context_name, "windows": windows_data}}


async def _cmd_pane_history_info(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Return history file info for the current pane (active session).
    """
    current_window = app.current_terminal_window
    if not current_window:
        return {"ok": False, "error": "No focused window"}
    current_tab = current_window.current_tab
    if not current_tab:
        return {"ok": False, "error": "No current tab"}
    session = current_tab.current_session
    if not session:
        return {"ok": False, "error": "No current session"}

    cw_pane_id = database.get_cw_id_for_iterm(session.session_id)
    if not cw_pane_id:
        return {"ok": False, "error": "Current pane has no CW mapping"}

    hist_file = str(HISTORY_DIR / f"{cw_pane_id}.history.txt")
    return {"ok": True, "data": {
        "cw_pane_id": cw_pane_id,
        "iterm_id": session.session_id,
        "history_file": hist_file,
    }}


async def _cmd_refresh(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Re-apply CW user variables to all tracked windows.

    Sets context/window names on all sessions so badges and
    reconciliation variables are up to date.
    """
    refreshed = 0
    active_mappings = database.get_all_active_mappings("window")
    for mapping in active_mappings:
        iterm_window = app.get_window_by_id(mapping.iterm_id)
        if not iterm_window:
            continue
        cw_window = database.get_window_by_id(mapping.cw_id)
        if not cw_window:
            continue
        context = database.get_context_by_id(cw_window.context_id)
        if not context:
            continue
        await _set_window_cw_vars(
            iterm_window, context.id, cw_window.id,
            context.name, cw_window.name,
        )
        # Set window title to "Context / Window"
        try:
            title = f"{context.name} / {cw_window.name}"
            await iterm_window.async_set_title(title)
        except Exception:
            pass
        refreshed += 1

    logger.info("Refreshed %d window(s)", refreshed)
    return {"ok": True, "data": {"refreshed": refreshed}}


async def _cmd_rename(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Rename a Context or a Window within a Context.

    @param args: {"target": "OldName" or "Context/Window", "new_name": "NewName"}
    """
    target = args.get("target", "").strip()
    new_name = args.get("new_name", "").strip()
    if not target or not new_name:
        return {"ok": False, "error": "Both target and new_name are required"}

    context_name, _, window_name = target.partition("/")
    window_name = window_name.strip()

    context = database.get_context_by_name(context_name)
    if not context:
        return {"ok": False, "error": f"Context '{context_name}' not found"}

    if window_name:
        # Rename a window within the context
        target_window = None
        for w in context.windows:
            if w.name == window_name and w.is_member:
                target_window = w
                break
        if not target_window:
            return {"ok": False, "error": f"Window '{window_name}' not found in '{context_name}'"}

        database.update_window_state(target_window.id, name=new_name)

        # Update user variables on live iTerm window if it's open
        iterm_id = database.get_iterm_id_for_cw(target_window.id)
        if iterm_id:
            iterm_window = app.get_window_by_id(iterm_id)
            if iterm_window:
                await _set_window_cw_vars(
                    iterm_window, context.id, target_window.id,
                    context.name, new_name,
                )
                title = f"{context.name} / {new_name}" if new_name != context.name else context.name
                await iterm_window.async_set_title(title)

        logger.info("Renamed window '%s' → '%s' in context '%s'", window_name, new_name, context_name)
    else:
        # Rename the context itself
        existing = database.get_context_by_name(new_name)
        if existing:
            return {"ok": False, "error": f"Context '{new_name}' already exists"}

        with database.transaction() as cursor:
            cursor.execute(
                "UPDATE contexts SET name = ?, updated_at = ? WHERE id = ?",
                (new_name, datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), context.id),
            )

        # Update user variables on all live windows
        for w in context.windows:
            if not w.is_open:
                continue
            iterm_id = database.get_iterm_id_for_cw(w.id)
            if iterm_id:
                iterm_window = app.get_window_by_id(iterm_id)
                if iterm_window:
                    await _set_window_cw_vars(
                        iterm_window, context.id, w.id, new_name, w.name,
                    )
                    title = f"{new_name} / {w.name}" if w.name != new_name else new_name
                    await iterm_window.async_set_title(title)

        logger.info("Renamed context '%s' → '%s'", context_name, new_name)

    return {"ok": True}


async def _try_pair_window(
    iterm_window: iterm2.Window,
    app: iterm2.App,
    database: CwDatabase,
) -> tuple[str, str] | None:
    """
    Try to pair an untracked iTerm window to a CW DB window.

    Shared logic used by reconciliation, checkpoint, and health --fix.
    Returns (context_name, window_name) if paired, else None.
    """
    from cw.reconciler import _fallback_match_window, _set_window_cw_vars_reconcile

    match = await _fallback_match_window(iterm_window, database, app)
    if not match:
        return None

    cw_window_id, cw_context_id = match
    database.set_mapping(cw_window_id, iterm_window.window_id, "window")
    database.update_window_state(cw_window_id, is_open=True)
    cw_win = database.get_window_by_id(cw_window_id)
    ctx = database.get_context_by_id(cw_context_id)
    if cw_win and ctx:
        try:
            await _set_window_cw_vars_reconcile(
                iterm_window, cw_context_id, cw_window_id,
                ctx.name, cw_win.name,
            )
        except Exception:
            pass
        # Sync layout
        window_state = await read_iterm_window_state(iterm_window)
        database.sync_window_layout(cw_window_id, window_state["tabs"])
        return ctx.name, cw_win.name
    return None


async def _cmd_merge(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Merge duplicate windows (same name in same context).

    @param args: {"context_name": str, "window_name": str, "confirm": bool}
    """
    try:
        context_name = args.get("context_name", "")
        window_name = args.get("window_name", "")
        confirm = args.get("confirm", False)

        ctx = database.get_context_by_name(context_name)
        if not ctx:
            return {"ok": False, "error": f"Context \"{context_name}\" not found"}

        # Find all member windows with this name (tabs+panes already loaded)
        duplicates = [w for w in ctx.windows if w.is_member and w.name == window_name]
        if len(duplicates) < 2:
            return {"ok": False, "error": "No duplicates found"}

        # Pick best target: more panes > more tabs > is_open > newer updated_at
        def _score(w):
            total_panes = sum(len(t.panes) for t in w.tabs)
            total_tabs = len(w.tabs)
            # Get updated_at from DB
            row = database.conn.execute(
                "SELECT updated_at FROM windows WHERE id = ?", (w.id,),
            ).fetchone()
            updated = row["updated_at"] if row else ""
            return (total_panes, total_tabs, int(w.is_open), updated)

        duplicates.sort(key=_score, reverse=True)
        target = duplicates[0]
        sources = duplicates[1:]

        # Build merge plan
        target_tab_titles = {t.title for t in target.tabs}
        plan = {
            "target": {
                "id": target.id,
                "tabs": len(target.tabs),
                "panes": sum(len(t.panes) for t in target.tabs),
                "is_open": target.is_open,
            },
            "sources": [],
        }

        for src in sources:
            src_info = {
                "id": src.id,
                "tabs": len(src.tabs),
                "panes": sum(len(t.panes) for t in src.tabs),
                "is_open": src.is_open,
                "tabs_to_move": [],
                "tabs_to_deduplicate": [],
            }
            for tab in src.tabs:
                if tab.title in target_tab_titles:
                    # True duplicate — keep the one with more panes
                    target_tab = next(
                        (t for t in target.tabs if t.title == tab.title), None
                    )
                    if target_tab:
                        src_info["tabs_to_deduplicate"].append({
                            "title": tab.title,
                            "source_panes": len(tab.panes),
                            "target_panes": len(target_tab.panes),
                            "keep": "source" if len(tab.panes) > len(target_tab.panes) else "target",
                        })
                else:
                    src_info["tabs_to_move"].append(tab.title or f"tab#{tab.tab_order}")
            plan["sources"].append(src_info)

        if not confirm:
            return {"ok": True, "data": {"plan": plan, "dry_run": True}}

        # Execute merge
        merged_tabs = 0
        deduplicated_tabs = 0
        deactivated_windows = 0

        for i, src in enumerate(sources):
            src_plan = plan["sources"][i]

            # Move unique tabs to target
            for tab in src.tabs:
                if tab.title in target_tab_titles:
                    # Deduplicate: keep whichever has more panes
                    target_tab = next(
                        (t for t in target.tabs if t.title == tab.title), None
                    )
                    if target_tab and len(tab.panes) > len(target_tab.panes):
                        # Source tab is better — replace target tab
                        with database.transaction() as cursor:
                            cursor.execute("DELETE FROM panes WHERE tab_id = ?", (target_tab.id,))
                            cursor.execute("DELETE FROM tabs WHERE id = ?", (target_tab.id,))
                            cursor.execute(
                                "UPDATE tabs SET window_id = ? WHERE id = ?",
                                (target.id, tab.id),
                            )
                            cursor.execute(
                                "UPDATE panes SET tab_id = ? WHERE tab_id = ?",
                                (tab.id, tab.id),
                            )
                    else:
                        # Target tab is better — delete source tab
                        with database.transaction() as cursor:
                            cursor.execute("DELETE FROM panes WHERE tab_id = ?", (tab.id,))
                            cursor.execute("DELETE FROM tabs WHERE id = ?", (tab.id,))
                    deduplicated_tabs += 1
                else:
                    # Move tab to target window
                    with database.transaction() as cursor:
                        cursor.execute(
                            "UPDATE tabs SET window_id = ? WHERE id = ?",
                            (target.id, tab.id),
                        )
                    merged_tabs += 1
                    target_tab_titles.add(tab.title)

            # Deactivate source window
            database.update_window_state(src.id, is_member=False)
            database.deactivate_mappings_for_cw_id(src.id)

            # Transfer any active mapping to target if target has none
            iterm_id = database.get_iterm_id_for_cw(src.id)
            if iterm_id and not database.get_iterm_id_for_cw(target.id):
                database.set_mapping(target.id, iterm_id, "window")

            deactivated_windows += 1

        return {
            "ok": True,
            "data": {
                "merged_tabs": merged_tabs,
                "deduplicated_tabs": deduplicated_tabs,
                "deactivated_windows": deactivated_windows,
                "target_id": target.id,
            },
        }

    except Exception as exc:
        logger.exception("merge failed")
        return {"ok": False, "error": str(exc)}


async def _cmd_health(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Diagnostic health check: pairing, DB integrity, snapshot health.

    With args["fix"]=True, attempts auto-repair.

    @param args: {"fix": bool}
    """
    try:
        from cw.reconciler import _fallback_match_window, _set_window_cw_vars_reconcile

        do_fix = args.get("fix", False)
        issues: list[dict] = []
        repairs: list[str] = []

        # Gather live iTerm state
        live_iterm_ids: set[str] = set()
        iterm_windows_list = list(app.terminal_windows)
        for w in iterm_windows_list:
            live_iterm_ids.add(w.window_id)

        # ─── A) Check iTerm windows ──────────────────────────────
        unpaired_count = 0
        for iterm_window in iterm_windows_list:
            cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
            if cw_id:
                continue  # already paired

            # Skip Hotkey Window — not a normal window, never pair
            try:
                first_sess = iterm_window.current_tab.sessions[0] if iterm_window.current_tab else None
                if first_sess:
                    prof = await first_sess.async_get_variable("profileName") or ""
                    if prof == "Hotkey Window":
                        continue
            except Exception:
                pass

            # Unpaired window — determine priority
            try:
                title = await iterm_window.async_get_variable("titleOverride") or ""
            except Exception:
                title = ""

            if title and " / " in title:
                severity = "HIGH"
                msg = f"Unpaired iTerm window with CW-style title: \"{title}\""
            elif title:
                severity = "MEDIUM"
                msg = f"Unpaired iTerm window: \"{title}\""
            else:
                severity = "LOW"
                msg = f"Unpaired iTerm window (no title): {iterm_window.window_id}"

            unpaired_count += 1

            # Try auto-pairing
            if do_fix:
                result = await _try_pair_window(iterm_window, app, database)
                if result:
                    repairs.append(f"Paired \"{title or iterm_window.window_id}\" -> {result[0]}/{result[1]}")
                    continue  # don't report as issue since fixed

            issues.append({"severity": severity, "message": msg})

        # ─── B) Check DB contexts/windows ────────────────────────
        all_contexts = database.list_contexts()
        db_window_count = 0
        for context in all_contexts:
            member_windows = [w for w in context.windows if w.is_member]
            if not member_windows:
                issues.append({
                    "severity": "WARNING",
                    "message": f"Context \"{context.name}\" has 0 member windows",
                })

            # Duplicate window names within the same context
            from collections import Counter
            name_counts = Counter(w.name for w in member_windows)
            for wname, count in name_counts.items():
                if count > 1:
                    issues.append({
                        "severity": "WARNING",
                        "message": f"Duplicate: {count}x \"{wname}\" in \"{context.name}\" — run: cw merge {context.name}/{wname}",
                    })

            for window in member_windows:
                db_window_count += 1

                # Windows with 0 tabs
                if not window.tabs:
                    issues.append({
                        "severity": "ERROR",
                        "message": f"Window \"{window.name}\" in \"{context.name}\" has 0 tabs",
                    })
                else:
                    # Check for tabs with 0 panes
                    for tab in window.tabs:
                        if not tab.panes:
                            issues.append({
                                "severity": "ERROR",
                                "message": f"Tab \"{tab.title or tab.tab_order}\" in \"{window.name}/{context.name}\" has 0 panes",
                            })

                # Stale: DB says open but no iTerm window found
                if window.is_open:
                    iterm_id = database.get_iterm_id_for_cw(window.id)
                    actually_open = iterm_id in live_iterm_ids if iterm_id else False
                    if not actually_open:
                        issues.append({
                            "severity": "WARNING",
                            "message": f"STALE: \"{window.name}\" in \"{context.name}\" marked open but no iTerm window found",
                        })
                        if do_fix:
                            database.update_window_state(window.id, is_open=False)
                            if iterm_id:
                                database.deactivate_mappings_for_cw_id(window.id)
                            repairs.append(f"Marked \"{window.name}\" as closed")

                # Inconsistent: DB says closed but has active mapping
                if not window.is_open:
                    iterm_id = database.get_iterm_id_for_cw(window.id)
                    if iterm_id:
                        actually_open = iterm_id in live_iterm_ids
                        if actually_open:
                            issues.append({
                                "severity": "WARNING",
                                "message": f"INCONSISTENT: \"{window.name}\" in \"{context.name}\" marked closed but found in iTerm",
                            })
                            if do_fix:
                                database.update_window_state(window.id, is_open=True)
                                repairs.append(f"Marked \"{window.name}\" as open")
                        else:
                            issues.append({
                                "severity": "INFO",
                                "message": f"STALE MAPPING: \"{window.name}\" in \"{context.name}\" closed with orphaned mapping",
                            })
                            if do_fix:
                                database.deactivate_mappings_for_cw_id(window.id)
                                repairs.append(f"Cleaned stale mapping for \"{window.name}\"")

        # ─── C) Snapshot health — restore windows with missing data ──
        import uuid as _uuid
        from cw.constants import HISTORY_DIR
        for context in all_contexts:
            for window in context.windows:
                if not window.is_member:
                    continue
                # Check if window needs restore: 0 tabs, or any tab with 0 panes
                has_empty_tabs = any(not t.panes for t in window.tabs)
                if window.tabs and not has_empty_tabs:
                    continue
                # Search ALL snapshots for this window's tab data (by name)
                rows = database.conn.execute(
                    "SELECT snapshot_json FROM state_log WHERE context_id = ? ORDER BY created_at DESC",
                    (context.id,),
                ).fetchall()
                snap_tabs = None
                for row in rows:
                    try:
                        snap = json.loads(row["snapshot_json"])
                        for sw in snap.get("windows", []):
                            if sw.get("name") == window.name and sw.get("tabs"):
                                snap_tabs = sw["tabs"]
                                break
                    except Exception:
                        continue
                    if snap_tabs:
                        break
                if snap_tabs:
                    if do_fix:
                        now = datetime.now(timezone.utc).isoformat()
                        # Use NEW UUIDs for tabs (old IDs may conflict with live windows).
                        # Keep original pane UUIDs (they link to history files).
                        with database.transaction() as cursor:
                            # First delete any existing tabs for this window
                            cursor.execute("DELETE FROM tabs WHERE window_id = ?", (window.id,))
                            for t in snap_tabs:
                                tab_id = str(_uuid.uuid4())
                                cursor.execute(
                                    "INSERT INTO tabs (id, window_id, title, tab_order, is_selected, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                                    (tab_id, window.id, t.get("title", ""), t.get("tab_order", 0), int(t.get("is_selected", False)), now),
                                )
                                for p in t.get("panes", []):
                                    old_pane_id = p.get("id")
                                    # Check if old pane ID conflicts with a pane in a LIVE window
                                    conflict = cursor.execute(
                                        "SELECT t.window_id FROM panes p JOIN tabs t ON p.tab_id=t.id WHERE p.id=?",
                                        (old_pane_id,),
                                    ).fetchone() if old_pane_id else None
                                    if conflict and conflict[0] != window.id:
                                        # Conflict with another window — use new UUID
                                        pane_id = str(_uuid.uuid4())
                                        # Copy history file if exists
                                        if old_pane_id:
                                            old_hist = HISTORY_DIR / f"{old_pane_id}.history.txt"
                                            new_hist = HISTORY_DIR / f"{pane_id}.history.txt"
                                            if old_hist.exists() and not new_hist.exists():
                                                import shutil
                                                shutil.copy2(str(old_hist), str(new_hist))
                                    else:
                                        pane_id = old_pane_id or str(_uuid.uuid4())
                                        cursor.execute("DELETE FROM panes WHERE id = ?", (pane_id,))
                                    cursor.execute(
                                        "INSERT INTO panes (id, tab_id, parent_pane_id, split_direction, profile, font, title, cwd, hostname, username, relative_size, is_active, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                        (pane_id, tab_id, p.get("parent_pane_id"), p.get("split_direction"), p.get("profile", ""), p.get("font", ""), p.get("title", ""), p.get("cwd", ""), p.get("hostname", ""), p.get("username", ""), p.get("relative_size"), int(p.get("is_active", False)), now),
                                    )
                        pane_count = sum(len(t.get("panes", [])) for t in snap_tabs)
                        repairs.append(f"Restored \"{window.name}\" in \"{context.name}\": {len(snap_tabs)} tabs, {pane_count} panes from snapshot")
                    else:
                        issues.append({
                            "severity": "WARNING",
                            "message": f"Window \"{window.name}\" in \"{context.name}\" has 0 tabs but snapshot has data — fixable with --fix",
                        })
                else:
                    issues.append({
                        "severity": "ERROR",
                        "message": f"Window \"{window.name}\" in \"{context.name}\" has 0 tabs — NO snapshot data available",
                    })

        return {
            "ok": True,
            "data": {
                "issues": issues,
                "repairs": repairs,
                "summary": {
                    "total_issues": len(issues),
                    "fixed": len(repairs),
                    "iterm_windows": len(iterm_windows_list),
                    "db_contexts": len(all_contexts),
                    "db_windows": db_window_count,
                },
            },
        }
    except Exception as exc:
        logger.exception("Health check failed")
        return {"ok": False, "error": f"Health check failed: {exc}"}


async def _cmd_delete_context(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Soft-delete a Context. Closes open windows first.

    @param args: {"name": str, "confirm": bool}
    """
    name = args.get("name", "").strip()
    if not name:
        return {"ok": False, "error": "Context name is required"}

    context = database.get_context_by_name(name)
    if not context:
        return {"ok": False, "error": f"Context '{name}' not found"}

    if not args.get("confirm"):
        member_windows = [w for w in context.windows if w.is_member]
        open_windows = [w for w in member_windows if w.is_open]
        return {
            "ok": False,
            "error": "confirm",
            "data": {
                "context_name": name,
                "total_windows": len(member_windows),
                "open_windows": len(open_windows),
            },
        }

    # Close any open windows first
    for window in context.windows:
        if window.is_member and window.is_open:
            iterm_id = database.get_iterm_id_for_cw(window.id)
            if iterm_id:
                iterm_window = app.get_window_by_id(iterm_id)
                if iterm_window:
                    try:
                        await iterm_window.async_close(force=True)
                    except Exception:
                        pass
            database.update_window_state(window.id, is_open=False, is_member=False)
            database.deactivate_mappings_for_cw_id(window.id)

    # Deactivate closed windows too
    for window in context.windows:
        if window.is_member:
            database.update_window_state(window.id, is_member=False)
            database.deactivate_mappings_for_cw_id(window.id)

    # Soft-delete the context
    database.save_snapshot(context.id, "before_delete")
    database.delete_context(context.id)

    logger.info("Deleted context '%s'", name)
    return {"ok": True, "data": {"context_name": name}}


async def _cmd_check_hotkey_window(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """Check if a Hotkey Window profile exists in live iTerm windows."""
    for w in app.terminal_windows:
        try:
            first_sess = w.current_tab.sessions[0] if w.current_tab else None
            if first_sess:
                prof = await first_sess.async_get_variable("profileName") or ""
                if prof == "Hotkey Window":
                    return {"ok": True, "data": {"exists": True}}
        except Exception:
            pass
    return {"ok": True, "data": {"exists": False}}


async def _cmd_complete_iterm_titles(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Return iTerm window titles for shell completion.

    Used internally by completion scripts. Returns titles of
    untracked windows (for `cw join`) or all windows.

    @param args: {"filter": "untracked" | "all"}
    """
    filter_mode = args.get("filter", "all")
    titles = []
    for iterm_window in app.terminal_windows:
        try:
            title = await iterm_window.async_get_variable("titleOverride") or ""
        except Exception:
            title = ""
        if not title:
            continue

        if filter_mode == "untracked":
            cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
            if cw_id:
                continue  # skip tracked windows

        titles.append(title)

    return {"ok": True, "data": {"titles": titles}}


async def _cmd_open(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Restore closed windows of a Context (or a specific window).

    Creates new iTerm windows with the saved layout:
    tabs, panes, CWDs, geometry.

    @param args: {"name": "MyProject"} or {"name": "MyProject/WindowName"}
    """
    raw_name = args.get("name", "").strip()
    if not raw_name:
        return {"ok": False, "error": "Context name is required"}

    # Parse "ContextName/WindowName" format
    context_name, _, window_filter = raw_name.partition("/")
    window_filter = window_filter.strip()

    context = database.get_context_by_name(context_name)
    if not context:
        return {"ok": False, "error": f"Context '{context_name}' not found"}

    logger.info("_cmd_open: context=%s filter=%s windows=%d", context_name, window_filter, len(context.windows))
    restored_count = 0
    for window in context.windows:
        logger.info("_cmd_open: checking window=%s is_member=%s is_open=%s", window.name, window.is_member, window.is_open)
        if not window.is_member:
            continue
        if window_filter and window.name != window_filter:
            continue
        # Check if ACTUALLY open in iTerm (DB may be stale)
        iterm_id = database.get_iterm_id_for_cw(window.id)
        actually_open = False
        if iterm_id:
            actually_open = app.get_window_by_id(iterm_id) is not None
        logger.info("_cmd_open: window=%s iterm_id=%s actually_open=%s", window.name, iterm_id, actually_open)
        if actually_open:
            # Already open — focus it instead of restoring
            iterm_window = app.get_window_by_id(iterm_id)
            if iterm_window:
                try:
                    await iterm_window.async_activate()
                except Exception:
                    pass
            return {"ok": True, "data": {"restored_windows": 0, "already_open": window.name}}
        # DB says open but window gone — fix DB
        if window.is_open and not actually_open:
            database.update_window_state(window.id, is_open=False)
            if iterm_id:
                database.deactivate_mappings_for_cw_id(window.id)

        # Restore this window
        try:
            new_iterm_window = await _restore_window(app, window, context, database)
            if new_iterm_window:
                # Create new mapping for the fresh iTerm window
                database.set_mapping(window.id, new_iterm_window.window_id, "window")
                database.update_window_state(window.id, is_open=True)
                # Set CW user variables
                await _set_window_cw_vars(
                    new_iterm_window, context.id, window.id,
                    context.name, window.name,
                )
                # Pre-create mappings: OLD pane UUID → NEW iTerm session ID
                # This ensures sync_window_layout reuses old UUIDs (preserves history files)
                new_state = await read_iterm_window_state(new_iterm_window)
                old_pane_ids = []
                for tab in window.tabs:
                    for pane in tab.panes:
                        old_pane_ids.append(pane.id)
                new_session_ids = []
                for tab_data in new_state["tabs"]:
                    for pane_data in tab_data.get("panes", []):
                        iterm_sid = pane_data.get("iterm_id")
                        if iterm_sid:
                            new_session_ids.append(iterm_sid)
                # Map old CW pane UUIDs to new iTerm session IDs (by position)
                logger.info("_cmd_open: pre-mapping %d old panes → %d new sessions",
                            len(old_pane_ids), len(new_session_ids))
                for old_id, new_sid in zip(old_pane_ids, new_session_ids):
                    database.set_mapping(old_id, new_sid, "session")
                    logger.info("_cmd_open: mapped %s → %s", old_id[:8], new_sid[:12])

                # Now sync — will find existing mappings and reuse old UUIDs
                database.sync_window_layout(window.id, new_state["tabs"], allow_shrink=True)

                # Verify UUIDs preserved
                for new_sid in new_session_ids:
                    cw_id = database.get_cw_id_for_iterm(new_sid)
                    logger.info("_cmd_open: after sync session %s → cw_id %s",
                                new_sid[:12], cw_id[:8] if cw_id else "NONE")

                # Set HISTFILE on each restored session (uses the preserved old UUID)
                for old_id, new_sid in zip(old_pane_ids, new_session_ids):
                    session = app.get_session_by_id(new_sid)
                    if session:
                        await _set_pane_histfile(session, old_id, database)

                restored_count += 1
                logger.info("Restored window '%s' in context '%s'", window.name, context.name)
        except Exception:
            logger.exception("Failed to restore window '%s'", window.name)

    if restored_count == 0:
        if window_filter:
            # Check if window exists but was removed from context
            removed = [w for w in context.windows if w.name == window_filter and not w.is_member]
            if removed:
                return {"ok": False, "error": f"Window '{window_filter}' was removed from '{context_name}'. Re-add with: cw join {context_name}/{window_filter}"}
            return {"ok": False, "error": f"No closed window '{window_filter}' found in '{context_name}'"}
        return {"ok": False, "error": f"No closed windows to restore in '{context_name}'"}

    database.save_snapshot(context.id, "context_opened")
    return {"ok": True, "data": {"restored_windows": restored_count}}


async def _cmd_close_current(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Close the currently focused window: save state, then close in iTerm.

    Requires confirmation unless args["confirm"] is True.

    @param args: {"confirm": bool}
    """
    iterm_window = app.current_terminal_window
    if not iterm_window:
        return {"ok": False, "error": "No focused iTerm window found"}

    cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
    if not cw_id:
        # Untracked window — warn about data loss
        if not args.get("confirm"):
            return {"ok": False, "error": "untracked"}
        # User confirmed — close and clean up history files for all sessions
        for tab in iterm_window.tabs:
            for session in tab.sessions:
                pane_cw_id = database.get_cw_id_for_iterm(session.session_id)
                if pane_cw_id:
                    # Delete history file
                    hist_file = HISTORY_DIR / f"{pane_cw_id}.history.txt"
                    if hist_file.exists():
                        hist_file.unlink()
                    # Remove mapping
                    database.deactivate_mappings_for_cw_id(pane_cw_id)
        try:
            await iterm_window.async_close(force=True)
        except Exception:
            pass
        return {"ok": True}

    cw_window = database.get_window_by_id(cw_id)
    if not cw_window:
        return {"ok": False, "error": "Window not found in database"}

    context = database.get_context_by_id(cw_window.context_id)
    context_name = context.name if context else "?"

    # Ask for confirmation if not already confirmed
    if not args.get("confirm"):
        return {
            "ok": False,
            "error": "confirm",
            "data": {
                "context_name": context_name,
                "window_name": cw_window.name,
            },
        }

    # Save current state
    try:
        window_state = await read_iterm_window_state(iterm_window)
        database.update_window_state(
            cw_id,
            frame_x=window_state["frame_x"],
            frame_y=window_state["frame_y"],
            frame_width=window_state["frame_width"],
            frame_height=window_state["frame_height"],
            fullscreen=window_state["fullscreen"],
        )
        database.sync_window_layout(cw_id, window_state["tabs"], allow_shrink=True)
    except Exception:
        logger.exception("Failed to save window '%s' — aborting close", cw_window.name)
        return {"ok": False, "error": f"Could not safely save window '{cw_window.name}'. Close aborted."}

    # Save snapshot before closing
    if context:
        database.save_snapshot(context.id, "before_close")

    # Close in iTerm and mark as closed
    try:
        await iterm_window.async_close(force=True)
    except Exception:
        logger.exception("Failed to close iTerm window — marking closed anyway")
    database.update_window_state(cw_id, is_open=False)
    database.deactivate_mappings_for_cw_id(cw_id)

    logger.info("Closed current window '%s' in context '%s'", cw_window.name, context_name)
    return {"ok": True, "data": {"context_name": context_name, "window_name": cw_window.name}}


async def _cmd_close(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Close a Context (or specific window): save state, then close in iTerm.

    This follows the save-before-close principle:
    1. Read current state from iTerm
    2. Persist to DB
    3. Save snapshot
    4. Close in iTerm
    5. Mark as closed

    If persistence fails, we ABORT — never close without saving.

    @param args: {"name": "MyProject"} or {"name": "MyProject/WindowName"}
    """
    raw_name = args.get("name", "").strip()
    if not raw_name:
        return {"ok": False, "error": "Context name is required"}

    context_name, _, window_filter = raw_name.partition("/")
    window_filter = window_filter.strip()

    context = database.get_context_by_name(context_name)
    if not context:
        return {"ok": False, "error": f"Context '{context_name}' not found"}

    # Step 1: Save current state of all open windows
    closed_count = 0
    windows_to_close: list[tuple[str, iterm2.Window]] = []  # (cw_id, iterm_window)

    for window in context.windows:
        if not window.is_member or not window.is_open:
            continue
        if window_filter and window.name != window_filter:
            continue

        iterm_id = database.get_iterm_id_for_cw(window.id)
        if not iterm_id:
            continue
        iterm_window = app.get_window_by_id(iterm_id)
        if not iterm_window:
            # Already gone — just mark closed
            database.update_window_state(window.id, is_open=False)
            database.deactivate_mappings_for_cw_id(window.id)
            closed_count += 1
            continue

        # Save current state
        try:
            window_state = await read_iterm_window_state(iterm_window)
            database.update_window_state(
                window.id,
                frame_x=window_state["frame_x"],
                frame_y=window_state["frame_y"],
                frame_width=window_state["frame_width"],
                frame_height=window_state["frame_height"],
                fullscreen=window_state["fullscreen"],
            )
            database.sync_window_layout(window.id, window_state["tabs"], allow_shrink=True)
            windows_to_close.append((window.id, iterm_window))
        except Exception:
            logger.exception("Failed to save window '%s' — aborting close", window.name)
            return {"ok": False, "error": f"Could not safely save window '{window.name}'. No windows were closed."}

    # Step 2: Save snapshot before closing
    database.save_snapshot(context.id, "before_close")

    # Step 3: Close windows in iTerm and mark as closed
    for cw_id, iterm_window in windows_to_close:
        try:
            await iterm_window.async_close(force=True)
        except Exception:
            logger.exception("Failed to close iTerm window — marking closed anyway")
        database.update_window_state(cw_id, is_open=False)
        database.deactivate_mappings_for_cw_id(cw_id)
        closed_count += 1

    logger.info("Closed %d window(s) in context '%s'", closed_count, context_name)
    return {"ok": True, "data": {"closed_windows": closed_count}}


async def _cmd_save(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Force an explicit snapshot of a Context's current state.

    @param args: {"name": "MyProject"} (optional — saves all if omitted)
    """
    name = args.get("name", "").strip()

    if name:
        context = database.get_context_by_name(name)
        if not context:
            return {"ok": False, "error": f"Context '{name}' not found"}
        contexts_to_save = [context]
    else:
        contexts_to_save = database.list_contexts()

    saved_count = 0
    for context in contexts_to_save:
        # Re-read live state for open windows
        for window in context.windows:
            if not window.is_open:
                continue
            iterm_id = database.get_iterm_id_for_cw(window.id)
            if not iterm_id:
                continue
            iterm_window = app.get_window_by_id(iterm_id)
            if iterm_window:
                window_state = await read_iterm_window_state(iterm_window)
                database.update_window_state(
                    window.id,
                    frame_x=window_state["frame_x"],
                    frame_y=window_state["frame_y"],
                    frame_width=window_state["frame_width"],
                    frame_height=window_state["frame_height"],
                    fullscreen=window_state["fullscreen"],
                )
                database.sync_window_layout(window.id, window_state["tabs"], allow_shrink=True)

        database.save_snapshot(context.id, "manual_save")
        saved_count += 1

    return {"ok": True, "data": {"saved_contexts": saved_count}}


async def _cmd_list(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    List all Contexts with live iTerm status comparison.

    Returns both the current state AND any discrepancies between
    what the DB thinks and what iTerm actually has.

    @param args: {} (no arguments needed)
    """
    live_status = await get_live_status(app, database)
    return {"ok": True, "data": live_status}


async def _cmd_status(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Return daemon status info.

    @param args: {} (no arguments needed)
    """
    return {
        "ok": True,
        "data": {
            "running": True,
            "db_path": str(database.db_path),
            "socket_path": str(SOCKET_PATH),
        },
    }


async def _cmd_current(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Identify which Context the currently focused window belongs to.

    Returns context name, window name, and IDs. If the window is
    not tracked, returns null context info.

    @param args: {} (no arguments needed)
    """
    iterm_window = app.current_terminal_window
    if not iterm_window:
        return {"ok": True, "data": {"context_name": None, "window_name": None}}

    cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
    if not cw_id:
        return {"ok": True, "data": {
            "context_name": None, "window_name": None,
            "iterm_id": iterm_window.window_id,
        }}

    cw_window = database.get_window_by_id(cw_id)
    if not cw_window:
        return {"ok": True, "data": {"context_name": None, "window_name": None}}

    context = database.get_context_by_id(cw_window.context_id)
    return {"ok": True, "data": {
        "context_name": context.name if context else None,
        "context_id": cw_window.context_id,
        "window_name": cw_window.name,
        "window_id": cw_id,
    }}


async def _cmd_all_windows(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    List ALL iTerm windows with their Context membership.

    Each window gets:
    - ref: a short numeric reference for use with `cw join --ref`
    - context_name: which Context it belongs to (null if untracked)
    - window_name: CW window name (null if untracked)
    - title: iTerm window title
    - tabs/panes count

    @param args: {"filter": "all" | "untracked" | "tracked"} (default: "all")
    """
    window_filter = args.get("filter", "all")
    results = []
    current_window = app.current_terminal_window
    current_window_id = current_window.window_id if current_window else None

    for ref_index, iterm_window in enumerate(app.terminal_windows, start=1):
        # Get iTerm window title
        try:
            window_title = await iterm_window.async_get_variable("titleOverride") or ""
        except Exception:
            window_title = ""

        # Check CW membership
        cw_id = database.get_cw_id_for_iterm(iterm_window.window_id)
        context_name = None
        window_name = None
        if cw_id:
            cw_window = database.get_window_by_id(cw_id)
            if cw_window:
                context = database.get_context_by_id(cw_window.context_id)
                context_name = context.name if context else None
                window_name = cw_window.name

        is_tracked = context_name is not None

        # Apply filter
        if window_filter == "untracked" and is_tracked:
            continue
        if window_filter == "tracked" and not is_tracked:
            continue

        # Count tabs and panes
        tab_count = len(iterm_window.tabs)
        pane_count = sum(len(tab.sessions) for tab in iterm_window.tabs)

        results.append({
            "ref": ref_index,
            "iterm_id": iterm_window.window_id,
            "iterm_title": window_title,
            "context_name": context_name,
            "window_name": window_name,
            "tracked": is_tracked,
            "is_current": iterm_window.window_id == current_window_id,
            "tabs": tab_count,
            "panes": pane_count,
        })

    return {"ok": True, "data": {"windows": results}}


async def _cmd_focus(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Focus (switch to) a specific Context window, or jump between Contexts.

    Activates the iTerm window, bringing it to front.

    @param args: {"name": "ContextName/WindowName"} or {"name": "ContextName"}
                 If just ContextName, focuses the first open window.
                 Use {"name": "-"} to jump to the previous Context.
    """
    raw_name = args.get("name", "").strip()
    if not raw_name:
        return {"ok": False, "error": "Context name is required"}

    # Handle "-" for jumping back to previous context
    # (stored in a module-level variable)
    global _last_focused_context
    if raw_name == "-":
        if not _last_focused_context:
            return {"ok": False, "error": "No previous context to jump to"}
        raw_name = _last_focused_context

    context_name, _, window_filter = raw_name.partition("/")
    window_filter = window_filter.strip()

    context = database.get_context_by_name(context_name)
    if not context:
        return {"ok": False, "error": f"Context '{context_name}' not found"}

    # Remember current context before switching (for "cw focus -")
    current_context_name = None
    current_window = app.current_terminal_window
    if current_window:
        current_cw_id = database.get_cw_id_for_iterm(current_window.window_id)
        if current_cw_id:
            current_cw_win = database.get_window_by_id(current_cw_id)
            if current_cw_win:
                current_ctx = database.get_context_by_id(current_cw_win.context_id)
                if current_ctx:
                    current_context_name = current_ctx.name

    # Find the target window:
    # If a specific window name is given, use that.
    # Otherwise, use the LAST focused window for this context (if known),
    # falling back to the first open window.
    target_iterm_window = None
    target_cw_window_name = None

    if window_filter:
        # Explicit window name requested
        for window in context.windows:
            if not window.is_member or not window.is_open:
                continue
            if window.name == window_filter:
                iterm_id = database.get_iterm_id_for_cw(window.id)
                if iterm_id:
                    target_iterm_window = app.get_window_by_id(iterm_id)
                    target_cw_window_name = window.name
                break
    else:
        # Try last-used window for this context first
        last_window_id = _last_focused_window_per_context.get(context_name)
        if last_window_id:
            iterm_id = database.get_iterm_id_for_cw(last_window_id)
            if iterm_id:
                target_iterm_window = app.get_window_by_id(iterm_id)
                if target_iterm_window:
                    cw_win = database.get_window_by_id(last_window_id)
                    target_cw_window_name = cw_win.name if cw_win else None

        # Fall back to first open window
        if not target_iterm_window:
            for window in context.windows:
                if not window.is_member or not window.is_open:
                    continue
                iterm_id = database.get_iterm_id_for_cw(window.id)
                if iterm_id:
                    target_iterm_window = app.get_window_by_id(iterm_id)
                    if target_iterm_window:
                        target_cw_window_name = window.name
                        break

    if not target_iterm_window:
        if window_filter:
            return {"ok": False, "error": f"Window '{window_filter}' not found or not open in '{context_name}'"}
        return {"ok": False, "error": f"No open windows in '{context_name}'"}

    # Focus the window
    try:
        await target_iterm_window.async_activate()
        # Remember: previous context (for "cw focus -")
        if current_context_name and current_context_name != context_name:
            _last_focused_context = current_context_name
        # Remember: which window was last used in THIS context
        cw_id_focused = database.get_cw_id_for_iterm(target_iterm_window.window_id)
        if cw_id_focused:
            _last_focused_window_per_context[context_name] = cw_id_focused
        return {"ok": True, "data": {"focused": context_name, "window": target_cw_window_name}}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to focus window: {exc}"}


# Module-level state for focus navigation
_last_focused_context: str | None = None
# Remembers the last focused CW window ID per context name
_last_focused_window_per_context: dict[str, str] = {}


async def _cmd_focus_ref(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Focus (jump to) a window by its ref number from `cw windows --all`.

    @param args: {"ref": int}
    """
    ref = args.get("ref")
    if ref is None:
        return {"ok": False, "error": "ref number is required"}

    try:
        ref_index = int(ref) - 1
        windows_list = list(app.terminal_windows)
        if ref_index < 0 or ref_index >= len(windows_list):
            return {"ok": False, "error": f"Invalid ref #{ref} — use `cw windows --all` to see refs"}
        iterm_window = windows_list[ref_index]
    except (ValueError, TypeError):
        return {"ok": False, "error": f"Invalid ref: {ref}"}

    try:
        title = await iterm_window.async_get_variable("titleOverride") or iterm_window.window_id
        await iterm_window.async_activate()
        return {"ok": True, "data": {"focused": f"#{ref} ({title})"}}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to focus window: {exc}"}


async def _cmd_focus_title(args: dict, app: iterm2.App, database: CwDatabase) -> dict:
    """
    Focus (jump to) a window by its iTerm title (case-insensitive match).

    @param args: {"title": str}
    """
    query = args.get("title", "").strip()
    if not query:
        return {"ok": False, "error": "Window title is required"}

    query_lower = query.lower()
    for iterm_window in app.terminal_windows:
        try:
            title = await iterm_window.async_get_variable("titleOverride") or ""
        except Exception:
            title = ""
        if title.lower() == query_lower or query_lower in title.lower():
            try:
                await iterm_window.async_activate()
                return {"ok": True, "data": {"focused": title}}
            except Exception as exc:
                return {"ok": False, "error": f"Failed to focus window: {exc}"}

    return {"ok": False, "error": f"No window with title matching '{query}'"}


# ─── Window restore helper ────────────────────────────────────────

async def _maximize_window(iterm_window: iterm2.Window) -> None:
    """Maximize an iTerm window on its CURRENT screen (not fullscreen mode).

    Reads the window's current position to determine which screen it's on,
    then maximizes to that screen's bounds. Never moves between screens.
    """
    try:
        # Get current window frame to know which screen it's on
        current_frame = await iterm_window.async_get_frame()
        win_cx = current_frame.origin.x + current_frame.size.width / 2
        win_cy = current_frame.origin.y + current_frame.size.height / 2

        # Get all screen bounds via AppKit
        import AppKit
        screens = AppKit.NSScreen.screens()
        best_screen = None
        for screen in screens:
            sf = screen.frame()
            if sf.origin.x <= win_cx <= sf.origin.x + sf.size.width and \
               sf.origin.y <= win_cy <= sf.origin.y + sf.size.height:
                best_screen = screen
                break
        if not best_screen:
            best_screen = AppKit.NSScreen.mainScreen()

        sf = best_screen.visibleFrame()  # excludes menu bar and dock
        frame = iterm2.Frame(
            iterm2.Point(sf.origin.x, sf.origin.y),
            iterm2.Size(sf.size.width, sf.size.height),
        )
        await iterm_window.async_set_frame(frame)
    except Exception:
        pass


async def _restore_window(
    app: iterm2.App,
    window: "from cw.models import Window",
    context: "from cw.models import Context",
    database: "CwDatabase" = None,
) -> iterm2.Window | None:
    """
    Restore a closed window in iTerm: create window, tabs, panes, set CWDs.

    Strategy:
    1. Create a new window with the first pane's profile/CWD
    2. For each additional tab, create a new tab
    3. For each additional pane in a tab, split as needed
    4. Set the window geometry

    @param app: iTerm2 App singleton.
    @param window: CW Window model with tabs/panes loaded.
    @param context: Parent Context (for naming).
    @returns: The newly created iTerm Window, or None on failure.
    """
    if not window.tabs:
        return None

    first_tab = window.tabs[0]
    first_pane = first_tab.panes[0] if first_tab.panes else None
    if not first_pane:
        return None

    # Create the initial window with the first pane
    # "Hotkey Window" profile has transparency/no title bar — never use for restore
    BLOCKED_PROFILES = {"Hotkey Window"}
    profile = first_pane.profile or "Default"
    if profile in BLOCKED_PROFILES:
        profile = "Default"
    cwd = first_pane.cwd or None
    new_window = await iterm2.Window.async_create(
        app.connection,
        profile=profile,
        command=None,
    )
    if not new_window:
        return None

    # Helper to set up a restored session (CWD, name, title, font)
    async def _setup_session(session: iterm2.Session, pane_data):
        if pane_data.cwd:
            await session.async_send_text(f"cd {_shell_escape(pane_data.cwd)}\n")
        if pane_data.title:
            try:
                await session.async_set_name(pane_data.title)
            except Exception:
                pass
        if pane_data.font:
            try:
                profile = await session.async_get_profile()
                await profile.async_set_normal_font(pane_data.font)
            except Exception:
                logger.debug("Failed to restore font '%s'", pane_data.font)
        # HISTFILE is set by _cmd_open after sync_window_layout

    # Set up the first pane
    first_session = new_window.current_tab.sessions[0] if new_window.current_tab else None
    if first_session:
        await _setup_session(first_session, first_pane)

    # Set first tab title
    if new_window.current_tab and first_tab.title:
        try:
            await new_window.current_tab.async_set_title(first_tab.title)
        except Exception:
            pass

    # Create additional panes in the first tab
    if first_tab.panes and len(first_tab.panes) > 1:
        for pane in first_tab.panes[1:]:
            try:
                is_vertical = pane.split_direction != "horizontal"
                new_session = await first_session.async_split_pane(
                    vertical=is_vertical,
                    profile=pane.profile if pane.profile and pane.profile not in BLOCKED_PROFILES else "Default",
                )
                if new_session:
                    await _setup_session(new_session, pane)
                first_session = new_session
            except Exception:
                logger.exception("Failed to split pane during restore")

    # Create additional tabs
    for tab in window.tabs[1:]:
        try:
            first_pane_in_tab = tab.panes[0] if tab.panes else None
            tab_profile = first_pane_in_tab.profile if first_pane_in_tab and first_pane_in_tab.profile not in BLOCKED_PROFILES else "Default"
            new_tab = await new_window.async_create_tab(profile=tab_profile)
            if not new_tab:
                continue

            # Set tab title
            if tab.title:
                try:
                    await new_tab.async_set_title(tab.title)
                except Exception:
                    pass

            # Set up first pane in this tab
            tab_session = new_tab.sessions[0] if new_tab.sessions else None
            if tab_session and first_pane_in_tab:
                await _setup_session(tab_session, first_pane_in_tab)

            # Additional panes in this tab
            if tab.panes and len(tab.panes) > 1:
                base_session = tab_session
                for pane in tab.panes[1:]:
                    try:
                        is_vertical = pane.split_direction != "horizontal"
                        new_session = await base_session.async_split_pane(
                            vertical=is_vertical,
                            profile=pane.profile if pane.profile and pane.profile not in BLOCKED_PROFILES else "Default",
                        )
                        if new_session:
                            await _setup_session(new_session, pane)
                        base_session = new_session
                    except Exception:
                        logger.exception("Failed to split pane during tab restore")
        except Exception:
            logger.exception("Failed to create tab during restore")

    # Set window title
    try:
        title = f"{context.name} / {window.name}" if window.name else context.name
        await new_window.async_set_title(title)
    except Exception:
        pass

    # Maximize window (fill entire screen, not fullscreen mode)
    await _maximize_window(new_window)

    return new_window


# ─── iTerm user variable helpers ───────────────────────────────────

async def _set_window_cw_vars(
    iterm_window: iterm2.Window,
    context_id: str,
    window_id: str,
    context_name: str,
    window_name: str,
) -> None:
    """
    Set CW identification variables on all sessions in a window.

    These variables serve two purposes:
    1. Let CW re-identify windows after iTerm restart (reconciliation)
    2. Let the user see Context/Window name in iTerm badge/title

    The user can configure their iTerm profile to show these in the badge:
        \\(user.cw_context_name) / \\(user.cw_window_name)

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
                # Human-readable names for iTerm badge display
                await session.async_set_variable("user.cw_context_name", context_name)
                await session.async_set_variable("user.cw_window_name", window_name)
                # Set iTerm2 badge directly so user doesn't need manual config
                badge = f"{context_name} / {window_name}" if window_name else context_name
                profile = await session.async_get_profile()
                await profile.async_set_badge_text(badge)
            except Exception:
                logger.exception("Failed to set CW vars on session %s", session.session_id)


async def _setup_session_histfile(
    app: iterm2.App,
    database: CwDatabase,
    session_id: str,
) -> None:
    """
    Set up HISTFILE for a session — tracked or untracked.

    If the session already has a CW pane ID mapping, use that.
    Otherwise, generate a new UUID, create a mapping, and set HISTFILE.
    This ensures ALL sessions have per-pane history from the start.

    @param app: iTerm2 App singleton.
    @param session_id: iTerm session ID.
    """
    # Check if already mapped
    cw_pane_id = database.get_cw_id_for_iterm(session_id)
    if not cw_pane_id:
        # Generate UUID and create mapping for this untracked session
        import uuid
        cw_pane_id = str(uuid.uuid4())
        database.set_mapping(cw_pane_id, session_id, "session")

    # Find the session object in iTerm
    session = app.get_session_by_id(session_id)
    if session:
        await _set_pane_histfile(session, cw_pane_id, database)


async def _ensure_all_sessions_have_histfile(
    app: iterm2.App,
    database: CwDatabase,
) -> None:
    """
    Set HISTFILE on ALL existing sessions (at daemon startup).

    Ensures every pane has per-pane history, even sessions that
    existed before daemon started.
    """
    count = 0
    for window in app.terminal_windows:
        for tab in window.tabs:
            for session in tab.sessions:
                await _setup_session_histfile(app, database, session.session_id)
                count += 1
    logger.info("Set HISTFILE on %d existing session(s)", count)


async def _set_pane_histfile(
    session: iterm2.Session,
    cw_pane_id: str,
    database: CwDatabase,
) -> None:
    """
    Set per-pane HISTFILE so ↑ arrow shows only commands from this pane.

    Creates a history file at ~/.contextual-walker/history/<pane_id>.
    The shell writes its history there instead of the global history file.

    @param session: iTerm2 Session to configure.
    @param cw_pane_id: CW pane UUID (used as filename).
    @param database: CW database (for config).
    """
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    hist_file = HISTORY_DIR / f"{cw_pane_id}.history.txt"

    # Load config for max commands
    config = {}
    from cw.constants import CONFIG_PATH
    if CONFIG_PATH.exists():
        import json
        try:
            config = json.loads(CONFIG_PATH.read_text())
        except Exception:
            pass
    max_commands = config.get("history_max_commands", DEFAULT_HISTORY_MAX_COMMANDS)

    # Detect shell type and send appropriate HISTFILE command
    try:
        shell = await session.async_get_variable("shell") or ""
    except Exception:
        shell = ""

    hist_path = _shell_escape(str(hist_file))
    if "zsh" in shell:
        # Clear global history, set per-pane file, load it, then clear screen
        # precmd hook flushes history to disk after every command
        cmd = (
            f' export HISTFILE={hist_path}; export HISTSIZE={max_commands};'
            f' export SAVEHIST={max_commands}; fc -p {hist_path} 2>/dev/null;'
            f' precmd() {{ fc -W 2>/dev/null; }};'
            f' clear\n'
        )
    else:
        # bash: clear global history from memory, switch to per-pane file, load it, clear screen
        # PROMPT_COMMAND flushes history to disk after every command
        # Leading space prevents this command itself from being saved to history
        cmd = (
            f' export HISTFILE={hist_path}; export HISTSIZE={max_commands};'
            f' export HISTFILESIZE={max_commands};'
            f' history -c; history -r 2>/dev/null;'
            f' export PROMPT_COMMAND="history -a;$PROMPT_COMMAND";'
            f' clear\n'
        )

    try:
        await session.async_send_text(cmd)
    except Exception:
        logger.debug("Failed to set HISTFILE on session %s", session.session_id)


def _shell_escape(path: str) -> str:
    """
    Escape a path for safe use in shell commands.

    @param path: File system path to escape.
    @returns: Shell-safe quoted path.
    """
    return "'" + path.replace("'", "'\"'\"'") + "'"


# ─── iTerm2 entry point ───────────────────────────────────────────

if __name__ == "__main__":
    iterm2.run_forever(main)
