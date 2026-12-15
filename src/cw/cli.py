"""
CW CLI — command-line interface for Contextual-Walker.

Usage:
    cw list                         Show all Contexts with live status
    cw create <name>                Create a new Context (current window)
    cw join <name>                  Add current window to a Context
    cw open <ctx>[/<window>]        Restore closed windows
    cw close <ctx>[/<window>]       Save and close windows
    cw save [<ctx>]                 Force a snapshot
    cw history <ctx>                Show state history
    cw status                       Show daemon status
    cw windows [<ctx>]              Show windows (default: current Context)
    cw windows --all                Show ALL iTerm windows with Context info
    cw windows --untracked          Show only untracked windows
    cw focus <ctx>[/<window>]       Jump to a Context window
    cw focus -                      Jump back to previous Context
    cw backup                       Backup database to timestamped folder
    cw merge <ctx>/<window>          Merge duplicate windows
    cw health [--fix]               Diagnostic check and auto-repair
    cw completion <shell>           Output shell completion script

Communication:
    Most commands talk to the daemon via a Unix socket.
    Read-only commands (history) can read SQLite directly.
    If daemon is down, commands that need it show a clear error.
"""

from __future__ import annotations

import json
import socket
import sys
from datetime import datetime
from pathlib import Path

import click

from cw.constants import (
    CONFIG_PATH, CW_HOME, DB_PATH, DEFAULT_BACKUP_DIR,
    SOCKET_BUFFER_SIZE, SOCKET_PATH, SOCKET_TIMEOUT_SECONDS,
)


# ─── Socket communication helpers ─────────────────────────────────

def _send_to_daemon(command: str, args: dict | None = None) -> dict:
    """
    Send a JSON command to the daemon and return the response.

    @param command: Command name (e.g. "create", "list").
    @param args: Arguments dict for the command.
    @returns: Response dict from daemon.
    @raises ConnectionError: If daemon is not running.
    """
    if not SOCKET_PATH.exists():
        raise ConnectionError(
            "CW daemon is not running (socket not found).\n"
            "Start iTerm2 with the CW daemon installed, or run: cw status"
        )

    request = {"cmd": command, "args": args or {}}
    request_bytes = json.dumps(request, ensure_ascii=False).encode("utf-8")

    client_socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client_socket.settimeout(SOCKET_TIMEOUT_SECONDS)
    try:
        client_socket.connect(str(SOCKET_PATH))
        client_socket.sendall(request_bytes)
        # Read response
        chunks = []
        while True:
            chunk = client_socket.recv(SOCKET_BUFFER_SIZE)
            if not chunk:
                break
            chunks.append(chunk)
        response_data = b"".join(chunks)
        return json.loads(response_data.decode("utf-8"))
    except ConnectionRefusedError:
        raise ConnectionError(
            "CW daemon is not responding.\n"
            "It may have crashed — check: ~/.contextual-walker/daemon.log"
        )
    except socket.timeout:
        raise ConnectionError("CW daemon timed out — it may be overloaded or hung.")
    finally:
        client_socket.close()


def _daemon_required(command: str, args: dict | None = None) -> dict:
    """
    Send a command to daemon, handling errors gracefully.

    @param command: Command name.
    @param args: Arguments dict.
    @returns: Response dict.
    """
    try:
        return _send_to_daemon(command, args)
    except ConnectionError as connection_error:
        click.echo(f"Error: {connection_error}", err=True)
        sys.exit(1)


def _strip_trailing_slash(name: str) -> str:
    """Strip trailing / from context names (added by tab completion)."""
    return name.rstrip("/")


# ─── Status indicators ────────────────────────────────────────────

STATUS_ICONS = {
    "OPEN": "●",
    "PARTIAL": "◐",
    "CLOSED": "○",
}


# ─── CLI group ─────────────────────────────────────────────────────

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}


@click.group(context_settings=CONTEXT_SETTINGS)
@click.version_option(package_name="contextual-walker")
def main():
    """Contextual-Walker - persistent context manager for iTerm2."""
    pass


# ─── cw list ───────────────────────────────────────────────────────

@main.command("list")
def cmd_list():
    """
    Show all Contexts with their live status.

    Contacts the daemon to compare DB state with actual iTerm state.
    If there are discrepancies, they are shown as warnings.
    Falls back to DB-only if daemon is not running.
    """
    try:
        response = _send_to_daemon("list")
    except ConnectionError:
        # Fallback: read DB directly (no live comparison)
        click.echo("⚠ CW daemon is not running — showing DB state only\n", err=True)
        _list_from_db()
        return

    if not response.get("ok"):
        click.echo(f"Error: {response.get('error', 'Unknown error')}", err=True)
        sys.exit(1)

    data = response["data"]
    contexts = data.get("contexts", [])
    discrepancies = data.get("discrepancies", [])

    if not contexts:
        click.echo("No contexts found. Create one with: cw create <name>")
        return

    # Print contexts table
    click.echo(f"{'CONTEXT':<22} {'STATUS':<12} {'WINDOWS':<12} {'UPDATED'}")
    click.echo("─" * 60)
    for ctx in contexts:
        status = ctx["status"]
        icon = STATUS_ICONS.get(status, "?")
        window_info = f"{ctx['open_windows']}/{ctx['total_windows']}"
        updated = _format_timestamp(ctx.get("updated_at", ""))
        click.echo(f"{ctx['name']:<22} {icon} {status:<10} {window_info:<12} {updated}")

    # Print discrepancies if any
    if discrepancies:
        click.echo()
        click.echo("⚠ Discrepancies detected (DB ≠ iTerm):")
        for discrepancy_message in discrepancies:
            click.echo(f"  {discrepancy_message}")
        click.echo()
        click.echo("Run `cw save` to sync, or these will auto-resolve on next checkpoint.")
    else:
        click.echo()
        click.echo("✓ DB and iTerm state match.")


def _list_from_db():
    """
    Fallback: list Contexts from SQLite when daemon is not available.

    Shows DB state only, with a warning that live comparison is not possible.
    """
    from cw.db import CwDatabase

    if not DB_PATH.exists():
        click.echo("No CW database found. Create a context with: cw create <name>")
        return

    database = CwDatabase()
    contexts = database.list_contexts()
    database.close()

    if not contexts:
        click.echo("No contexts found. Create one with: cw create <name>")
        return

    click.echo(f"{'CONTEXT':<22} {'DB STATUS':<12} {'WINDOWS':<12} {'UPDATED'}")
    click.echo("─" * 60)
    for ctx in contexts:
        status = ctx.status
        icon = STATUS_ICONS.get(status, "?")
        window_info = f"{ctx.open_window_count}/{ctx.total_window_count}"
        updated = _format_timestamp(ctx.updated_at)
        click.echo(f"{ctx.name:<22} {icon} {status:<10} {window_info:<12} {updated}")

    click.echo()
    click.echo("⚠ Live iTerm comparison not available (daemon not running).")


# ─── cw create ─────────────────────────────────────────────────────

