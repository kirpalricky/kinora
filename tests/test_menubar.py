"""kinora.menubar (the menu bar controller) and the menu bar LaunchAgent: offline. No camera, no real launchd, no rumps.
Every HTTP request goes to a fake opener; every launchctl call goes to a fake runner.
Run: .venv/bin/python -m unittest tests.test_menubar   (from the repo root)
"""
import io
import os
import plistlib
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kinora import cli, menubar, service  # noqa: E402

UID = 501
PY = "/Users/example/venv/bin/python"
SERVER_ARGS = [PY, "-m", "kinora.cli", "--no-browser", "--port", "8099", "--home", "/Users/example/Kinora data"]


def _text(state):
    return f"gui/501/x = {{\n\tstate = {state}\n\tpid = 4242\n\tlast exit code = 0\n}}\n"


class Resp:
    def __init__(self, body=b"{}", status=200):
        self.status, self._body = status, body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Opener:
    """Records every request. reply: a Resp, an exception to raise, or a function(request) returning either."""

    def __init__(self, reply=None):
        self.reply = Resp() if reply is None else reply
        self.requests = []
        self.timeouts = []

    def __call__(self, req, timeout=None):
        self.requests.append((req.get_method(), urlsplit(req.full_url).path, req.full_url, req.data))
        self.timeouts.append(timeout)
        reply = self.reply(req) if callable(self.reply) else self.reply
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def pairs(self):
        return [(m, p) for m, p, _, _ in self.requests]


class FakeCtl:
    """Stand-in for service.Launchctl for the Controller: records the lifecycle calls."""

    def __init__(self, launchd=None):
        self.launchd = {"installed": True, "state": "running", "pid": 1, "last_exit": "0"} if launchd is None else launchd
        self.calls = []

    def status(self):
        self.calls.append("status")
        return dict(self.launchd)

    def start(self):
        self.calls.append("start")

    def stop(self):
        self.calls.append("stop")

    def restart(self):
        self.calls.append("restart")


class AgentRunner:
    """A launchctl fake that keeps a set of loaded labels (one per agent), so two agents can be tested together."""

    def __init__(self, loaded=()):
        self.loaded = set(loaded)
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        sub = argv[1]
        if sub == "bootstrap":
            self.loaded.add(Path(argv[-1]).stem)
            return subprocess.CompletedProcess(argv, 0, "", "")
        label = argv[-1].split("/")[-1]
        if sub == "bootout":
            self.loaded.discard(label)
            return subprocess.CompletedProcess(argv, 0, "", "")
        if sub == "print":
            if label in self.loaded:
                return subprocess.CompletedProcess(argv, 0, _text("running"), "")
            return subprocess.CompletedProcess(argv, 113, "", "Could not find service")
        raise AssertionError(f"unexpected launchctl call {argv}")

    def bootouts(self):
        return [c[-1].split("/")[-1] for c in self.calls if c[1] == "bootout"]


class StateMap(unittest.TestCase):
    def test_table(self):
        cases = [
            ({"installed": False, "state": "not-installed"}, True, "stopped"),
            ({"installed": False, "state": "not-installed"}, False, "stopped"),
            ({"installed": True, "state": "running"}, True, "running"),
            ({"installed": True, "state": "running"}, False, "starting"),
            ({"installed": True, "state": "running"}, None, "starting"),
            ({"installed": True, "state": "waiting", "last_exit": "1"}, False, "error"),
            ({"installed": True, "state": "stopped", "last_exit": "0"}, False, "stopped"),
            ({"installed": True, "state": "stopped", "last_exit": "1"}, False, "error"),
            ({"installed": True, "state": "stopped", "last_exit": "-9"}, False, "error"),
            ({"installed": True, "state": "stopped", "last_exit": "(never exited)"}, False, "stopped"),
            ({"installed": True, "state": "stopped", "last_exit": None}, False, "stopped"),
            (None, None, "stopped"),
        ]
        for launchd, api_ok, want in cases:
            with self.subTest(launchd=launchd, api_ok=api_ok):
                self.assertEqual(menubar.map_state(launchd, api_ok), want)

    def test_camera_block_does_not_change_the_dot(self):
        running = {"installed": True, "state": "running"}
        self.assertEqual(menubar.map_state(running, True, api_blocked=True), "running")

    def test_title_for_each_state(self):
        dots = {menubar.title_for(s) for s in menubar.STATES}
        self.assertEqual(len(dots), 4)
        self.assertEqual(menubar.title_for("error"), "!")


