"""The menu bar controller: `kinora menubar` (macOS, needs the optional `rumps` package: pip install 'kinora-cams[menubar]').

It talks to launchd (through kinora.service) and to the running server's own local API. It never starts a server.
Polling is read-only and never logs in to a camera. The complete list of requests is ALLOWED_REQUESTS:
  GET /api/status          local diagnostics (answered without contacting a camera)
  GET /api/setup/devices   the Other devices settings, read only
  PUT /api/setup/sharing   the Other devices switch, sent only when the owner clicks it
`launchctl print` is local to launchd. tests/test_menubar.py checks that nothing else is ever requested.
rumps is imported only when the app is built, so this module imports on Linux and in the tests.
"""
import json
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit

from kinora import service

STATES = ("running", "stopped", "starting", "error")
POLL_S = 5
TIMEOUT_S = 2
ALLOWED_REQUESTS = (("GET", "/api/status"), ("GET", "/api/setup/devices"), ("PUT", "/api/setup/sharing"))
ICON = Path(__file__).resolve().parent / "assets" / "menubar.png"
_DOTS = {"running": "●", "starting": "◐", "stopped": "○", "error": "!"}


# ---- pure pieces (no rumps, no network unless a fake opener is passed) ----------------------------
def map_state(launchd_status, api_ok, api_blocked=False):
    """The dot for the menu. running: launchd runs the server and /api/status answers. starting: launchd runs it but
    the API does not answer yet. error: launchd is waiting out a crash, or the last exit was non-zero while stopped.
    stopped: not installed, or stopped cleanly. api_blocked (a camera locked out) is reserved and changes nothing:
    a camera lockout is not a server error."""
    st = launchd_status or {}
    state = st.get("state")
    if not st.get("installed") or state in (None, "not-installed"):
        return "stopped"
    if state == "running":
        return "running" if api_ok else "starting"
    if state == "waiting":
        return "error"
    return "error" if _crashed(st.get("last_exit")) else "stopped"


def _crashed(last_exit):
    try:
        return int(str(last_exit).strip()) != 0
    except (TypeError, ValueError):   # "(never exited)" and the like
        return False


def title_for(state):
    return _DOTS[state]


def menu_model(state, sharing_on, login_item_installed):
    """[(label, action_id, enabled)] in menu order. Enabled rules follow what the server and launchd can do now."""
    active = state != "stopped"
    running = state == "running"
    return [
        ("Open Kinora", "open", running),
        ("Start", "start", state in ("stopped", "error")),
        ("Stop", "stop", active),
        ("Restart", "restart", active),
        ("Show logs", "logs", True),
        (f"Other devices: {'on' if sharing_on else 'off'}", "sharing", running),
        (f"Launch at login: {'on' if login_item_installed else 'off'}", "login_item", True),
        ("Quit menu bar", "quit", True),
    ]


def _request(method, path, port, opener=None, body=None):
    """One local request. Only ALLOWED_REQUESTS are sent. opener(request, timeout=...) defaults to urllib."""
    if (method, path) not in ALLOWED_REQUESTS:
        raise ValueError(f"menu bar app may not request {method} {path}")
    origin = f"http://127.0.0.1:{port}"
    data = headers = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Origin": origin}
    req = urllib.request.Request(origin + path, data=data, method=method, headers=headers or {})
    opener = urllib.request.urlopen if opener is None else opener
    with opener(req, timeout=TIMEOUT_S) as r:
        return r.status, r.read()


def fetch_status(port, opener=None):
    """(ok, data): ok when /api/status answered 200 with a JSON object. Never raises."""
    try:
        code, body = _request("GET", "/api/status", port, opener)
        data = json.loads(body)
    except Exception:   # refused, timeout, HTTP error, bad JSON: all "not answering"
        return False, None
    if code != 200 or not isinstance(data, dict):
        return False, None
    return True, data


def read_sharing(port, opener=None):
    """The Other devices switch (True/False), or None when it cannot be read. Never raises."""
    try:
        code, body = _request("GET", "/api/setup/devices", port, opener)
        data = json.loads(body)
    except Exception:
        return None
    if code != 200 or not isinstance(data, dict) or not isinstance(data.get("sharing"), bool):
        return None
    return data["sharing"]


def set_sharing(enabled, port, opener=None):
    """PUT the Other devices switch. ServiceError with the server's first line of text when it refuses."""
    try:
        _request("PUT", "/api/setup/sharing", port, opener, body={"enabled": bool(enabled)})
    except urllib.error.HTTPError as e:
        text = _first_line(e.read())
        e.close()
        raise service.ServiceError(f"Other devices was not changed: {text or f'Kinora answered {e.code}'}") from None
    except Exception:
        raise service.ServiceError("Other devices was not changed: Kinora did not answer") from None


def _first_line(raw):
    text = (raw or b"").decode("utf-8", errors="replace")
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def login_item_installed(home=None):
    return service.plist_path(service.MENUBAR_LABEL, home).exists()