@main.command("create")
@click.argument("name")
@click.option("--description", "-d", default="", help="Optional description for the Context.")
@click.option("--add", "-a", is_flag=True, help="Also add the current window to the new Context.")
def cmd_create(name: str, description: str, add: bool):
    """
    Create a new Context.

    By default creates an empty Context. Use -a to also add the current window.

    \b
    Examples:
      cw create MyProject            empty Context
      cw create MyProject -a         create + add current window
      cw create MyProject -a -d "Frontend dev"
    """
    name = _strip_trailing_slash(name) if name else name
    response = _daemon_required("create", {"name": name, "description": description})
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)

    if add:
        join_response = _daemon_required("join", {"name": name})
        if join_response.get("ok"):
            click.echo(f"✓ Context '{name}' created. Current window added.")
        else:
            click.echo(f"✓ Context '{name}' created, but failed to add window: {join_response.get('error')}", err=True)
    else:
        click.echo(f"✓ Context '{name}' created. Add windows with: cw join {name}")


# ─── cw join ───────────────────────────────────────────────────────

@main.command("join")
@click.argument("name")
@click.argument("target", required=False)
@click.option("--window-name", "-w", default="", help="Name for this window within the Context.")
def cmd_join(name: str, target: str | None, window_name: str):
    """
    Add a window to an existing Context.

    NAME can include /WindowName to set the window's name in the Context.
    TARGET can be a ref number or an iTerm window title.
    If TARGET is omitted, adds the current (focused) window.

    \b
    Examples:
      cw join MyProject              add current window
      cw join MyProject/Dev          add current window, name it "Dev"
      cw join MyProject 3            add window by ref number
      cw join MyProject IoT          add window by iTerm title
      cw join MyProject/Dev IoT      add IoT window, name it "Dev"
    """
    name = _strip_trailing_slash(name) if name else name
    # Parse Context/WindowName from name argument
    if "/" in name:
        context_name, join_window_name = name.split("/", 1)
    else:
        context_name = name
        join_window_name = ""
    # -w flag overrides /WindowName
    effective_window_name = window_name or join_window_name
    args = {"name": context_name, "window_name": effective_window_name}
    if target is not None:
        try:
            args["ref"] = int(target)
        except ValueError:
            args["iterm_title"] = target

    response = _daemon_required("join", args)
    if response.get("ok"):
        source = f"\"{target}\"" if target else "Current window"
        win_label = f" as \"{effective_window_name}\"" if effective_window_name else ""
        click.echo(f"✓ {source} joined context '{context_name}'{win_label}.")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw rename ─────────────────────────────────────────────────────

@main.command("rename")
@click.argument("target")
@click.argument("new_name")
def cmd_rename(target: str, new_name: str):
    """
    Rename a Context or a Window within a Context.

    \b
    Examples:
      cw rename OldName NewName                rename Context
      cw rename MyProject/OldWin NewWinName    rename Window
    """
    target = _strip_trailing_slash(target) if target else target
    response = _daemon_required("rename", {"target": target, "new_name": new_name})
    if response.get("ok"):
        click.echo(f"✓ Renamed to '{new_name}'.")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw leave ──────────────────────────────────────────────────────

@main.command("leave")
@click.argument("target", required=False)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation prompt.")
def cmd_leave(target: str | None, yes: bool):
    """
    Remove a window from its Context.

    Without TARGET, removes the current (focused) window.
    TARGET can be Context/Window, a ref number, or an iTerm title.

    \b
    Examples:
      cw leave                         current window
      cw leave LitTerra/ДРУЖБА         specific window by name
      cw leave 14                      by ref number
      cw leave IoT                     by iTerm title
    """
    target = _strip_trailing_slash(target) if target else target
    args: dict = {"confirm": yes}
    if target is not None:
        try:
            args["ref"] = int(target)
        except ValueError:
            if "/" in target:
                args["context_window"] = target
            else:
                args["iterm_title"] = target

    response = _daemon_required("leave", args)
    if not response.get("ok"):
        error = response.get("error", "")
        if error == "confirm":
            data = response.get("data", {})
            ctx = data.get("context_name", "?")
            win = data.get("window_name", "?")
            if click.confirm(f"Remove window \"{win}\" from Context \"{ctx}\"?"):
                args["confirm"] = True
                response = _daemon_required("leave", args)
                if response.get("ok"):
                    click.echo(f"✓ Window \"{win}\" removed from \"{ctx}\".")
                else:
                    click.echo(f"Error: {response.get('error')}", err=True)
                    sys.exit(1)
            else:
                click.echo("Cancelled.")
        else:
            click.echo(f"Error: {error}", err=True)
            sys.exit(1)
    else:
        data = response.get("data", {})
        click.echo(f"✓ Window \"{data.get('window_name', '?')}\" removed from \"{data.get('context_name', '?')}\".")


# ─── cw open ───────────────────────────────────────────────────────

@main.command("open")
@click.argument("name")
def cmd_open(name: str):
    """
    Restore closed windows of a Context.

    NAME can be "ContextName" (restore all) or "ContextName/WindowName" (one window).
    """
    name = _strip_trailing_slash(name) if name else name
    response = _daemon_required("open", {"name": name})
    if response.get("ok"):
        already_open = response["data"].get("already_open")
        if already_open:
            click.echo(f"Window \"{already_open}\" is already open — switched to it.")
        else:
            restored = response["data"].get("restored_windows", 0)
            if restored == 0:
                click.echo("No closed windows to restore.")
            else:
                click.echo(f"✓ Restored {restored} window(s).")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw close ──────────────────────────────────────────────────────

@main.command("close")
@click.argument("name", required=False)
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation when closing current window.")
def cmd_close(name: str | None, yes: bool):
    """
    Save state and close windows of a Context.

    Without NAME, closes the current window (asks for confirmation).
    NAME can be "ContextName" (close all) or "ContextName/WindowName" (one window).
    State is saved before closing — if save fails, close is aborted.

    \b
    Examples:
      cw close                         close current window (confirm)
      cw close -y                      close current window (no confirm)
      cw close MyProject               close all windows in Context
      cw close MyProject/Development   close one window
    """
    name = _strip_trailing_slash(name) if name else name
    if name is None:
        # Close current window — need to find which context it belongs to
        response = _daemon_required("close_current", {"confirm": yes})
        if not response.get("ok"):
            error = response.get("error", "")
            if error == "confirm":
                data = response.get("data", {})
                ctx = data.get("context_name", "?")
                win = data.get("window_name", "?")
                prompt = (
                    "Close the "
                    + click.style("current", bold=True, fg="yellow")
                    + f" window \"{win}\" in Context \"{ctx}\"?"
                )
                if click.confirm(prompt):
                    response = _daemon_required("close_current", {"confirm": True})
                    if response.get("ok"):
                        click.echo(f"✓ Saved and closed \"{win}\".")
                    else:
                        click.echo(f"Error: {response.get('error')}", err=True)
                        sys.exit(1)
                else:
                    click.echo("Cancelled.")
            elif error == "untracked":
                prompt = (
                    click.style("WARNING", bold=True, fg="red")
                    + ": This window is NOT in any Context.\n"
                    + "Closing will "
                    + click.style("permanently lose", bold=True, fg="red")
                    + " all history and state.\n"
                    + "Close anyway?"
                )
                if click.confirm(prompt):
                    response = _daemon_required("close_current", {"confirm": True, "untracked": True})
                    if response.get("ok"):
                        click.echo("✓ Window closed. History cleaned up.")
                    else:
                        click.echo(f"Error: {response.get('error')}", err=True)
                        sys.exit(1)
                else:
                    click.echo("Cancelled. Add to a context first: cw join <context>")
            else:
                click.echo(f"Error: {error}", err=True)
                sys.exit(1)
        else:
            data = response.get("data", {})
            click.echo(f"✓ Saved and closed \"{data.get('window_name', '?')}\".")
    else:
        if not yes:
            if "/" in name:
                ctx_part, win_part = name.split("/", 1)
                prompt = f"Close window \"{win_part}\" in Context \"{ctx_part}\"?"
            else:
                prompt = f"Close all windows in Context \"{name}\"?"
            if not click.confirm(prompt):
                click.echo("Cancelled.")
                return

        response = _daemon_required("close", {"name": name})
        if response.get("ok"):
            closed = response["data"].get("closed_windows", 0)
            if closed == 0:
                click.echo("No open windows to close (already closed?).")
            else:
                click.echo(f"✓ Saved and closed {closed} window(s).")
        else:
            click.echo(f"Error: {response.get('error')}", err=True)
            sys.exit(1)


