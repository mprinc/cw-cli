"""
CW Menu Bar — system tray status app for Contextual-Walker.

Shows context/window health, allows quick navigation,
and displays notifications for problems.

Run with: python -m cw.menubar
"""

import json
import socket
import threading
import subprocess
from pathlib import Path

import rumps

from cw.constants import (
    CW_HOME, DB_PATH, SOCKET_PATH, SOCKET_BUFFER_SIZE,
)

# ─── Assets ───────────────────────────────────────────────────────

ASSETS_DIR = Path(__file__).parent.parent.parent / "assets"
ICON_PATH = str(ASSETS_DIR / "cw_menubar.png")
LOGO_COLOR_PATH = str(ASSETS_DIR / "cw_logo_color.png")

# ─── Status icons (emoji for menu items) ──────────────────────────

ICON_OK = "✅"
ICON_WARN = "⚠️"
ICON_ERROR = "🛑"
ICON_OPEN = "●"
ICON_CLOSED = "○"
ICON_PARTIAL = "◐"
ICON_UNPAIRED = "❓"


# ─── Daemon communication ────────────────────────────────────────

def _send_to_daemon(command: str, args: dict | None = None) -> dict | None:
    """Send a command to CW daemon and return response."""
    if not SOCKET_PATH.exists():
        return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(str(SOCKET_PATH))
        request = json.dumps({"cmd": command, "args": args or {}}).encode()
        s.sendall(request)
        data = b""
        while True:
            chunk = s.recv(SOCKET_BUFFER_SIZE)
            if not chunk:
                break
            data += chunk
        s.close()
        return json.loads(data.decode())
    except Exception:
        return None


def _notify(title: str, message: str, sound: str = "default", action: str = "cw health"):
    """Show a macOS notification. Custom icon requires py2app build (TODO)."""
    try:
        rumps.notification(
            title, "", message,
            sound=sound,
            action_button="Прикажи",
            data={"action": action},
        )
    except Exception:
        pass


# ─── Menu Bar App ─────────────────────────────────────────────────