def enabled_map(model):
    return {action: enabled for _, action, enabled in model}


class MenuModel(unittest.TestCase):
    def test_enabled_per_state(self):
        want = {
            "running": {"open": True, "start": False, "stop": True, "restart": True, "logs": True,
                        "sharing": True, "login_item": True, "quit": True},
            "stopped": {"open": False, "start": True, "stop": False, "restart": False, "logs": True,
                        "sharing": False, "login_item": True, "quit": True},
            "starting": {"open": False, "start": False, "stop": True, "restart": True, "logs": True,
                         "sharing": False, "login_item": True, "quit": True},
            "error": {"open": False, "start": True, "stop": True, "restart": True, "logs": True,
                      "sharing": False, "login_item": True, "quit": True},
        }
        for state, flags in want.items():
            with self.subTest(state=state):
                self.assertEqual(enabled_map(menubar.menu_model(state, True, False)), flags)

    def test_labels_show_current_settings(self):
        labels = [label for label, _, _ in menubar.menu_model("running", True, True)]
        self.assertIn("Other devices: on", labels)
        self.assertIn("Launch at login: on", labels)
        labels = [label for label, _, _ in menubar.menu_model("running", False, False)]
        self.assertIn("Other devices: off", labels)
        self.assertIn("Launch at login: off", labels)


class FetchStatus(unittest.TestCase):
    def test_200_json_is_ok(self):
        op = Opener(Resp(b'{"0": {"name": "Kitchen"}}'))
        ok, data = menubar.fetch_status(8099, op)
        self.assertEqual((ok, data), (True, {"0": {"name": "Kitchen"}}))
        self.assertEqual(op.requests[0][:3], ("GET", "/api/status", "http://127.0.0.1:8099/api/status"))
        self.assertEqual(op.timeouts, [2])

    def test_connection_refused(self):
        op = Opener(urllib.error.URLError(ConnectionRefusedError()))
        self.assertEqual(menubar.fetch_status(8099, op), (False, None))

    def test_bad_json(self):
        self.assertEqual(menubar.fetch_status(8099, Opener(Resp(b"<html>"))), (False, None))

    def test_json_that_is_not_an_object(self):
        self.assertEqual(menubar.fetch_status(8099, Opener(Resp(b"[1, 2]"))), (False, None))

    def test_timeout(self):
        self.assertEqual(menubar.fetch_status(8099, Opener(socket.timeout("timed out"))), (False, None))

    def test_http_error_status(self):
        err = urllib.error.HTTPError("http://127.0.0.1:8099/api/status", 500, "boom", {}, io.BytesIO(b""))
        self.assertEqual(menubar.fetch_status(8099, Opener(err)), (False, None))

    def test_non_200_answer(self):
        self.assertEqual(menubar.fetch_status(8099, Opener(Resp(b"{}", status=503))), (False, None))