# ─── cw save ───────────────────────────────────────────────────────

@main.command("save")
@click.argument("name", required=False)
def cmd_save(name: str | None):
    """
    Force an explicit snapshot of a Context (or all Contexts).

    NAME is optional — if omitted, saves all Contexts.
    """
    name = _strip_trailing_slash(name) if name else name
    args = {"name": name} if name else {}
    response = _daemon_required("save", args)
    if response.get("ok"):
        saved = response["data"].get("saved_contexts", 0)
        click.echo(f"✓ Snapshot saved for {saved} context(s).")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw history ────────────────────────────────────────────────────

@main.command("history")
@click.argument("name")
@click.option("--limit", "-n", default=20, help="Number of entries to show.")
def cmd_history(name: str, limit: int):
    """
    Show state history (snapshots) for a Context.

    This reads directly from the database — daemon not required.
    """
    name = _strip_trailing_slash(name) if name else name
    from cw.db import CwDatabase

    if not DB_PATH.exists():
        click.echo("No CW database found.", err=True)
        sys.exit(1)

    database = CwDatabase()
    context = database.get_context_by_name(name)
    if not context:
        database.close()
        click.echo(f"Context '{name}' not found.", err=True)
        sys.exit(1)

    entries = database.get_history(context.id, limit=limit)
    database.close()

    if not entries:
        click.echo(f"No history for '{name}'. Use `cw save {name}` to create a snapshot.")
        return

    click.echo(f"History for '{name}' (newest first):\n")
    click.echo(f"  {'TIMESTAMP':<24} {'EVENT'}")
    click.echo(f"  {'─' * 50}")
    for entry in entries:
        timestamp = _format_timestamp(entry.created_at)
        click.echo(f"  {timestamp:<24} {entry.event_type}")


# ─── cw windows ───────────────────────────────────────────────────

@main.command("windows")
@click.argument("name", required=False)
@click.option(
    "-v", "--verbose", count=True,
    help="Detail level: -v shows tabs, -vv shows tabs+panes with CWDs.",
)
@click.option("--all", "show_all", is_flag=True, help="Show ALL iTerm windows with Context info.")
@click.option("--untracked", is_flag=True, help="Show only windows NOT belonging to any Context.")
def cmd_windows(name: str | None, verbose: int, show_all: bool, untracked: bool):
    """
    Show windows belonging to a Context, or all iTerm windows.

    \b
    Modes:
      cw windows                  current Context (auto-detected)
      cw windows MyProject        specific Context
      cw windows --all            ALL iTerm windows (tracked + untracked)
      cw windows --untracked      only windows NOT in any Context

    \b
    Detail levels:
      (default)                   windows only
      -v                          windows + tabs
      -vv                         windows + tabs + panes with CWDs

    \b
    With --all/--untracked, each window shows a ref number (#1, #2, ...)
    that you can use with `cw join` to add it to a Context:
      cw join MyProject 3
    """
    name = _strip_trailing_slash(name) if name else name
    # ─── Mode: --all or --untracked (live iTerm windows) ───────────
    if show_all or untracked:
        filter_mode = "untracked" if untracked else "all"
        response = _daemon_required("all_windows", {"filter": filter_mode})
        if not response.get("ok"):
            click.echo(f"Error: {response.get('error')}", err=True)
            sys.exit(1)
        windows = response["data"]["windows"]
        if not windows:
            if untracked:
                click.echo("All windows are tracked by a Context.")
            else:
                click.echo("No iTerm windows found.")
            return

        click.echo(f"\n  {'REF':<5} {'CONTEXT':<18} {'WINDOW':<18} {'ITERM TITLE':<25} {'TABS':>4}  {'PANES':>5}")
        click.echo("  " + "─" * 80)
        for win in windows:
            is_cur = win.get("is_current")
            ctx = win["context_name"] or "—"
            wname = win["window_name"] or "—"
            title = (win["iterm_title"] or "")[:24]
            tracked_icon = "●" if win["tracked"] else "○"

            # REF: bold yellow for current, normal otherwise
            ref_str = str(win['ref'])
            if is_cur:
                ref_part = click.style(f"{ref_str:<5}", bold=True, fg="yellow")
            else:
                ref_part = f"{ref_str:<5}"

            wname_part = f"{wname:<18}"

            post = f" {title:<25} {win['tabs']:>3}  {win['panes']:>5}"
            if is_cur:
                # ▶ is 2 chars wide in terminal — steal 1 from ctx padding, 1 from space before wname
                pre = f"  {ref_part} {tracked_icon} {ctx:<16}"
                arrow = click.style("▶", bold=True, fg="yellow")
                wname_styled = click.style(f" {wname:<18}", underline=True)
                click.echo(f"{pre}{arrow}{wname_styled}{post}")
            else:
                pre = f"  {ref_part} {tracked_icon} {ctx:<17} "
                click.echo(f"{pre}{wname_part}{post}")
        if untracked:
            click.echo(f"\nTo add: cw join MyContext <ref>    To jump: cw go <ref>")
        return

    # ─── Mode: specific Context or auto-detect ─────────────────────
    if not name:
        # Auto-detect: ask daemon which Context the current window belongs to
        try:
            response = _send_to_daemon("current")
            if response.get("ok"):
                name = response["data"].get("context_name")
        except ConnectionError:
            pass

        if not name:
            click.echo("Current window is not tracked by any Context.", err=True)
            click.echo("Use `cw windows --all` to see all windows,", err=True)
            click.echo("or specify a context: cw windows <name>", err=True)
            sys.exit(1)

    # Try live state from daemon (always fresh); fall back to DB
    live_data = None
    try:
        resp = _send_to_daemon("windows_live", {"context_name": name})
        if resp.get("ok"):
            live_data = resp["data"]
    except Exception:
        pass

    if live_data:
        _display_context_live(live_data, verbose)
    else:
        # Fallback to DB
        from cw.db import CwDatabase
        if not DB_PATH.exists():
            click.echo("No CW database found.", err=True)
            sys.exit(1)
        database = CwDatabase()
        context = database.get_context_by_name(name)
        database.close()
        if not context:
            click.echo(f"Context '{name}' not found.", err=True)
            sys.exit(1)
        click.echo(f"\n{context.name} (DB state — daemon not available)\n")
        for window in context.windows:
            if not window.is_member:
                continue
            icon = "●" if window.is_open else "○"
            click.echo(f"  {icon}  {window.name:<20} {len(window.tabs)} tab(s)")