class CWMenuBarApp(rumps.App):
    """CW system tray application."""

    def __init__(self):
        icon = ICON_PATH if Path(ICON_PATH).exists() else None
        super().__init__(
            "CW",
            icon=icon,
            template=True,
        )
        # Hide title text when icon is loaded (show only icon)
        if icon:
            self.title = None

        # Notification preferences (persisted in config.json)
        self._load_notification_prefs()


        # Previous state for change detection
        self._prev_issues = set()
        self._prev_windows = {}  # "Context/Window" -> is_open

        # Build initial menu
        self._build_menu()

        # Start background refresh
        self._timer = rumps.Timer(self._refresh, 10)
        self._timer.start()

    def _load_notification_prefs(self):
        """Load notification preferences from config.json."""
        from cw.constants import CONFIG_PATH
        self._notify_open = True
        self._notify_close = True
        self._notify_problem = True
        self._notify_resolved = True
        try:
            if CONFIG_PATH.exists():
                config = json.loads(CONFIG_PATH.read_text())
                prefs = config.get("menu_notifications", {})
                self._notify_open = prefs.get("open", True)
                self._notify_close = prefs.get("close", True)
                self._notify_problem = prefs.get("problem", True)
                self._notify_resolved = prefs.get("resolved", True)
        except Exception:
            pass

    def _save_notification_prefs(self):
        """Save notification preferences to config.json."""
        from cw.constants import CONFIG_PATH
        try:
            config = {}
            if CONFIG_PATH.exists():
                config = json.loads(CONFIG_PATH.read_text())
            config["menu_notifications"] = {
                "open": self._notify_open,
                "close": self._notify_close,
                "problem": self._notify_problem,
                "resolved": self._notify_resolved,
            }
            CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False))
        except Exception:
            pass

    def _make_header(self):
        """Create header menu item with CW logo."""
        header = rumps.MenuItem("CW — Contextual Walker", callback=None)
        logo = Path(LOGO_COLOR_PATH)
        if logo.exists():
            header.set_icon(str(logo), dimensions=(32, 32), template=False)
        return header

    def _build_menu(self):
        """Build the menu structure."""
        self.menu.clear()

        # Header
        self.menu.add(self._make_header())
        self.menu.add(rumps.separator)

        # Windows section
        self.menu.add(rumps.MenuItem("⟳ Учитавање...", callback=None))
        self.menu.add(rumps.separator)

        # Notifications section
        notif_header = rumps.MenuItem("🔔 Обавјештења")

        self._chk_open = rumps.MenuItem(
            "Отвара се прозор", callback=self._toggle_notify_open)
        self._chk_open.state = self._notify_open

        self._chk_close = rumps.MenuItem(
            "Затвара се прозор", callback=self._toggle_notify_close)
        self._chk_close.state = self._notify_close

        self._chk_problem = rumps.MenuItem(
            "Појавио се проблем", callback=self._toggle_notify_problem)
        self._chk_problem.state = self._notify_problem

        self._chk_resolved = rumps.MenuItem(
            "Ријешио се проблем", callback=self._toggle_notify_resolved)
        self._chk_resolved.state = self._notify_resolved

        notif_header.add(self._chk_open)
        notif_header.add(self._chk_close)
        notif_header.add(self._chk_problem)
        notif_header.add(self._chk_resolved)
        self.menu.add(notif_header)

        self.menu.add(rumps.separator)

        # Actions
        self.menu.add(rumps.MenuItem("🏥 Health Check", callback=self._run_health))
        self.menu.add(rumps.MenuItem("🔄 Refresh", callback=self._manual_refresh))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Угаси CW Menu", callback=self._quit))

    # ─── Notification toggles ────────────────────────────────────

    def _toggle_notify_open(self, sender):
        self._notify_open = not self._notify_open
        sender.state = self._notify_open
        self._save_notification_prefs()

    def _toggle_notify_close(self, sender):
        self._notify_close = not self._notify_close
        sender.state = self._notify_close
        self._save_notification_prefs()

    def _toggle_notify_problem(self, sender):
        self._notify_problem = not self._notify_problem
        sender.state = self._notify_problem
        self._save_notification_prefs()

    def _toggle_notify_resolved(self, sender):
        self._notify_resolved = not self._notify_resolved
        sender.state = self._notify_resolved
        self._save_notification_prefs()

    # ─── Focus window action ────────────────────────────────────

    def _focus_window(self, sender):
        """Focus an open iTerm window."""
        target = getattr(sender, "representedObject", None) or sender.title
        if "/" in target:
            _send_to_daemon("focus", {"name": target})

    def _open_window(self, sender):
        """Open a closed window."""
        target = getattr(sender, "representedObject", None) or sender.title
        if "/" in target:
            _send_to_daemon("open", {"name": target})

    def _toggle_hotkey(self, _):
        """Toggle Hotkey Window visibility via keyboard shortcut simulation."""
        subprocess.Popen(
            ["osascript", "-e", '''
                tell application "iTerm"
                    activate
                    tell application "System Events"
                        keystroke "c" using {command down, shift down}
                    end tell
                end tell
            '''],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    # ─── Refresh ─────────────────────────────────────────────────

    def _manual_refresh(self, _=None):
        self._refresh(None)

    def _refresh(self, _):
        """Refresh menu with current state from daemon."""
        # Get context list
        list_resp = _send_to_daemon("list")
        health_resp = _send_to_daemon("health", {"fix": False})

        if not list_resp or not list_resp.get("ok"):
            self._update_menu_offline()
            return

        contexts = list_resp["data"].get("contexts", [])
        issues = []
        if health_resp and health_resp.get("ok"):
            issues = health_resp["data"].get("issues", [])

        self._update_menu(contexts, issues)
        self._check_notifications(contexts, issues)

    def _update_menu_offline(self):
        """Show offline status."""
        self.menu.clear()
        self.menu.add(self._make_header())
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("⚠️ Daemon не ради", callback=None))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Угаси CW Menu", callback=self._quit))
        self.title = None

    def _update_menu(self, contexts: list[dict], issues: list[dict]):
        """Update menu with current context/window state."""
        self.menu.clear()
        self.menu.add(self._make_header())
        self.menu.add(rumps.separator)

        # Count issues by severity
        errors = [i for i in issues if i["severity"] == "ERROR"]
        warnings = [i for i in issues if i["severity"] in ("WARNING", "HIGH")]

        if errors:
            self.title = None  # rumps template icon handles coloring
        elif warnings:
            self.title = None
        else:
            self.title = None

        # Status summary
        status_icon = ICON_ERROR if errors else (ICON_WARN if warnings else ICON_OK)
        summary = f"{status_icon} {len(errors)} грешака, {len(warnings)} упозорења"
        self.menu.add(rumps.MenuItem(summary, callback=None))

        # ── Problems section (if any) ──
        if errors or warnings:
            problems_header = rumps.MenuItem(f"⚡ Проблеми ({len(errors) + len(warnings)})")
            for issue in errors:
                problems_header.add(rumps.MenuItem(f"  {ICON_ERROR} {issue['message']}", callback=None))
            for issue in warnings:
                problems_header.add(rumps.MenuItem(f"  {ICON_WARN} {issue['message']}", callback=None))
            self.menu.add(problems_header)

        self.menu.add(rumps.separator)

        # ── Windows section ──
        windows_header = rumps.MenuItem("🪟 Прозори")

        # Sort by name, split into open (OPEN/PARTIAL) and closed
        sorted_contexts = sorted(contexts, key=lambda c: c["name"].lower())
        open_contexts = [c for c in sorted_contexts if c["status"] in ("OPEN", "PARTIAL")]
        closed_contexts = [c for c in sorted_contexts if c["status"] == "CLOSED"]

        for ctx in open_contexts:
            status = ctx["status"]
            icon = {"OPEN": ICON_OPEN, "PARTIAL": ICON_PARTIAL, "CLOSED": ICON_CLOSED}.get(status, "?")
            ctx_item = rumps.MenuItem(
                f"{icon} {ctx['name']}  ({ctx['open_windows']}/{ctx['total_windows']})",
                callback=None,
            )

            # Get windows for this context
            win_resp = _send_to_daemon("windows_live", {"context_name": ctx["name"]})
            if win_resp and win_resp.get("ok"):
                for win in win_resp["data"].get("windows", []):
                    win_icon = ICON_OPEN if win["is_open"] else ICON_CLOSED
                    # Check if this window has issues and collect them
                    win_issues = [
                        i for i in issues
                        if win["name"] in i.get("message", "")
                        and ctx["name"] in i.get("message", "")
                    ]
                    win_errors = [i for i in win_issues if i["severity"] == "ERROR"]
                    win_warns = [i for i in win_issues if i["severity"] in ("WARNING", "HIGH")]
                    if win_errors:
                        win_icon = ICON_ERROR
                    elif win_warns:
                        win_icon = ICON_WARN

                    win_label = f"  {win_icon} {win['name']}"
                    if win_issues:
                        # Window with issues — show as submenu with details
                        win_item = rumps.MenuItem(win_label, callback=None)
                        if win["is_open"]:
                            action_item = rumps.MenuItem("▶ Фокусирај", callback=self._focus_window)
                        else:
                            action_item = rumps.MenuItem("▶ Отвори", callback=self._open_window)
                        action_item.representedObject = f"{ctx['name']}/{win['name']}"
                        win_item.add(action_item)
                        for wi in win_issues:
                            sev_icon = ICON_ERROR if wi["severity"] == "ERROR" else ICON_WARN
                            # Extract just the problem description
                            msg = wi["message"]
                            # Remove redundant context/window name from message
                            msg = msg.replace(f'"{win["name"]}"', "").replace(f'"{ctx["name"]}"', "").strip()
                            msg = msg.replace(" in  ", "").replace("Window  ", "").strip()
                            win_item.add(rumps.MenuItem(f"    {sev_icon} {msg}", callback=None))
                    else:
                        win_item = rumps.MenuItem(win_label,
                            callback=self._focus_window if win["is_open"] else self._open_window)
                    win_item.representedObject = f"{ctx['name']}/{win['name']}"
                    ctx_item.add(win_item)

            windows_header.add(ctx_item)

        # Hotkey Window at bottom of open section
        hotkey_resp = _send_to_daemon("_complete_iterm_titles", {"filter": "all"})
        if hotkey_resp and hotkey_resp.get("ok"):
            # Check if hotkey window exists by looking for it in health issues
            # Simpler: just check all iTerm windows for Hotkey profile
            pass  # We'll add it via a dedicated check below

        # Find Hotkey Window via daemon
        try:
            import socket as _sock
            s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
            s.settimeout(3)
            s.connect(str(SOCKET_PATH))
            s.sendall(json.dumps({"cmd": "_check_hotkey_window", "args": {}}).encode())
            data = b""
            while True:
                chunk = s.recv(SOCKET_BUFFER_SIZE)
                if not chunk:
                    break
                data += chunk
            s.close()
            hk_resp = json.loads(data.decode())
            if hk_resp.get("ok") and hk_resp["data"].get("exists"):
                windows_header.add(rumps.separator)
                hk_item = rumps.MenuItem("⌨️ Hotkey (⌘⇧C)", callback=self._toggle_hotkey)
                windows_header.add(hk_item)
        except Exception:
            pass

        if open_contexts and closed_contexts:
            windows_header.add(rumps.separator)

        for ctx in closed_contexts:
            status = ctx["status"]
            icon = {"OPEN": ICON_OPEN, "PARTIAL": ICON_PARTIAL, "CLOSED": ICON_CLOSED}.get(status, "?")
            ctx_item = rumps.MenuItem(
                f"{icon} {ctx['name']}  ({ctx['open_windows']}/{ctx['total_windows']})",
                callback=None,
            )

            win_resp = _send_to_daemon("windows_live", {"context_name": ctx["name"]})
            if win_resp and win_resp.get("ok"):
                for win in win_resp["data"].get("windows", []):
                    win_icon = ICON_OPEN if win["is_open"] else ICON_CLOSED
                    win_issues = [
                        i for i in issues
                        if win["name"] in i.get("message", "")
                        and ctx["name"] in i.get("message", "")
                    ]
                    win_errors = [i for i in win_issues if i["severity"] == "ERROR"]
                    win_warns = [i for i in win_issues if i["severity"] in ("WARNING", "HIGH")]
                    if win_errors:
                        win_icon = ICON_ERROR
                    elif win_warns:
                        win_icon = ICON_WARN

                    win_label = f"  {win_icon} {win['name']}"
                    if win_issues:
                        win_item = rumps.MenuItem(win_label, callback=None)
                        action_item = rumps.MenuItem("▶ Отвори", callback=self._open_window)
                        action_item.representedObject = f"{ctx['name']}/{win['name']}"
                        win_item.add(action_item)
                        for wi in win_issues:
                            sev_icon = ICON_ERROR if wi["severity"] == "ERROR" else ICON_WARN
                            msg = wi["message"].replace(f'"{win["name"]}"', "").replace(f'"{ctx["name"]}"', "").strip()
                            msg = msg.replace(" in  ", "").replace("Window  ", "").strip()
                            win_item.add(rumps.MenuItem(f"    {sev_icon} {msg}", callback=None))
                    else:
                        win_item = rumps.MenuItem(win_label, callback=self._open_window)
                        win_item.representedObject = f"{ctx['name']}/{win['name']}"
                    ctx_item.add(win_item)

            windows_header.add(ctx_item)

        self.menu.add(windows_header)

        # ── Unpaired windows ──
        unpaired = [i for i in issues
                    if "Unpaired" in i.get("message", "")
                    and "hotkey" not in i.get("message", "").lower()]
        if unpaired:
            self.menu.add(rumps.separator)
            unpaired_header = rumps.MenuItem(f"{ICON_UNPAIRED} Неупарени ({len(unpaired)})")
            for u in unpaired:
                unpaired_header.add(rumps.MenuItem(f"  {u['message']}", callback=None))
            self.menu.add(unpaired_header)

        # ── Notifications section ──
        self.menu.add(rumps.separator)
        notif_header = rumps.MenuItem("🔔 Обавјештења")

        self._chk_open = rumps.MenuItem(
            "Отвара се прозор", callback=self._toggle_notify_open)
        self._chk_open.state = self._notify_open
        notif_header.add(self._chk_open)

        self._chk_close = rumps.MenuItem(
            "Затвара се прозор", callback=self._toggle_notify_close)
        self._chk_close.state = self._notify_close
        notif_header.add(self._chk_close)

        self._chk_problem = rumps.MenuItem(
            "Појавио се проблем", callback=self._toggle_notify_problem)
        self._chk_problem.state = self._notify_problem
        notif_header.add(self._chk_problem)

        self._chk_resolved = rumps.MenuItem(
            "Ријешио се проблем", callback=self._toggle_notify_resolved)
        self._chk_resolved.state = self._notify_resolved
        notif_header.add(self._chk_resolved)

        self.menu.add(notif_header)

        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("🏥 Health Check", callback=self._run_health))
        self.menu.add(rumps.MenuItem("🔄 Освјежи", callback=self._manual_refresh))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Угаси CW Menu", callback=self._quit))

    # ─── Notifications ───────────────────────────────────────────

    def _check_notifications(self, contexts: list[dict], issues: list[dict]):
        """Send macOS notifications for state changes."""
        current_issues = {i["message"] for i in issues}

        # New problems
        if self._notify_problem:
            new_problems = current_issues - self._prev_issues
            for p in new_problems:
                if any(sev in str(issues) for sev in ("ERROR", "HIGH")):
                    _notify("CW Проблем", p[:100], "Basso")

        # Resolved problems
        if self._notify_resolved:
            resolved = self._prev_issues - current_issues
            for r in resolved:
                _notify("CW Ријешено", r[:100], "Glass")

        # Window open/close changes (per window, not just context)
        current_windows: dict[str, bool] = {}  # "Context/Window" -> is_open
        for ctx in contexts:
            win_resp = _send_to_daemon("windows_live", {"context_name": ctx["name"]})
            if win_resp and win_resp.get("ok"):
                for win in win_resp["data"].get("windows", []):
                    key = f"{ctx['name']}/{win['name']}"
                    current_windows[key] = win["is_open"]

        for key, is_open in current_windows.items():
            prev_open = self._prev_windows.get(key)
            if prev_open is not None and prev_open != is_open:
                if is_open and self._notify_open:
                    _notify("CW", f"Отворен: {key}", "default")
                elif not is_open and self._notify_close:
                    _notify("CW", f"Затворен: {key}", "default")

        self._prev_issues = current_issues
        self._prev_windows = current_windows

    # ─── Health check ────────────────────────────────────────────

    def _run_health(self, _):
        """Run health check with fix."""
        resp = _send_to_daemon("health", {"fix": True})
        if resp and resp.get("ok"):
            data = resp["data"]
            issues = data.get("issues", [])
            repairs = data.get("repairs", [])
            n_issues = len(issues)
            n_fixed = len(repairs)

            # Build detailed message
            lines = []
            if n_fixed:
                lines.append(f"Поправљено: {n_fixed}")
            if n_issues:
                lines.append(f"Преосталих: {n_issues}")
                for i in issues[:3]:
                    lines.append(f"  • {i['message'][:60]}")
                if n_issues > 3:
                    lines.append(f"  ... и још {n_issues - 3}")

            msg = "\n".join(lines) if lines else "Све у реду!"
            _notify("CW Health", msg)
            self._refresh(None)
        else:
            _notify("CW Health", "Грешка при провјери здравља", "Basso")

    @rumps.notifications
    def _on_notification_click(self, info):
        """Handle click on notification 'Show' button."""
        data = info.get("data") if isinstance(info, dict) else {}
        if not data:
            return
        action = data.get("action", "cw health")
        # Open iTerm and run the command
        subprocess.Popen([
            "osascript", "-e",
            f'tell application "iTerm" to tell current window to '
            f'create tab with default profile command "{action}"',
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _quit(self, _):
        rumps.quit_application()


def main():
    """Entry point for CW menu bar app."""
    CWMenuBarApp().run()


if __name__ == "__main__":
    main()