class Sharing(unittest.TestCase):
    def test_read_sharing(self):
        op = Opener(Resp(b'{"sharing": true, "devices": []}'))
        self.assertIs(menubar.read_sharing(8099, op), True)
        self.assertEqual(op.requests[0][:2], ("GET", "/api/setup/devices"))

    def test_read_sharing_unknown_answers(self):
        self.assertIsNone(menubar.read_sharing(8099, Opener(Resp(b"{}"))))
        self.assertIsNone(menubar.read_sharing(8099, Opener(urllib.error.URLError(OSError()))))

    def test_set_sharing_sends_the_switch(self):
        op = Opener(Resp(b'{"sharing": true}'))
        menubar.set_sharing(True, 8099, op)
        method, path, url, body = op.requests[0]
        self.assertEqual((method, path), ("PUT", "/api/setup/sharing"))
        self.assertEqual(url, "http://127.0.0.1:8099/api/setup/sharing")
        self.assertEqual(body, b'{"enabled": true}')

    def test_set_sharing_refusal_shows_server_text(self):
        err = urllib.error.HTTPError("u", 409, "Conflict", {}, io.BytesIO(b"Kinora could not start listening\nmore"))
        with self.assertRaisesRegex(service.ServiceError, r"^Other devices was not changed: Kinora could not start listening$"):
            menubar.set_sharing(True, 8099, Opener(err))

    def test_set_sharing_no_answer(self):
        with self.assertRaisesRegex(service.ServiceError, "did not answer"):
            menubar.set_sharing(False, 8099, Opener(ConnectionRefusedError()))


class RequestAllowList(unittest.TestCase):
    """Polling and menu actions may only ever request the routes in ALLOWED_REQUESTS (never a camera route)."""

    def test_allowed_routes_are_exactly_these(self):
        self.assertEqual(set(menubar.ALLOWED_REQUESTS), {
            ("GET", "/api/status"), ("GET", "/api/setup/devices"), ("PUT", "/api/setup/sharing")})

    def test_helper_refuses_any_other_route(self):
        op = Opener()
        for method, path in [("GET", "/api/cameras"), ("POST", "/api/setup/verify"), ("GET", "/api/thumb"),
                             ("GET", "/api/setup/logs"), ("PUT", "/api/setup/devices"), ("GET", "/live/c1/x.m3u8")]:
            with self.subTest(route=(method, path)):
                with self.assertRaises(ValueError):
                    menubar._request(method, path, 8099, op)
        self.assertEqual(op.requests, [])

    def test_every_request_of_snapshot_and_actions_is_allowed(self):
        def reply(req):
            if req.get_method() == "PUT":
                return Resp(b'{"sharing": false}')
            if urlsplit(req.full_url).path == "/api/setup/devices":
                return Resp(b'{"sharing": true}')
            return Resp(b'{"0": {}}')

        op = Opener(reply)
        home = Path(tempfile.mkdtemp())
        ctl = menubar.Controller(launchctl=FakeCtl(), opener=op, browser=lambda url: None,
                                 run=lambda argv, **kw: None, home=home)
        with mock.patch("kinora.instance.running_url", return_value="http://localhost:8099"), \
                mock.patch.object(service, "log_path", return_value=home / "kinora.log"):
            ctl.snapshot()
            for action in ("open", "start", "stop", "restart", "logs", "sharing", "login_item"):
                try:
                    ctl.act(action)
                except service.ServiceError:
                    pass   # "no log yet" is fine here: the request list is what is checked
        self.assertTrue(op.requests)
        for method, path in op.pairs():
            self.assertIn((method, path), menubar.ALLOWED_REQUESTS)
        for _, _, url, _ in op.requests:
            self.assertEqual(urlsplit(url).hostname, "127.0.0.1")

    def test_polling_never_calls_the_lifecycle(self):
        ctl_fake = FakeCtl()
        ctl = menubar.Controller(launchctl=ctl_fake, opener=Opener(Resp(b'{"sharing": false}')), home=Path(tempfile.mkdtemp()))
        with mock.patch("kinora.instance.running_url", return_value="http://localhost:8099"):
            snap = ctl.snapshot()
        self.assertEqual(ctl_fake.calls, ["status"])
        self.assertEqual(snap["state"], "running")