def _display_context_live(data: dict, verbose: int):
    """Display context windows from live daemon data."""
    click.echo(f"\n{data['context_name']}\n")
    for window in data["windows"]:
        icon = "●" if window["is_open"] else "○"
        tabs = window["tabs"]
        tab_count = len(tabs)
        pane_count = sum(len(t["panes"]) for t in tabs)
        is_cur = window.get("is_current", False)

        wname_styled = click.style(window["name"], bold=True, fg="yellow")
        counts_styled = click.style(f"{tab_count} tab(s), {pane_count} pane(s)", fg="yellow")
        if is_cur:
            arrow = click.style("▶", bold=True, fg="yellow")
            click.echo(f"{icon} {arrow} {wname_styled}  {counts_styled}")
        else:
            click.echo(f"{icon}    {wname_styled}  {counts_styled}")

        if verbose >= 1:
            for tab in tabs:
                is_selected = tab.get("is_selected", False)
                tab_num = click.style(str(tab["tab_order"] + 1), bold=True, fg="blue")
                tab_title = tab.get("title", "")
                if tab_title:
                    tab_label = f"{tab_num}: {click.style(tab_title, fg='blue')}"
                else:
                    tab_label = tab_num

                if is_selected:
                    arrow = click.style("▶", bold=True, fg="blue")
                    click.echo(f"    {arrow} {tab_label}")
                else:
                    click.echo(f"       {tab_label}")

                if verbose >= 2:
                    panes = tab.get("panes", [])
                    for pane_index, pane in enumerate(panes):
                        is_last = (pane_index == len(panes) - 1)
                        connector = "└──" if is_last else "├──"
                        pane_num = click.style(f"({pane_index + 1})", bold=True)
                        pane_title = pane.get("title", "") or pane.get("profile", "") or ""
                        cwd_info = f"  [{pane['cwd']}]" if pane.get("cwd") else ""
                        if pane.get("is_active"):
                            marker = click.style("▶", bold=True, fg="green")
                            click.echo(f"      │  {connector} {marker} {pane_num} {pane_title}{cwd_info}")
                        else:
                            click.echo(f"      │  {connector}    {pane_num} {pane_title}{cwd_info}")

                        if verbose >= 3:
                            dim = lambda t: click.style(t, dim=True)
                            hist = pane.get("history_file", "")
                            cw_pid = pane.get("cw_pane_id", "")
                            if cw_pid:
                                click.echo(f"      │              {dim('id: ' + cw_pid)}")
                            if hist:
                                click.echo(f"      │              {dim('history: ' + hist)}")


# ─── cw history-pane ───────────────────────────────────────────────

@main.command("history-pane")
@click.option("--file", "show_file", is_flag=True, help="Show history file path for current pane.")
@click.option("--cat", "show_content", is_flag=True, help="Show contents of history file.")
@click.option("-n", "--limit", default=20, help="Number of commands to show.")
def cmd_history_pane(show_file: bool, show_content: bool, limit: int):
    """
    Show per-pane command history for the current pane.

    \b
    Examples:
      cw history-pane              last 20 commands in this pane
      cw history-pane -n 50        last 50 commands
      cw history-pane --file       show history file path
      cw history-pane --cat        show raw file contents
    """
    response = _daemon_required("pane_history_info")
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)

    data = response["data"]
    hist_file = data.get("history_file", "")
    cw_pane_id = data.get("cw_pane_id", "")

    if not hist_file:
        click.echo("No history file for current pane.", err=True)
        sys.exit(1)

    if show_file:
        click.echo(hist_file)
        return

    from pathlib import Path
    hist_path = Path(hist_file)
    if not hist_path.exists():
        click.echo(f"History file not found: {hist_file}")
        click.echo("(No commands recorded yet in this pane.)")
        return

    if show_content:
        click.echo(hist_path.read_text())
        return

    # Show last N commands
    lines = hist_path.read_text().strip().splitlines()
    commands = lines[-limit:] if len(lines) > limit else lines
    if not commands:
        click.echo("(No commands recorded yet in this pane.)")
        return

    click.echo(f"Last {len(commands)} command(s) in this pane:\n")
    for i, cmd in enumerate(commands, 1):
        click.echo(f"  {i:>3}  {cmd}")
    click.echo(f"\nHistory file: {click.style(hist_file, dim=True)}")


# ─── cw move ───────────────────────────────────────────────────────

@main.command("move")
@click.argument("target")
@click.option("-w", "--window", "move_window", is_flag=True, default=False,
              help="Move the entire window (not just the current tab).")
def cmd_move(target: str, move_window: bool):
    """
    Move the current tab (or window) to a Context/Window.

    Creates the Context and/or Window if they don't exist (asks first).

    \b
    Examples:
      cw move MyProject/Dev          move tab to window "Dev" in "MyProject"
      cw move -w CLI/Екстензије      move entire window to "CLI" context
      cw move NewProject/Main        creates both if needed
    """
    target = _strip_trailing_slash(target) if target else target
    if "/" not in target:
        click.echo("Error: specify Context/Window (e.g. cw move MyProject/Dev)", err=True)
        sys.exit(1)

    context_name, window_name = target.split("/", 1)
    if not context_name or not window_name:
        click.echo("Error: both Context and Window name required (e.g. cw move MyProject/Dev)", err=True)
        sys.exit(1)

    # Move entire window = leave current context + join new one
    if move_window:
        # Leave current context first
        response = _daemon_required("leave", {"confirm": True})
        if not response.get("ok"):
            error = response.get("error", "")
            if error != "Window is not tracked by any Context":
                click.echo(f"Error leaving current context: {error}", err=True)
                sys.exit(1)
        # Join new context
        response = _daemon_required("join", {
            "name": context_name,
            "window_name": window_name,
        })
        if response.get("ok"):
            click.echo(f"✓ Window moved to {context_name}/{window_name}.")
        else:
            click.echo(f"Error: {response.get('error')}", err=True)
            sys.exit(1)
        return

    # First check what exists
    response = _daemon_required("move_tab", {
        "context_name": context_name,
        "window_name": window_name,
        "confirm_create": False,
    })

    if not response.get("ok"):
        error = response.get("error", "")
        if error == "confirm_context":
            if not click.confirm(f"Context \"{context_name}\" doesn't exist. Create it?"):
                click.echo("Cancelled.")
                return
            response = _daemon_required("move_tab", {
                "context_name": context_name,
                "window_name": window_name,
                "confirm_create": True,
                "create_context": True,
                "create_window": True,
            })
        elif error == "confirm_window":
            if not click.confirm(f"Window \"{window_name}\" doesn't exist in \"{context_name}\". Create it?"):
                click.echo("Cancelled.")
                return
            response = _daemon_required("move_tab", {
                "context_name": context_name,
                "window_name": window_name,
                "confirm_create": True,
                "create_window": True,
            })

    if response.get("ok"):
        click.echo(f"✓ Tab moved to {context_name}/{window_name}.")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw merge ─────────────────────────────────────────────────────