def set_login_item(enabled, home=None):
    """Launch at login = the menu bar LaunchAgent's plist exists. Only the plist is written or removed: the running menu
    bar is not restarted, so turning it on or off never quits the app that is showing the menu."""
    path = service.plist_path(service.MENUBAR_LABEL, home)
    if enabled:
        service.write_plist(path, service.menubar_plist(service.menubar_program_args([sys.executable]), home))
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass


class Controller:
    """What the menu does, without rumps. The snapshot is what the menu shows; act() runs one menu action and raises
    ServiceError with the text for the owner. launchctl, opener, browser and run are injectable (tests)."""

    def __init__(self, launchctl=None, opener=None, browser=webbrowser.open, run=subprocess.run, home=None):
        self.launchctl = service.Launchctl() if launchctl is None else launchctl
        self.opener = opener
        self.browser = browser
        self.run = run
        self.home = home

    def _url(self):
        from kinora import instance   # lazy: the port comes from the lock file of the running server, else the config
        return instance.running_url()

    def snapshot(self):
        url = self._url()
        port = urlsplit(url).port
        ok, _ = fetch_status(port, self.opener)
        sharing = read_sharing(port, self.opener) if ok else None
        try:
            launchd = self.launchctl.status()
        except service.ServiceError:
            launchd = {"installed": False}
        return {"state": map_state(launchd, ok), "sharing": bool(sharing),
                "login_item": login_item_installed(self.home), "url": url, "port": port}

    def act(self, action):
        url = self._url()
        if action == "open":
            self.browser(url)
        elif action == "start":
            self.launchctl.start()
        elif action == "stop":
            self.launchctl.stop()
        elif action == "restart":
            self.launchctl.restart()
        elif action == "logs":
            path = service.log_path()
            if not path.exists():
                raise service.ServiceError(f"no log yet: {path}")
            self.run(["open", str(path)], check=False)
        elif action == "sharing":
            port = urlsplit(url).port
            now = read_sharing(port, self.opener)
            if now is None:
                raise service.ServiceError("Other devices was not changed: Kinora did not answer")
            set_sharing(not now, port, self.opener)
        elif action == "login_item":
            set_login_item(not login_item_installed(self.home), self.home)
        else:
            raise ValueError(f"unknown menu action {action!r}")


# ---- the app (rumps) ------------------------------------------------------------------------------
def _import_rumps(importer=None):
    """The rumps module, or ServiceError with the install hint. importer is injectable for the tests."""
    try:
        if importer is None:
            import importlib
            return importlib.import_module("rumps")
        return importer()
    except ImportError:
        raise service.ServiceError(service.MENUBAR_MISSING) from None


def _accessory_policy():
    """No Dock icon: a menu bar only app. Best effort (AppKit comes with PyObjC, which rumps installs)."""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
    except Exception:
        pass


def _menu_class(rumps):
    class KinoraMenu(rumps.App):
        def __init__(self, ctl):
            super().__init__("Kinora", icon=str(ICON) if ICON.exists() else None, template=True, quit_button=None)
            self._ctl = ctl
            self._lock = threading.Lock()
            self._latest = None
            self._polling = False
            self._errors = []
            self._items = {}
            self.title = title_for("stopped")
            for label, action, _enabled in menu_model("stopped", False, False):
                item = rumps.MenuItem(label, callback=self._callback(action))
                self._items[action] = item
                self.menu.add(item)
            self._poll_timer = rumps.Timer(self._tick, POLL_S)
            self._poll_timer.start()
            self._tick()

        def _callback(self, action):
            return lambda _sender: self._run_action(action)

        def _tick(self, _sender=None):
            """Main thread, every POLL_S: show the latest snapshot and start the next poll in the background."""
            self._flush_errors()
            with self._lock:
                snap = self._latest
                start = not self._polling
                self._polling = True
            if start:
                threading.Thread(target=self._poll, daemon=True).start()
            if snap is not None:
                self._apply(snap)

        def _poll(self):
            try:
                snap = self._ctl.snapshot()
            finally:
                with self._lock:
                    self._polling = False
            with self._lock:
                self._latest = snap

        def _apply(self, snap):
            self.title = title_for(snap["state"])
            for label, action, enabled in menu_model(snap["state"], snap["sharing"], snap["login_item"]):
                item = self._items[action]
                item.title = label
                item.set_callback(self._callback(action) if enabled else None)

        def _run_action(self, action):
            if action == "quit":
                rumps.quit_application()
                return
            threading.Thread(target=self._do, args=(action,), daemon=True).start()

        def _do(self, action):
            try:
                self._ctl.act(action)
            except service.ServiceError as e:
                with self._lock:
                    self._errors.append(str(e))
            except Exception as e:   # never let a menu action kill the app
                with self._lock:
                    self._errors.append(f"{action} failed: {type(e).__name__}")

        def _flush_errors(self):
            with self._lock:
                msgs, self._errors = self._errors, []
            for msg in msgs:
                rumps.notification("Kinora", "", msg)

    return KinoraMenu


def run():
    """`kinora menubar`: runs the menu bar app until Quit. Returns 0. ServiceError is raised for the CLI to print."""
    if sys.platform != "darwin":
        raise service.ServiceError("the menu bar app is only available on macOS")
    rumps = _import_rumps()
    _accessory_policy()
    _menu_class(rumps)(Controller()).run()
    return 0