class ControllerActions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.url = mock.patch("kinora.instance.running_url", return_value="http://localhost:8099")
        self.url.start()
        self.addCleanup(self.url.stop)

    def controller(self, ctl=None, opener=None, run=None, browser=None):
        self.browser = browser or mock.Mock()
        self.run = run or mock.Mock()
        self.ctl = FakeCtl() if ctl is None else ctl
        return menubar.Controller(launchctl=self.ctl, opener=opener or Opener(), browser=self.browser,
                                  run=self.run, home=self.home)

    def test_lifecycle_actions_call_launchctl_methods(self):
        c = self.controller()
        for action in ("start", "stop", "restart"):
            c.act(action)
        self.assertEqual(self.ctl.calls, ["start", "stop", "restart"])

    def test_open_uses_the_running_url(self):
        self.controller().act("open")
        self.browser.assert_called_once_with("http://localhost:8099")

    def test_lifecycle_error_is_raised_for_the_owner(self):
        class Refusing(FakeCtl):
            def start(self):
                raise service.ServiceError("could not start the Kinora service: boom")
        with self.assertRaisesRegex(service.ServiceError, "boom"):
            self.controller(ctl=Refusing()).act("start")

    def test_logs_opens_the_file_when_present(self):
        log = self.home / "kinora.log"
        log.write_text("x\n")
        with mock.patch.object(service, "log_path", return_value=log):
            self.controller().act("logs")
        self.run.assert_called_once_with(["open", str(log)], check=False)

    def test_logs_without_a_file_says_so(self):
        with mock.patch.object(service, "log_path", return_value=self.home / "none.log"):
            with self.assertRaisesRegex(service.ServiceError, "no log yet"):
                self.controller().act("logs")
        self.run.assert_not_called()

    def test_sharing_toggles_the_current_value(self):
        op = Opener(lambda req: Resp(b'{"sharing": false}') if req.get_method() == "GET" else Resp(b"{}"))
        self.controller(opener=op).act("sharing")
        self.assertEqual([(m, p) for m, p, _, _ in op.requests], [("GET", "/api/setup/devices"), ("PUT", "/api/setup/sharing")])
        self.assertEqual(op.requests[1][3], b'{"enabled": true}')

    def test_sharing_unreadable_changes_nothing(self):
        op = Opener(urllib.error.URLError(ConnectionRefusedError()))
        with self.assertRaisesRegex(service.ServiceError, "did not answer"):
            self.controller(opener=op).act("sharing")
        self.assertEqual(op.pairs(), [("GET", "/api/setup/devices")])

    def test_unknown_action_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            self.controller().act("reboot")

    def test_snapshot_reports_state_sharing_and_login_item(self):
        op = Opener(lambda req: Resp(b'{"sharing": true}') if req.get_method() == "GET" and "devices" in req.full_url else Resp(b"{}"))
        c = self.controller(ctl=FakeCtl({"installed": True, "state": "running"}), opener=op)
        snap = c.snapshot()
        self.assertEqual(snap, {"state": "running", "sharing": True, "login_item": False,
                                "url": "http://localhost:8099", "port": 8099})

    def test_snapshot_with_launchctl_error_is_stopped(self):
        class Broken(FakeCtl):
            def status(self):
                raise service.ServiceError("launchctl was not found")
        c = self.controller(ctl=Broken(), opener=Opener(urllib.error.URLError(OSError())))
        self.assertEqual(c.snapshot()["state"], "stopped")