@main.command("merge")
@click.argument("target")
def cmd_merge(target: str):
    """
    Merge duplicate windows (same name in same context).

    \b
    Examples:
      cw merge Colabo/DataTalks    merge duplicate "DataTalks" windows in "Colabo"
    """
    target = _strip_trailing_slash(target) if target else target
    if "/" not in target:
        click.echo("Error: specify Context/Window (e.g. cw merge Colabo/DataTalks)", err=True)
        sys.exit(1)

    context_name, window_name = target.split("/", 1)
    if not context_name or not window_name:
        click.echo("Error: both Context and Window name required", err=True)
        sys.exit(1)

    # Dry run first — show what would happen
    response = _daemon_required("merge", {
        "context_name": context_name,
        "window_name": window_name,
        "confirm": False,
    })
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)

    plan = response["data"]["plan"]
    target_info = plan["target"]
    click.echo(click.style("Merge plan:", bold=True))
    click.echo(f"  Target: {target_info['tabs']} tab(s), {target_info['panes']} pane(s)"
               f"{' (open)' if target_info['is_open'] else ' (closed)'}")

    for i, src in enumerate(plan["sources"], 1):
        click.echo(f"  Source #{i}: {src['tabs']} tab(s), {src['panes']} pane(s)")
        if src["tabs_to_move"]:
            click.echo(f"    Move: {', '.join(src['tabs_to_move'])}")
        if src["tabs_to_deduplicate"]:
            for dup in src["tabs_to_deduplicate"]:
                click.echo(f"    Dedup: \"{dup['title']}\" — keep {dup['keep']}"
                           f" ({dup['source_panes']} vs {dup['target_panes']} panes)")

    if not click.confirm("\nProceed with merge?"):
        click.echo("Cancelled.")
        return

    # Execute
    response = _daemon_required("merge", {
        "context_name": context_name,
        "window_name": window_name,
        "confirm": True,
    })
    if response.get("ok"):
        data = response["data"]
        click.echo(f"✓ Merged: {data['merged_tabs']} tab(s) moved, "
                   f"{data['deduplicated_tabs']} deduplicated, "
                   f"{data['deactivated_windows']} window(s) deactivated.")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw current ────────────────────────────────────────────────────

@main.command("current")
def cmd_current():
    """
    Show which Context the current window belongs to.
    """
    response = _daemon_required("current")
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)
    data = response["data"]
    ctx = data.get("context_name")
    win = data.get("window_name")
    if ctx:
        click.echo(f"{ctx} / {win}")
    else:
        click.echo("Current window is not tracked by any Context.")


# ─── cw refresh ────────────────────────────────────────────────────

@main.command("refresh")
def cmd_refresh():
    """
    Re-apply CW user variables (badge, context/window names) to all
    tracked windows. Use after changing badge settings or after daemon
    code updates.
    """
    response = _daemon_required("refresh")
    if response.get("ok"):
        count = response["data"].get("refreshed", 0)
        click.echo(f"✓ Refreshed {count} window(s).")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw go ─────────────────────────────────────────────────────────

@main.command("go")
@click.argument("target")
def cmd_go(target: str):
    """
    Jump to a window (bring it to front).

    TARGET can be a Context name, Context/Window, ref number,
    iTerm window title, or "-" to jump back.

    \b
    Examples:
      cw go MyProject                last used window in Context
      cw go MyProject/Development    specific window by CW name
      cw go -                        jump back to previous Context
      cw go 3                        window by ref number
      cw go IoT                      window by iTerm title
    """
    target = _strip_trailing_slash(target) if target else target
    # Number = ref
    try:
        ref = int(target)
        response = _daemon_required("focus_ref", {"ref": ref})
    except ValueError:
        # Try as context name first, fall back to iTerm title
        response = _daemon_required("focus", {"name": target})
        if not response.get("ok") and "not found" in response.get("error", ""):
            response = _daemon_required("focus_title", {"title": target})

    if response.get("ok"):
        data = response["data"]
        click.echo(f"✓ {data.get('focused', '')}")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw reload ─────────────────────────────────────────────────────

@main.command("reload")
def cmd_reload():
    """
    Reload daemon code without restarting iTerm2.

    Use after editing CW source code. The daemon reloads all
    Python modules so changes take effect immediately.
    """
    response = _daemon_required("reload")
    if response.get("ok"):
        data = response["data"]
        modules = data.get("reloaded", [])
        warnings = data.get("warnings", [])
        click.echo(f"✓ Daemon reloaded ({len(modules)} modules)")
        for warning in warnings:
            click.echo(f"⚠ {warning}")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw status ─────────────────────────────────────────────────────

@main.command("status")
def cmd_status():
    """Show CW daemon status."""
    try:
        response = _send_to_daemon("status")
        if response.get("ok"):
            click.echo("✓ CW daemon is running.")
            data = response["data"]
            click.echo(f"  Database: {data.get('db_path', '?')}")
            click.echo(f"  Socket:   {data.get('socket_path', '?')}")
        else:
            click.echo(f"⚠ Daemon responded with error: {response.get('error')}", err=True)
    except ConnectionError as connection_error:
        click.echo(f"✗ {connection_error}", err=True)
        sys.exit(1)


# ─── cw restore-backup ─────────────────────────────────────────────

@main.command("restore-backup")
@click.argument("target")
@click.option("--from", "backup_path", required=True, help="Path to backup cw.sqlite file or backup folder.")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation.")
def cmd_restore_backup(target: str, backup_path: str, yes: bool):
    """
    Restore a Context (or Context/Window) from a backup database.

    Replaces the current state in DB with state from the backup.
    Use `cw backup` to see available backups.

    \b
    Examples:
      cw restore-backup Дружба --from ~/.contextual-walker/backups/2026-10-13_20-28-14
      cw restore-backup Дружба/Школа --from /path/to/cw.sqlite
    """
    from cw.db import CwDatabase
    target = _strip_trailing_slash(target) if target else target
    context_name, _, window_filter = target.partition("/")
    window_filter = window_filter.strip()

    # Resolve backup path (supports .zip, directory, or direct .sqlite)
    import tempfile
    import zipfile

    backup_file = Path(backup_path)
    _tmp_dir = None  # keeps temp dir alive until function exits
    if backup_file.suffix == ".zip" and backup_file.is_file():
        _tmp_dir = tempfile.TemporaryDirectory()
        zipfile.ZipFile(backup_file).extractall(_tmp_dir.name)
        backup_file = Path(_tmp_dir.name) / "cw.sqlite"
    elif backup_file.is_dir():
        backup_file = backup_file / "cw.sqlite"
    if not backup_file.exists():
        click.echo(f"Error: backup not found: {backup_file}", err=True)
        sys.exit(1)

    # Open backup DB
    backup_db = CwDatabase(db_path=backup_file)
    backup_ctx = backup_db.get_context_by_name(context_name)
    if not backup_ctx:
        backup_db.close()
        click.echo(f"Error: Context '{context_name}' not found in backup.", err=True)
        sys.exit(1)

    # Show what will be restored
    backup_windows = [w for w in backup_ctx.windows if w.is_member]
    if window_filter:
        backup_windows = [w for w in backup_windows if w.name == window_filter]
    if not backup_windows:
        backup_db.close()
        click.echo(f"Error: no matching windows in backup.", err=True)
        sys.exit(1)

    click.echo(f"\nWill restore from: {backup_file}")
    click.echo(f"Context: {context_name}\n")
    for w in backup_windows:
        tab_count = len(w.tabs)
        pane_count = sum(len(t.panes) for t in w.tabs)
        click.echo(f"  {w.name:<25} {tab_count} tab(s), {pane_count} pane(s)")

    if not yes:
        click.echo("")
        if not click.confirm("Restore? This REPLACES current state for these windows."):
            click.echo("Cancelled.")
            backup_db.close()
            return

    # Open live DB and restore
    live_db = CwDatabase()
    live_ctx = live_db.get_context_by_name(context_name)

    with live_db.transaction() as cursor:
        if live_ctx:
            # Delete existing windows that match
            for w in live_ctx.windows:
                if window_filter and w.name != window_filter:
                    continue
                cursor.execute("DELETE FROM tabs WHERE window_id = ?", (w.id,))
                cursor.execute("DELETE FROM windows WHERE id = ?", (w.id,))

        # Copy from backup
        for w in backup_windows:
            # Copy window
            w_row = backup_db.conn.execute("SELECT * FROM windows WHERE id = ?", (w.id,)).fetchone()
            if w_row:
                cols = [desc[0] for desc in backup_db.conn.execute("SELECT * FROM windows LIMIT 0").description]
                placeholders = ",".join(["?"] * len(cols))
                cursor.execute(f"INSERT OR REPLACE INTO windows ({','.join(cols)}) VALUES ({placeholders})", tuple(w_row))

            # Copy tabs and panes
            for tab in w.tabs:
                # Deactivate any mapping that references this tab UUID
                # (prevents checkpoint from stealing it back to another window)
                cursor.execute("UPDATE id_mappings SET is_active = 0 WHERE cw_id = ?", (tab.id,))
                # Remove tab from any other window it may be in
                cursor.execute("DELETE FROM tabs WHERE id = ?", (tab.id,))

                t_row = backup_db.conn.execute("SELECT * FROM tabs WHERE id = ?", (tab.id,)).fetchone()
                if t_row:
                    cols = [desc[0] for desc in backup_db.conn.execute("SELECT * FROM tabs LIMIT 0").description]
                    placeholders = ",".join(["?"] * len(cols))
                    cursor.execute(f"INSERT INTO tabs ({','.join(cols)}) VALUES ({placeholders})", tuple(t_row))

                for pane in tab.panes:
                    # Same: deactivate mapping, remove from other tabs
                    cursor.execute("UPDATE id_mappings SET is_active = 0 WHERE cw_id = ?", (pane.id,))
                    cursor.execute("DELETE FROM panes WHERE id = ?", (pane.id,))

                    p_row = backup_db.conn.execute("SELECT * FROM panes WHERE id = ?", (pane.id,)).fetchone()
                    if p_row:
                        cols = [desc[0] for desc in backup_db.conn.execute("SELECT * FROM panes LIMIT 0").description]
                        placeholders = ",".join(["?"] * len(cols))
                        cursor.execute(f"INSERT OR REPLACE INTO panes ({','.join(cols)}) VALUES ({placeholders})", tuple(p_row))

    # Restore per-pane history files from backup
    from cw.constants import HISTORY_DIR
    backup_history_dir = backup_file.parent / "history"
    restored_history = 0
    if backup_history_dir.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        # Only restore history files for panes being restored
        restored_pane_ids = {p.id for w in backup_windows for t in w.tabs for p in t.panes}
        import shutil
        for hist_file in backup_history_dir.iterdir():
            if hist_file.is_file() and any(pid in hist_file.name for pid in restored_pane_ids):
                shutil.copy2(str(hist_file), str(HISTORY_DIR / hist_file.name))
                restored_history += 1

    msg = f"\n✓ Restored {len(backup_windows)} window(s) for '{context_name}'."
    if restored_history:
        msg += f"\n  + {restored_history} history file(s)"
    click.echo(msg)

    backup_db.close()
    live_db.close()


# ─── cw backup ─────────────────────────────────────────────────────

@main.command("backup")
@click.option(
    "--target", "-t", default=None,
    help="Backup directory. Default: configured dir or ~/.contextual-walker/backups/",
)
def cmd_backup(target: str | None):
    """
    Backup the CW database to a timestamped folder.

    Creates a new subfolder with the current date and time,
    copies the database and config into it.

    The backup directory can be configured during install or
    with: cw config --backup-dir /path/to/backups
    """
    import shutil
    import sqlite3
    import tempfile
    import zipfile
    from cw.constants import HISTORY_DIR

    backup_dir = _resolve_backup_dir(target)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    if not DB_PATH.exists():
        click.echo("No CW database found — nothing to backup.", err=True)
        sys.exit(1)

    backup_dir.mkdir(parents=True, exist_ok=True)
    zip_path = backup_dir / f"{timestamp}.zip"

    # Build backup in a temp dir, then zip it
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)

        # Copy database (SQLite backup API for consistency)
        backup_db_path = tmp_dir / "cw.sqlite"
        source_conn = sqlite3.connect(str(DB_PATH))
        backup_conn = sqlite3.connect(str(backup_db_path))
        source_conn.backup(backup_conn)
        backup_conn.close()
        source_conn.close()

        # Copy config if it exists
        if CONFIG_PATH.exists():
            shutil.copy2(str(CONFIG_PATH), str(tmp_dir / "config.json"))

        # Copy per-pane history files
        if HISTORY_DIR.exists():
            shutil.copytree(str(HISTORY_DIR), str(tmp_dir / "history"))

        # Zip everything
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for file in tmp_dir.rglob("*"):
                if file.is_file():
                    zf.write(file, file.relative_to(tmp_dir))

    zip_size = zip_path.stat().st_size
    if zip_size < 1024:
        size_str = f"{zip_size} B"
    elif zip_size < 1024 * 1024:
        size_str = f"{zip_size / 1024:.1f} KB"
    else:
        size_str = f"{zip_size / (1024 * 1024):.1f} MB"
    click.echo(f"✓ Backup created: {zip_path}")
    click.echo(f"  Size: {size_str}")


# ─── cw config ─────────────────────────────────────────────────────