class LoginItem(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_on_writes_the_menubar_plist_and_off_removes_it(self):
        self.assertFalse(menubar.login_item_installed(self.home))
        menubar.set_login_item(True, home=self.home)
        self.assertTrue(menubar.login_item_installed(self.home))
        path = service.plist_path(service.MENUBAR_LABEL, self.home)
        self.assertEqual(plistlib.loads(path.read_bytes())["Label"], service.MENUBAR_LABEL)
        menubar.set_login_item(False, home=self.home)
        self.assertFalse(path.exists())
        menubar.set_login_item(False, home=self.home)   # already off: no error


class OriginMatchesPort(unittest.TestCase):
    """The menu's PUT must pass the server's Host and Origin checks on whatever port the server runs on (not only 8080).
    The server builds its allow-list from config.allowed_hosts(config.PORT) (kinora/server.py: ALLOWED_HOSTS,
    ALLOWED_ORIGINS; kinora/config.py: allowed_hosts). The menu takes the port from the server's lock file."""

    def test_put_host_and_origin_are_in_the_servers_allow_list(self):
        from kinora import config
        seen = []

        def reply(req):
            seen.append(req)
            return Resp(b'{"sharing": true}')

        with mock.patch("kinora.instance.running_url", return_value="http://localhost:9123"):
            menubar.Controller(launchctl=FakeCtl(), opener=Opener(reply), home=Path(tempfile.mkdtemp())).act("sharing")
        put = [r for r in seen if r.get_method() == "PUT"]
        self.assertEqual(len(put), 1)
        host = put[0].host
        origin = put[0].get_header("Origin")
        self.assertEqual(host, "127.0.0.1:9123")
        self.assertIn(host, config.allowed_hosts(9123))
        self.assertEqual(origin, f"http://{host}")
        self.assertIn(origin, {f"http://{h}" for h in config.allowed_hosts(9123)})


class ImportAndRumps(unittest.TestCase):
    def test_module_imports_without_rumps(self):
        env = dict(os.environ, KINORA_HOME=tempfile.mkdtemp())
        code = "import sys, kinora.menubar; assert 'rumps' not in sys.modules, 'rumps was imported'"
        r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_missing_rumps_gives_the_one_line_hint(self):
        def missing():
            raise ImportError("No module named 'rumps'")
        with self.assertRaises(service.ServiceError) as ctx:
            menubar._import_rumps(importer=missing)
        self.assertEqual(str(ctx.exception), "install the menu bar extra: pip install 'kinora-cams[menubar]'")

    def test_run_refuses_off_macos(self):
        with mock.patch.object(menubar.sys, "platform", "linux"):
            with self.assertRaisesRegex(service.ServiceError, "only available on macOS"):
                menubar.run()

    def test_cli_menubar_prints_the_error_and_exits_2(self):
        err = io.StringIO()
        with mock.patch.object(menubar, "run", side_effect=service.ServiceError("boom")), \
                mock.patch("sys.stderr", err):
            self.assertEqual(cli._menubar_command(), 2)
        self.assertEqual(err.getvalue().strip(), "boom")

    def test_parser_knows_the_menubar_command(self):
        self.assertEqual(cli.build_parser().parse_args(["menubar"]).command, "menubar")


class MenubarPlist(unittest.TestCase):
    def test_keys_and_throttle(self):
        plist = service.menubar_plist([PY, "-m", "kinora.cli", "menubar"], home=Path("/Users/example"))
        self.assertEqual(plist["Label"], "com.kinora.menubar")
        self.assertEqual(plist["ProgramArguments"], [PY, "-m", "kinora.cli", "menubar"])
        self.assertIs(plist["RunAtLoad"], True)
        self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(plist["ThrottleInterval"], 60)
        self.assertEqual(plist["ProcessType"], "Interactive")
        self.assertEqual(plist["StandardOutPath"], "/Users/example/Library/Logs/Kinora/menubar.log")
        self.assertEqual(plist["StandardErrorPath"], plist["StandardOutPath"])

    def test_no_secret_in_the_environment(self):
        plist = service.menubar_plist([PY, "-m", "kinora.cli", "menubar"])
        self.assertEqual(set(plist["EnvironmentVariables"]), {"PATH", "KINORA_SERVICE"})
        self.assertNotIn("PASS", plistlib.dumps(plist).decode())

    def test_menubar_args_keep_port_and_home_with_spaces(self):
        self.assertEqual(service.menubar_program_args(SERVER_ARGS),
                         [PY, "-m", "kinora.cli", "menubar", "--port", "8099", "--home", "/Users/example/Kinora data"])
        self.assertEqual(service.menubar_program_args([PY, "-m", "kinora.cli", "--no-browser"]),
                         [PY, "-m", "kinora.cli", "menubar"])


class InstallAndUninstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.imports = []

    def ctl(self, runner, import_ok=0):
        def check(argv):
            self.imports.append(list(argv))
            return import_ok
        return service.Launchctl(runner=runner, uid=UID, home=self.home, platform="darwin",
                                 lock_held=lambda: False, sleep=lambda s: None, import_check=check)

    def test_install_menubar_writes_and_bootstraps_both_agents(self):
        runner = AgentRunner()
        self.ctl(runner).install(SERVER_ARGS, menubar=True)
        self.assertIn(["-c", "import rumps"], [a[-2:] for a in self.imports])
        self.assertEqual(runner.calls, [
            ["launchctl", "print", "gui/501/com.kinora.server"],
            ["launchctl", "bootstrap", "gui/501", str(self.home / "Library/LaunchAgents/com.kinora.server.plist")],
            ["launchctl", "print", "gui/501/com.kinora.menubar"],
            ["launchctl", "bootstrap", "gui/501", str(self.home / "Library/LaunchAgents/com.kinora.menubar.plist")],
        ])
        menu = plistlib.loads((self.home / "Library/LaunchAgents/com.kinora.menubar.plist").read_bytes())
        self.assertEqual(menu["ProgramArguments"], [PY, "-m", "kinora.cli", "menubar", "--port", "8099",
                                                    "--home", "/Users/example/Kinora data"])
        self.assertEqual(menu["ThrottleInterval"], 60)
        self.assertEqual(menu["StandardOutPath"], str(self.home / "Library/Logs/Kinora/menubar.log"))
        server = plistlib.loads((self.home / "Library/LaunchAgents/com.kinora.server.plist").read_bytes())
        self.assertEqual(server["ThrottleInterval"], 300)   # the server keeps its long throttle

    def test_install_without_menubar_leaves_the_second_agent_alone(self):
        runner = AgentRunner()
        self.ctl(runner).install(SERVER_ARGS)
        self.assertFalse((self.home / "Library/LaunchAgents/com.kinora.menubar.plist").exists())
        self.assertEqual(runner.bootouts(), [])

    def test_install_menubar_without_rumps_writes_nothing(self):
        runner = AgentRunner()
        with self.assertRaisesRegex(service.ServiceError, "^install the menu bar extra: pip install 'kinora-cams\\[menubar\\]'$"):
            self.ctl(runner, import_ok=1).install(SERVER_ARGS, menubar=True)
        self.assertEqual(runner.calls, [])
        self.assertFalse((self.home / "Library/LaunchAgents").exists())

    def test_uninstall_removes_both_agents(self):
        runner = AgentRunner(loaded={"com.kinora.server", "com.kinora.menubar"})
        c = self.ctl(runner)
        for label in ("com.kinora.server", "com.kinora.menubar"):
            p = service.plist_path(label, self.home)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
        c.uninstall()
        self.assertEqual(runner.bootouts(), ["com.kinora.server", "com.kinora.menubar"])
        self.assertFalse(service.plist_path("com.kinora.server", self.home).exists())
        self.assertFalse(service.plist_path("com.kinora.menubar", self.home).exists())

    def test_uninstall_boots_out_a_menubar_job_that_has_no_plist(self):
        # the Launch at login toggle removes only the plist: a job still loaded must still be stopped by uninstall
        runner = AgentRunner(loaded={"com.kinora.menubar"})
        self.ctl(runner).uninstall()
        self.assertEqual(runner.bootouts(), ["com.kinora.menubar"])
        self.assertFalse(service.plist_path("com.kinora.menubar", self.home).exists())

    def test_uninstall_without_menubar_plist_does_not_touch_it(self):
        runner = AgentRunner(loaded={"com.kinora.server"})
        p = service.plist_path("com.kinora.server", self.home)
        p.parent.mkdir(parents=True)
        p.write_text("x")
        self.ctl(runner).uninstall()
        self.assertEqual(runner.bootouts(), ["com.kinora.server"])


if __name__ == "__main__":
    unittest.main()