@main.command("config")
@click.option("--backup-dir", default=None, help="Set the default backup directory.")
@click.option("--history-max", default=None, type=int, help="Max commands per pane history (default: 100).")
@click.option("--show", is_flag=True, help="Show current configuration.")
def cmd_config(backup_dir: str | None, history_max: int | None, show: bool):
    """
    View or update CW configuration.

    Configuration is stored in ~/.contextual-walker/config.json.
    """
    from cw.constants import DEFAULT_HISTORY_MAX_COMMANDS
    config = _load_config()

    if show or (backup_dir is None and history_max is None):
        click.echo("CW Configuration:")
        click.echo(f"  Backup dir:       {config.get('backup_dir', str(DEFAULT_BACKUP_DIR))}")
        click.echo(f"  History per pane:  {config.get('history_max_commands', DEFAULT_HISTORY_MAX_COMMANDS)} commands")
        click.echo(f"  Config file:       {CONFIG_PATH}")
        return

    if backup_dir is not None:
        resolved = Path(backup_dir).expanduser().resolve()
        config["backup_dir"] = str(resolved)
        click.echo(f"✓ Backup directory set to: {resolved}")

    if history_max is not None:
        config["history_max_commands"] = history_max
        click.echo(f"✓ History max commands set to: {history_max}")

    _save_config(config)


# ─── Config helpers ───────────────────────────────────────────────

def _load_config() -> dict:
    """
    Load CW configuration from config.json.

    @returns: Config dict. Empty dict if file doesn't exist.
    """
    if CONFIG_PATH.exists():
        return json.loads(CONFIG_PATH.read_text())
    return {}


def _save_config(config: dict) -> None:
    """
    Save CW configuration to config.json.

    @param config: Config dict to save.
    """
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")


def _resolve_backup_dir(override: str | None = None) -> Path:
    """
    Determine the backup directory from (in priority order):
    1. Explicit --target argument
    2. Config file backup_dir setting
    3. Default: ~/.contextual-walker/backups/

    @param override: Explicit path from --target, or None.
    @returns: Resolved Path to backup directory.
    """
    if override:
        return Path(override).expanduser().resolve()
    config = _load_config()
    if "backup_dir" in config:
        return Path(config["backup_dir"])
    return DEFAULT_BACKUP_DIR


# ─── cw completion ─────────────────────────────────────────────────

@main.command("completion")
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
def cmd_completion(shell: str):
    """
    Output shell completion script.

    Install with:
        cw completion bash >> ~/.bashrc
        cw completion zsh  >> ~/.zshrc
        cw completion fish > ~/.config/fish/completions/cw.fish
    """
    from cw.completion import generate_completion
    click.echo(generate_completion(shell))


# ─── cw delete ─────────────────────────────────────────────────────

@main.command("delete")
@click.argument("name")
@click.option("--yes", "-y", is_flag=True, help="Skip confirmation.")
def cmd_delete(name: str, yes: bool):
    """
    Delete a Context (soft-delete, recoverable).

    Closes all open windows first, then marks the Context as deleted.
    The Context can be recovered from snapshots if needed.

    \b
    Examples:
      cw delete OldProject
      cw delete __cw_e2e_hist_75795 -y
    """
    name = _strip_trailing_slash(name) if name else name

    if not yes:
        response = _daemon_required("delete_context", {"name": name, "confirm": False})
        if not response.get("ok"):
            error = response.get("error", "")
            if error == "confirm":
                data = response.get("data", {})
                total = data.get("total_windows", 0)
                opened = data.get("open_windows", 0)
                msg = f"Delete Context \"{name}\"?"
                if opened:
                    msg += f" ({opened} open window(s) will be closed)"
                elif total:
                    msg += f" ({total} window(s))"
                if not click.confirm(msg):
                    click.echo("Cancelled.")
                    return
            else:
                click.echo(f"Error: {error}", err=True)
                sys.exit(1)

    response = _daemon_required("delete_context", {"name": name, "confirm": True})
    if response.get("ok"):
        click.echo(f"✓ Context \"{name}\" deleted.")
    else:
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)


# ─── cw search ─────────────────────────────────────────────────────

@main.command("search")
@click.argument("query")
@click.option(
    "--depth", "-d",
    type=click.Choice(["context", "window", "tab", "pane", "history", "content"]),
    default="history",
    help="How deep to search (default: history).",
)
@click.option(
    "--match", "-m", "match_type",
    type=click.Choice(["exact", "fuzzy", "regex"]),
    default="fuzzy",
    help="Match mode (default: fuzzy with Latin↔Cyrillic transliteration).",
)
def cmd_search(query: str, depth: str, match_type: str):
    """
    Search through CW hierarchy for QUERY.

    \b
    Searches context names, window names, tab titles, pane CWDs,
    pane history, and live terminal content — grouped by location.
    """
    response = _daemon_required("search", {
        "query": query,
        "depth": depth,
        "match": match_type,
    })
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)

    data = response["data"]
    matches = data["matches"]

    click.echo(click.style(
        f'\n\U0001f50d "{data["query"]}" ({data["match_type"]}, depth={depth})',
        bold=True,
    ))

    if not matches:
        click.echo("\nNo matches found.")
        return

    click.echo(f"\n{len(matches)} match(es):\n")

    # Group matches by context → window hierarchy
    from collections import OrderedDict
    grouped: dict[str, dict] = OrderedDict()

    for m in matches:
        path = m["path"]
        ctx_name = path[0] if len(path) > 0 else "?"
        win_name = path[1] if len(path) > 1 else None
        tab_name = path[2] if len(path) > 2 else None
        pane_name = path[3] if len(path) > 3 else None

        if ctx_name not in grouped:
            grouped[ctx_name] = OrderedDict()

        ctx_group = grouped[ctx_name]
        level = m["level"]

        if level == "context":
            ctx_group.setdefault("__context__", []).append(m)
        elif win_name is not None:
            if win_name not in ctx_group:
                ctx_group[win_name] = OrderedDict()
            win_group = ctx_group[win_name]

            if level == "window":
                win_group.setdefault("__window__", []).append(m)
            elif tab_name is not None:
                if tab_name not in win_group:
                    win_group[tab_name] = OrderedDict()
                tab_group = win_group[tab_name]

                if level == "tab":
                    tab_group.setdefault("__tab__", []).append(m)
                elif pane_name is not None:
                    if pane_name not in tab_group:
                        tab_group[pane_name] = []
                    tab_group[pane_name].append(m)

    # Render
    for ctx_name, ctx_group in grouped.items():
        click.echo(click.style(ctx_name, fg="yellow", bold=True))

        if "__context__" in ctx_group:
            for m in ctx_group["__context__"]:
                click.echo(f"  matched: {m['text']}")

        for win_name, win_group in ctx_group.items():
            if win_name == "__context__" or not isinstance(win_group, dict):
                continue
            click.echo(f"  \u2514\u2500\u2500 {click.style(win_name, fg='yellow')}")

            if "__window__" in win_group:
                for m in win_group["__window__"]:
                    click.echo(f"        matched: {m['text']}")

            for tab_name, tab_group in win_group.items():
                if tab_name == "__window__" or not isinstance(tab_group, dict):
                    continue
                click.echo(f"        \u2514\u2500\u2500 {click.style('[tab] ' + tab_name, fg='blue')}")

                if "__tab__" in tab_group:
                    for m in tab_group["__tab__"]:
                        click.echo(f"              matched: {m['text']}")

                for pane_name, pane_matches in tab_group.items():
                    if pane_name == "__tab__" or not isinstance(pane_matches, list):
                        continue
                    click.echo(f"              \u2514\u2500\u2500 {click.style('[pane] ' + pane_name, fg='green')}")
                    for m in pane_matches:
                        line_info = f":{m['line']}" if m.get("line") else ""
                        label = f"[{m['level']}{line_info}]"
                        click.echo(f"                    \u2514\u2500\u2500 {label} {m['text']}")

    click.echo()


# ─── cw health ─────────────────────────────────────────────────────

@main.command("health")
@click.option("--fix", is_flag=True, help="Attempt auto-repair (re-pair windows, restore from snapshots).")
def cmd_health(fix: bool):
    """
    Diagnostic check of CW state: pairing, DB integrity, snapshots.

    Without --fix, reports only. With --fix, attempts auto-repair.

    \b
    Checks:
      A) iTerm windows — paired? title-based priority?
      B) DB integrity — empty windows, stale flags, inconsistencies
      C) Snapshot health — windows with 0 tabs but snapshots available
    """
    response = _daemon_required("health", {"fix": fix})
    if not response.get("ok"):
        click.echo(f"Error: {response.get('error')}", err=True)
        sys.exit(1)

    data = response["data"]
    issues = data.get("issues", [])
    repairs = data.get("repairs", [])
    summary = data.get("summary", {})

    # Print summary header
    total = summary.get("total_issues", 0)
    fixed = summary.get("fixed", 0)
    if total == 0:
        click.echo(click.style("✓ All healthy", fg="green", bold=True))
        click.echo(f"  {summary.get('iterm_windows', 0)} iTerm window(s), "
                    f"{summary.get('db_contexts', 0)} context(s), "
                    f"{summary.get('db_windows', 0)} window(s)")
        return

    click.echo(click.style(f"Found {total} issue(s)", fg="yellow", bold=True))
    if fix and fixed:
        click.echo(click.style(f"  Fixed {fixed} issue(s)", fg="green"))
    click.echo()

    # Group by severity
    for severity in ("ERROR", "WARNING", "HIGH", "MEDIUM", "LOW", "INFO"):
        severity_issues = [i for i in issues if i.get("severity") == severity]
        if not severity_issues:
            continue

        if severity == "ERROR":
            icon = click.style("✗", fg="red", bold=True)
        elif severity in ("WARNING", "HIGH"):
            icon = click.style("⚠", fg="yellow", bold=True)
        else:
            icon = click.style("·", fg="blue")

        for issue in severity_issues:
            msg = issue.get("message", "")
            click.echo(f"  {icon} [{severity}] {msg}")

    # Print repairs if any
    if repairs:
        click.echo()
        click.echo(click.style("Repairs:", bold=True))
        for repair in repairs:
            click.echo(f"  ✓ {repair}")

    if not fix and total > 0:
        click.echo()
        click.echo("Run `cw health --fix` to attempt auto-repair.")


# ─── cw menu ──────────────────────────────────────────────────────

_MENU_PID_FILE = CW_HOME / "menubar.pid"
_MENU_APP_PATH = Path(__file__).parent.parent.parent / "CW Menu.app"


@main.group("menu")
def cmd_menu():
    """CW Menu Bar — system tray status app.

    \b
    Examples:
      cw menu show       Start the menu bar app
      cw menu hide       Stop the menu bar app
      cw menu status     Check if running
    """
    pass


@cmd_menu.command("show")
def cmd_menu_show():
    """Start the CW menu bar app (runs in background)."""
    import subprocess as _sp

    # Check if already running
    if _MENU_PID_FILE.exists():
        try:
            pid = int(_MENU_PID_FILE.read_text().strip())
            import os
            os.kill(pid, 0)  # check if alive
            click.echo("CW Menu is already running.")
            return
        except (ValueError, OSError):
            _MENU_PID_FILE.unlink(missing_ok=True)

    # Launch in background
    import os
    proc = _sp.Popen(
        [str(_MENU_APP_PATH / "Contents" / "MacOS" / "CW Menu")] if _MENU_APP_PATH.exists() else [sys.executable, "-m", "cw.menubar"],
        stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
        start_new_session=True,
    )
    _MENU_PID_FILE.write_text(str(proc.pid))
    click.echo(f"✓ CW Menu started (PID {proc.pid})")


@cmd_menu.command("hide")
def cmd_menu_hide():
    """Stop the CW menu bar app."""
    import os
    import signal

    if not _MENU_PID_FILE.exists():
        click.echo("CW Menu is not running.")
        return

    try:
        pid = int(_MENU_PID_FILE.read_text().strip())
        os.kill(pid, signal.SIGTERM)
        click.echo(f"✓ CW Menu stopped (PID {pid})")
    except (ValueError, OSError) as e:
        click.echo(f"CW Menu process not found: {e}")
    finally:
        _MENU_PID_FILE.unlink(missing_ok=True)


@cmd_menu.command("status")
def cmd_menu_status():
    """Check if the CW menu bar app is running."""
    import os

    if not _MENU_PID_FILE.exists():
        click.echo("CW Menu is not running.")
        return

    try:
        pid = int(_MENU_PID_FILE.read_text().strip())
        os.kill(pid, 0)
        click.echo(f"✓ CW Menu is running (PID {pid})")
    except (ValueError, OSError):
        _MENU_PID_FILE.unlink(missing_ok=True)
        click.echo("CW Menu is not running (stale PID file removed).")


@cmd_menu.command("restart")
def cmd_menu_restart():
    """Restart the CW menu bar app."""
    import os
    import signal
    import subprocess as _sp
    import time

    # Stop if running
    if _MENU_PID_FILE.exists():
        try:
            pid = int(_MENU_PID_FILE.read_text().strip())
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
        except (ValueError, OSError):
            pass
        _MENU_PID_FILE.unlink(missing_ok=True)

    # Start
    proc = _sp.Popen(
        [str(_MENU_APP_PATH / "Contents" / "MacOS" / "CW Menu")] if _MENU_APP_PATH.exists() else [sys.executable, "-m", "cw.menubar"],
        stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
        start_new_session=True,
    )
    _MENU_PID_FILE.write_text(str(proc.pid))
    click.echo(f"✓ CW Menu restarted (PID {proc.pid})")


# ─── Helpers ───────────────────────────────────────────────────────

def _format_timestamp(iso_timestamp: str) -> str:
    """
    Format an ISO timestamp for human-friendly display.

    Shows time if today, date otherwise.

    @param iso_timestamp: ISO-8601 timestamp string.
    @returns: Formatted string like "18:14" or "Oct 06".
    """
    if not iso_timestamp:
        return "—"
    try:
        parsed_timestamp = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
        now = datetime.now(parsed_timestamp.tzinfo)
        if parsed_timestamp.date() == now.date():
            return parsed_timestamp.strftime("%H:%M:%S")
        return parsed_timestamp.strftime("%b %d %H:%M:%S")
    except (ValueError, TypeError):
        return iso_timestamp[:16]


if __name__ == "__main__":
    main()
