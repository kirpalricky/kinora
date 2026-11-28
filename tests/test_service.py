"""kinora.service (launchd LaunchAgent) and the `kinora service` CLI: offline. launchd is never touched:
every launchctl call goes to a fake runner, and the instance lock is injected or pointed at a temp file.
Run: .venv/bin/python -m unittest tests.test_service   (from the repo root)
"""
import io
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from kinora import cli, instance, service  # noqa: E402

UID = 501
PLIST_TEXT = "x"

RUNNING_PRINT = """gui/501/com.kinora.server = {
\tactive count = 1
\tpath = /Users/example/Library/LaunchAgents/com.kinora.server.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /Users/example/.local/pipx/venvs/kinora-cams/bin/python
\targuments = {
\t\t/Users/example/.local/pipx/venvs/kinora-cams/bin/python
\t\t-m
\t\tkinora.cli
\t}

\tevent triggers = {
\t\tcom.kinora.server.ipc = {
\t\t\tstate = 0
\t\t}
\t}

\tpid = 4242
\tlast exit code = 0
}
"""
WAITING_PRINT = """gui/501/com.kinora.server = {
	active count = 0
	state = spawn scheduled
	program = /Users/example/venv/bin/python
	last exit code = 1
}
"""
STOPPED_PRINT = """gui/501/com.kinora.server = {
\tactive count = 0
\tpath = /Users/example/Library/LaunchAgents/com.kinora.server.plist
\ttype = LaunchAgent
\tstate = not running

\tprogram = /Users/example/.local/pipx/venvs/kinora-cams/bin/python
\tlast exit code = 1
}
"""
MISSING = 113   # the exit status launchctl gives for a service it does not know (any non-zero works for the parser)


class FakeLaunchctl:
    """Stateful stand-in for `launchctl`: records argv, and keeps loaded/running state the way launchd would."""

    def __init__(self, loaded=False, running=False, bootout_rc=0, bootstrap_rc=0, bootstrap_err="", stuck=False):
        self.loaded, self.running = loaded, running
        self.stuck = stuck   # bootout reports success but the job stays loaded
        self.bootout_rc, self.bootstrap_rc, self.bootstrap_err = bootout_rc, bootstrap_rc, bootstrap_err
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        sub = argv[1]
        if sub == "print":
            if not self.loaded:
                return subprocess.CompletedProcess(argv, MISSING, "", "Could not find service")
            return subprocess.CompletedProcess(argv, 0, RUNNING_PRINT if self.running else STOPPED_PRINT, "")
        if sub == "bootstrap":
            if self.bootstrap_rc:
                return subprocess.CompletedProcess(argv, self.bootstrap_rc, "", self.bootstrap_err)
            self.loaded, self.running = True, True
            return subprocess.CompletedProcess(argv, 0, "", "")
        if sub == "bootout":
            # a failing bootout still unloads (the race this code tolerates on reinstall)
            if not self.stuck:
                self.loaded, self.running = False, False
            return subprocess.CompletedProcess(argv, self.bootout_rc, "", "Boot-out failed: 3: No such process" if self.bootout_rc else "")
        if sub == "kickstart":
            self.running = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected launchctl call {argv}")

    def subcommands(self):
        return [c[1] for c in self.calls]


class LaunchctlCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def ctl(self, fake=None, lock=False, platform="darwin", import_check=lambda argv: 0, **kw):
        self.fake = fake or FakeLaunchctl(**kw)
        self.sleeps = []
        return service.Launchctl(runner=self.fake, uid=UID, home=self.home, platform=platform,
                                 lock_held=lambda: lock, sleep=self.sleeps.append, import_check=import_check)

    def plist_file(self):
        return service.plist_path(home=self.home)

    PROGRAM = ["/Users/example/venv/bin/python", "-m", "kinora.cli", "--no-browser"]


class PlistContents(unittest.TestCase):
    def build(self, **kw):
        return service.build_plist(["/usr/bin/python3", "-m", "kinora.cli", "--no-browser"], "/Users/example/Library/Logs/Kinora/kinora.log", **kw)

    def test_keys_and_values(self):
        p = self.build()
        self.assertEqual(p["Label"], "com.kinora.server")
        self.assertIs(p["RunAtLoad"], True)
        self.assertEqual(p["KeepAlive"], {"SuccessfulExit": False})
        self.assertGreaterEqual(p["ThrottleInterval"], 60)
        self.assertEqual(p["ThrottleInterval"], 300)
        self.assertEqual(p["ProcessType"], "Interactive")
        self.assertEqual(p["StandardOutPath"], "/Users/example/Library/Logs/Kinora/kinora.log")
        self.assertEqual(p["StandardErrorPath"], p["StandardOutPath"])
        self.assertEqual(p["WorkingDirectory"], str(Path.home()))
        self.assertEqual(p["ProgramArguments"], ["/usr/bin/python3", "-m", "kinora.cli", "--no-browser"])

    def test_path_has_homebrew_and_service_flag(self):
        env = self.build()["EnvironmentVariables"]
        self.assertIn("/opt/homebrew/bin", env["PATH"].split(":"))
        self.assertIn("/usr/local/bin", env["PATH"].split(":"))
        self.assertEqual(env["KINORA_SERVICE"], "1")

    def test_extra_env_is_merged_and_no_secret_in_plist(self):
        env = self.build(env={"KINORA_HOME": "/Volumes/data"})["EnvironmentVariables"]
        self.assertEqual(env["KINORA_HOME"], "/Volumes/data")
        raw = plistlib.dumps(self.build(env={"KINORA_HOME": "/x"}))
        self.assertNotIn(b"TAPO_PASS", raw)

    def test_secret_named_keys_are_refused_without_echoing_the_value(self):
        for key in ("TAPO_PASS", "KINORA_PASSWORD", "CLOUD_TOKEN", "api_secret"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as cm:
                    self.build(env={key: "hunter2-value"})
                self.assertIn(key, str(cm.exception))
                self.assertNotIn("hunter2-value", str(cm.exception))

    def test_program_path_with_spaces_stays_one_argument(self):
        py = "/Users/example/My Projects/kinora/.venv/bin/python"
        args = service.server_program_args(port=9000, home="/Volumes/Kinora Data", python=py)
        self.assertEqual(args[0], py)
        p = service.build_plist(args, "/x/kinora.log")
        self.assertEqual(p["ProgramArguments"][0], py)
        self.assertEqual(p["ProgramArguments"][-1], "/Volumes/Kinora Data")


class ProgramArgs(unittest.TestCase):
    def test_default(self):
        self.assertEqual(service.server_program_args(python="/py"), ["/py", "-m", "kinora.cli", "--no-browser"])

    def test_port_home_and_allow(self):
        args = service.server_program_args(port=9000, home="/h", allow=("192.168.1.0/24", "10.0.0.5"), python="/py")
        self.assertEqual(args, ["/py", "-m", "kinora.cli", "--no-browser", "--port", "9000", "--home", "/h",
                                "--allow", "192.168.1.0/24", "--allow", "10.0.0.5"])

    def test_default_interpreter_is_the_running_one(self):
        self.assertEqual(service.server_program_args()[0], sys.executable)

    def test_cli_is_runnable_as_module(self):
        self.assertIn('if __name__ == "__main__":', (ROOT / "kinora" / "cli.py").read_text())


class Paths(unittest.TestCase):
    def test_paths_under_home(self):
        h = Path("/Users/example")
        self.assertEqual(service.plist_path(home=h), h / "Library/LaunchAgents/com.kinora.server.plist")
        self.assertEqual(service.plist_path(service.MENUBAR_LABEL, home=h),
                         h / "Library/LaunchAgents/com.kinora.menubar.plist")
        self.assertEqual(service.log_path(home=h), h / "Library/Logs/Kinora/kinora.log")

    def test_import_does_not_load_config_or_server(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import kinora.service; "
                "print('kinora.config' in sys.modules, 'kinora.server' in sys.modules)")
        r = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.strip(), "False False", r.stderr)


class Argv(unittest.TestCase):
    def test_argv_builders(self):
        self.assertEqual(service.bootstrap_argv("/h/Library/LaunchAgents/com.kinora.server.plist", 501),
                         ["launchctl", "bootstrap", "gui/501", "/h/Library/LaunchAgents/com.kinora.server.plist"])
        self.assertEqual(service.bootout_argv("com.kinora.server", 501), ["launchctl", "bootout", "gui/501/com.kinora.server"])
        self.assertEqual(service.kickstart_argv("com.kinora.server", 501), ["launchctl", "kickstart", "gui/501/com.kinora.server"])
        self.assertEqual(service.kickstart_argv("com.kinora.server", 501, kill=True),
                         ["launchctl", "kickstart", "-k", "gui/501/com.kinora.server"])
        self.assertEqual(service.print_argv("com.kinora.server", 501), ["launchctl", "print", "gui/501/com.kinora.server"])

    def test_no_deprecated_load_or_unload(self):
        for argv in (service.bootstrap_argv("p", 1), service.bootout_argv("l", 1),
                     service.kickstart_argv("l", 1), service.print_argv("l", 1)):
            self.assertNotIn(argv[1], ("load", "unload"))


class ParsePrint(unittest.TestCase):
    def test_waiting_after_crash_is_spawn_scheduled(self):
        self.assertEqual(service.parse_print(0, WAITING_PRINT),
                         {"installed": True, "state": "waiting", "pid": None, "last_exit": "1"})

    def test_running(self):
        self.assertEqual(service.parse_print(0, RUNNING_PRINT),
                         {"installed": True, "state": "running", "pid": 4242, "last_exit": "0"})

    def test_stopped(self):
        self.assertEqual(service.parse_print(0, STOPPED_PRINT),
                         {"installed": True, "state": "stopped", "pid": None, "last_exit": "1"})

    def test_missing(self):
        self.assertEqual(service.parse_print(MISSING, "Could not find service \"com.kinora.server\""),
                         {"installed": False, "state": "not-installed", "pid": None, "last_exit": None})


class WritePlist(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "LaunchAgents" / "com.kinora.server.plist"
        self.log = self.root / "Logs" / "Kinora" / "kinora.log"

    def test_writes_mode_0644_and_creates_folders(self):
        p = service.build_plist(["/py", "-m", "kinora.cli"], self.log)
        service.write_plist(self.path, p)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)
        self.assertEqual(plistlib.loads(self.path.read_bytes()), p)
        self.assertTrue(self.log.parent.is_dir())
        self.assertEqual(sorted(x.name for x in self.path.parent.iterdir()), ["com.kinora.server.plist"])

    def test_overwrite_leaves_no_temp_file(self):
        service.write_plist(self.path, {"Label": "a"})
        service.write_plist(self.path, {"Label": "b"})
        self.assertEqual(plistlib.loads(self.path.read_bytes()), {"Label": "b"})
        self.assertEqual([x.name for x in self.path.parent.iterdir()], ["com.kinora.server.plist"])

    def test_failed_replace_keeps_old_file(self):
        service.write_plist(self.path, {"Label": "old"})
        with mock.patch.object(service.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                service.write_plist(self.path, {"Label": "new"})
        self.assertEqual(plistlib.loads(self.path.read_bytes()), {"Label": "old"})
        self.assertEqual([x.name for x in self.path.parent.iterdir()], ["com.kinora.server.plist"])


class Lifecycle(LaunchctlCase):
    def test_install_fresh_writes_plist_and_bootstraps(self):
        c = self.ctl()
        c.install(self.PROGRAM, env={"KINORA_HOME": "/x"})
        self.assertEqual(self.fake.subcommands(), ["print", "bootstrap"])
        self.assertEqual(self.fake.calls[-1], ["launchctl", "bootstrap", f"gui/{UID}", str(self.plist_file())])
        data = plistlib.loads(self.plist_file().read_bytes())
        self.assertEqual(data["ProgramArguments"], self.PROGRAM)
        self.assertEqual(data["EnvironmentVariables"]["KINORA_HOME"], "/x")
        self.assertEqual(data["WorkingDirectory"], str(self.home))
        self.assertTrue(self.fake.running)

    def test_reinstall_boots_out_first(self):
        c = self.ctl(loaded=True, running=True)
        c.install(self.PROGRAM)
        self.assertEqual(self.fake.subcommands(), ["print", "bootout", "print", "bootstrap"])
        self.assertEqual(self.fake.calls[1], ["launchctl", "bootout", f"gui/{UID}/com.kinora.server"])

    def test_reinstall_ignores_bootout_failure(self):
        c = self.ctl(loaded=True, running=True, bootout_rc=3)
        c.install(self.PROGRAM)   # bootout fails (already gone) but bootstrap still runs and succeeds
        self.assertEqual(self.fake.subcommands()[-1], "bootstrap")
        self.assertTrue(self.fake.running)

    def test_install_surfaces_bootstrap_error_as_one_line(self):
        c = self.ctl(bootstrap_rc=5, bootstrap_err="Bootstrap failed: 5: Input/output error\nmore detail\n")
        with self.assertRaises(service.ServiceError) as cm:
            c.install(self.PROGRAM)
        self.assertEqual(str(cm.exception), "could not start the Kinora service: Bootstrap failed: 5: Input/output error")

    def test_install_refused_when_another_server_holds_the_lock(self):
        c = self.ctl(lock=True)
        with self.assertRaisesRegex(service.ServiceError, "stop it first"):
            c.install(self.PROGRAM)
        self.assertEqual(self.fake.subcommands(), ["print"])   # nothing written, nothing booted
        self.assertFalse(self.plist_file().exists())

    def test_install_allowed_when_our_own_job_holds_the_lock(self):
        c = self.ctl(loaded=True, running=True, lock=True)
        c.install(self.PROGRAM)
        self.assertEqual(self.fake.subcommands()[-1], "bootstrap")

    def test_install_refused_when_interpreter_cannot_import_kinora(self):
        seen = []

        def check(argv):
            seen.append(argv)
            return 1
        c = self.ctl(import_check=check)
        with self.assertRaisesRegex(service.ServiceError, "kinora is not installed in /Users/example/venv/bin/python"):
            c.install(self.PROGRAM)
        self.assertEqual(seen, [["/Users/example/venv/bin/python", "-c", "import kinora.cli"]])
        self.assertFalse(self.plist_file().exists())
        self.assertEqual(self.fake.calls, [["launchctl", "print", f"gui/{UID}/com.kinora.server"]])

    def test_default_import_check_runs_from_root(self):
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(service.subprocess, "run", return_value=done) as run:
            self.assertEqual(service._default_import_check(["/py", "-c", "import kinora.cli"]), 0)
        self.assertEqual(run.call_args.args[0], ["/py", "-c", "import kinora.cli"])
        self.assertEqual(run.call_args.kwargs["cwd"], "/")

    def test_install_menubar_without_rumps_refuses_before_writing(self):   # was: "menu bar app is not available yet"
        c = self.ctl(import_check=lambda argv: 1)
        with self.assertRaisesRegex(service.ServiceError, r"^install the menu bar extra: pip install 'kinora-cams\[menubar\]'$"):
            c.install(self.PROGRAM, menubar=True)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.plist_file().exists())

    def test_start_when_not_loaded_bootstraps(self):
        c = self.ctl()
        c.install(self.PROGRAM)
        self.fake.loaded = self.fake.running = False
        self.fake.calls.clear()
        c.start()
        self.assertEqual(self.fake.subcommands(), ["print", "bootstrap"])

    def test_start_when_loaded_but_stopped_kickstarts(self):
        c = self.ctl(loaded=True, running=False)
        c.start()
        self.assertEqual(self.fake.calls[-1], ["launchctl", "kickstart", f"gui/{UID}/com.kinora.server"])

    def test_start_when_not_installed_says_so(self):
        c = self.ctl()
        with self.assertRaisesRegex(service.ServiceError, "not installed"):
            c.start()
        self.assertEqual(self.fake.subcommands(), ["print"])

    def test_start_refused_when_another_server_holds_the_lock(self):
        c = self.ctl(loaded=True, running=False, lock=True)
        with self.assertRaisesRegex(service.ServiceError, "stop it first"):
            c.start()
        self.assertEqual(self.fake.subcommands(), ["print"])

    def test_stop_boots_out_a_running_job(self):
        c = self.ctl(loaded=True, running=True)
        c.stop()
        self.assertEqual(self.fake.subcommands(), ["print", "bootout", "print"])
        self.assertFalse(self.fake.loaded)

    def test_stop_when_not_loaded_is_quiet(self):
        c = self.ctl()
        c.stop()
        self.assertEqual(self.fake.subcommands(), ["print"])

    def test_restart_uses_kickstart_k(self):
        c = self.ctl(loaded=True, running=True)
        c.restart()
        self.assertEqual(self.fake.calls[-1], ["launchctl", "kickstart", "-k", f"gui/{UID}/com.kinora.server"])

    def test_restart_refused_when_stopped_and_another_server_holds_the_lock(self):
        c = self.ctl(loaded=True, running=False, lock=True)
        with self.assertRaisesRegex(service.ServiceError, "stop it first"):
            c.restart()
        self.assertEqual(self.fake.subcommands(), ["print"])

    def test_restart_when_stopped_and_lock_free_kickstarts(self):
        c = self.ctl(loaded=True, running=False)
        c.restart()
        self.assertEqual(self.fake.calls[-1], ["launchctl", "kickstart", "-k", f"gui/{UID}/com.kinora.server"])

    def test_restart_after_stop_bootstraps_when_plist_present(self):
        c = self.ctl()
        c.install(self.PROGRAM)
        c.stop()
        self.assertFalse(self.fake.loaded)
        self.fake.calls.clear()
        c.restart()
        self.assertEqual(self.fake.subcommands(), ["print", "print", "bootstrap"])   # restart's probe, then start's
        self.assertTrue(self.fake.running)

    def test_restart_after_stop_refused_when_another_server_holds_the_lock(self):
        c = self.ctl()
        c.install(self.PROGRAM)
        c.stop()
        self.fake.calls.clear()
        c.lock_held = lambda: True
        with self.assertRaisesRegex(service.ServiceError, "stop it first"):
            c.restart()
        self.assertEqual(self.fake.subcommands(), ["print", "print"])

    def test_restart_when_not_loaded_and_no_plist_says_not_installed(self):
        c = self.ctl()
        with self.assertRaisesRegex(service.ServiceError, "^Kinora service is not installed"):
            c.restart()
        self.assertEqual(self.fake.subcommands(), ["print"])

    def test_restart_when_not_installed_says_so(self):
        c = self.ctl()
        with self.assertRaisesRegex(service.ServiceError, "not installed"):
            c.restart()

    def test_uninstall_boots_out_then_deletes_plist(self):
        c = self.ctl()
        c.install(self.PROGRAM)
        self.fake.calls.clear()
        c.uninstall()
        self.assertEqual(self.fake.subcommands(), ["print", "bootout", "print", "print", "print"])   # last print: menu bar agent
        self.assertFalse(self.plist_file().exists())

    def test_uninstall_keeps_plist_when_job_stays_loaded(self):
        c = self.ctl(loaded=True, running=True, stuck=True)
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().write_text(PLIST_TEXT)
        with self.assertRaisesRegex(service.ServiceError, "still loaded, so the plist was kept"):
            c.uninstall()
        self.assertTrue(self.plist_file().exists())

    def test_uninstall_without_loaded_job_only_deletes_plist(self):
        c = self.ctl()
        c.install(self.PROGRAM)
        self.fake.loaded = self.fake.running = False
        self.fake.calls.clear()
        c.uninstall()
        self.assertEqual(self.fake.subcommands(), ["print", "print"])   # last print: menu bar agent
        self.assertFalse(self.plist_file().exists())

    def test_status_reports_state_and_plist(self):
        c = self.ctl(loaded=True, running=True)
        self.plist_file().parent.mkdir(parents=True)
        self.plist_file().write_text(PLIST_TEXT)
        st = c.status()
        self.assertEqual(st, {"installed": True, "state": "running", "pid": 4242, "last_exit": "0", "plist": True})

    def test_status_waiting_after_crash(self):
        c = self.ctl(loaded=True, running=False)
        cp = subprocess.CompletedProcess([], 0, WAITING_PRINT, "")
        with mock.patch.object(c, "_run", return_value=cp):
            self.assertEqual(c.status()["state"], "waiting")

    def test_status_when_not_installed(self):
        st = self.ctl().status()
        self.assertEqual(st["state"], "not-installed")
        self.assertFalse(st["installed"])

    def test_runner_missing_launchctl_is_a_service_error(self):
        def gone(argv, **kw):
            raise FileNotFoundError("launchctl")
        c = service.Launchctl(runner=gone, uid=UID, home=self.home, platform="darwin", lock_held=lambda: False)
        with self.assertRaisesRegex(service.ServiceError, "launchctl was not found"):
            c.status()


class NonMacos(LaunchctlCase):
    def test_every_action_refuses_before_running_anything(self):
        c = self.ctl(platform="linux", loaded=True, running=True)
        actions = {
            "install": lambda: c.install(self.PROGRAM),
            "uninstall": c.uninstall,
            "start": c.start,
            "stop": c.stop,
            "restart": c.restart,
            "status": c.status,
        }
        for name, call in actions.items():
            with self.subTest(action=name):
                with self.assertRaisesRegex(service.ServiceError, "^kinora service is only available on macOS$"):
                    call()
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.plist_file().exists())

    def test_require_macos(self):
        service.require_macos("darwin")
        with self.assertRaises(service.ServiceError):
            service.require_macos("win32")

    def test_follow_refused_off_macos(self):
        with self.assertRaises(service.ServiceError):
            service.follow_log(platform="linux", runner=lambda argv: 0)


class InstanceLock(unittest.TestCase):
    def test_held_and_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "server.lock"
            with mock.patch.object(instance, "lock_path", lambda: lock):
                self.assertFalse(service._instance_lock_held())
                held = instance._take(lock, "test")   # another server holds it
                try:
                    self.assertTrue(service._instance_lock_held())
                finally:
                    held.close()
                self.assertFalse(service._instance_lock_held())   # the check released what it took


class Logs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "kinora.log"

    def test_small_file_is_not_rotated(self):
        self.log.write_bytes(b"x" * 10)
        self.assertFalse(service.rotate_log(self.log, max_bytes=100, keep=3))
        self.assertEqual(self.log.read_bytes(), b"x" * 10)

    def test_missing_file_is_fine(self):
        self.assertFalse(service.rotate_log(self.log, max_bytes=100, keep=3))

    def test_rotates_and_keeps_three(self):
        for gen in range(1, 5):   # four rotations: gen 1 must be dropped
            self.log.write_bytes(f"gen{gen}".encode() + b"x" * 200)
            self.assertTrue(service.rotate_log(self.log, max_bytes=100, keep=3))
        self.assertFalse(self.log.exists())
        self.assertEqual(sorted(p.name for p in self.log.parent.iterdir()), ["kinora.log.1", "kinora.log.2", "kinora.log.3"])
        self.assertTrue(Path(f"{self.log}.1").read_bytes().startswith(b"gen4"))
        self.assertTrue(Path(f"{self.log}.2").read_bytes().startswith(b"gen3"))
        self.assertTrue(Path(f"{self.log}.3").read_bytes().startswith(b"gen2"))

    def test_read_log_tail(self):
        self.log.write_text("".join(f"line {i}\n" for i in range(1, 11)))
        self.assertEqual(service.read_log_tail(3, path=self.log), ["line 8", "line 9", "line 10"])

    def test_read_log_tail_fewer_lines_than_asked(self):
        self.log.write_text("a\nb\n")
        self.assertEqual(service.read_log_tail(50, path=self.log), ["a", "b"])

    def test_read_log_tail_missing_file(self):
        self.assertEqual(service.read_log_tail(5, path=self.log), [])

    def test_read_log_tail_zero(self):
        self.log.write_text("a\n")
        self.assertEqual(service.read_log_tail(0, path=self.log), [])


class CliParsing(unittest.TestCase):
    def parse(self, argv):
        return cli.build_parser().parse_args(argv)

    def test_service_actions_and_flags(self):
        a = self.parse(["service", "install", "--menubar"])
        self.assertEqual((a.command, a.action, a.menubar), ("service", "install", True))
        a = self.parse(["service", "logs", "-f"])
        self.assertEqual((a.action, a.follow), ("logs", True))

    def test_doctor_and_version_still_parse(self):
        a = self.parse(["--port", "9000", "--no-browser", "--home", "/tmp/x", "doctor"])
        self.assertEqual((a.port, a.no_browser, a.home, a.command, a.action), (9000, True, "/tmp/x", "doctor", None))
        self.assertTrue(self.parse(["--version"]).version)
        self.assertIsNone(self.parse([]).command)

    def test_missing_action_is_an_error(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as cm:
            cli.main(["service"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("kinora service needs an action", err.getvalue())

    def test_unknown_action_is_an_error(self):
        with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(["service", "explode"])
        self.assertIn("unknown service action 'explode'", err.getvalue())

    def test_doctor_takes_no_action(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["doctor", "install"])


class FakeCtl:
    def __init__(self, status=None, error=None):
        self._status, self._error = status, error
        self.install_args = None

    def status(self):
        if self._error:
            raise self._error
        return self._status

    def install(self, program, menubar=False):
        self.install_args = (program, menubar)


class CliService(unittest.TestCase):
    def run_cli(self, argv, ctl):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.service_command(cli.build_parser().parse_args(argv), ctl=ctl, out=lambda s: out.write(s + "\n"))
        return code, out.getvalue(), err.getvalue()

    def test_status_running_exits_0_with_url(self):
        st = {"installed": True, "state": "running", "pid": 4242, "last_exit": "0", "plist": True}
        with mock.patch.object(instance, "running_url", lambda *a, **k: "http://localhost:8080"):
            code, out, _ = self.run_cli(["service", "status"], FakeCtl(st))
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "Kinora is running (pid 4242): http://localhost:8080")

    def test_status_stopped_exits_1(self):
        st = {"installed": True, "state": "stopped", "pid": None, "last_exit": "1", "plist": True}
        code, out, _ = self.run_cli(["service", "status"], FakeCtl(st))
        self.assertEqual(code, 1)
        self.assertEqual(out.strip(), "Kinora is not running")

    def test_status_waiting_says_so_and_exits_1(self):
        st = {"installed": True, "state": "waiting", "pid": None, "last_exit": "1", "plist": True}
        code, out, _ = self.run_cli(["service", "status"], FakeCtl(st))
        self.assertEqual(code, 1)
        self.assertIn("waiting to restart", out)

    def test_status_plist_present_but_not_loaded_says_not_running(self):
        st = {"installed": False, "state": "not-installed", "pid": None, "last_exit": None, "plist": True}
        code, out, _ = self.run_cli(["service", "status"], FakeCtl(st))
        self.assertEqual((code, out.strip()), (1, "Kinora is not running"))

    def test_status_not_installed_exits_1(self):
        st = {"installed": False, "state": "not-installed", "pid": None, "last_exit": None, "plist": False}
        code, out, _ = self.run_cli(["service", "status"], FakeCtl(st))
        self.assertEqual((code, out.strip()), (1, "Kinora service is not installed"))

    def test_service_error_is_one_stderr_line_and_exit_2(self):
        code, out, err = self.run_cli(["service", "status"], FakeCtl(error=service.ServiceError("boom")))
        self.assertEqual(code, 2)
        self.assertEqual(err, "boom\n")
        self.assertEqual(out, "")

    def install_cli(self, argv, env=None):
        """Runs `service install` the way main() does: apply_env on a copy of the environment, then service_command."""
        ctl = FakeCtl()
        keys = ("KINORA_HOME", "KINORA_PORT", "KINORA_ALLOW", "KINORA_HOST")
        with mock.patch.dict(os.environ, {}):
            for k in keys:
                os.environ.pop(k, None)
            os.environ.update(env or {})
            args = cli.build_parser().parse_args(argv)
            cli.apply_env(args)
            code, _, _ = self.run_cli(argv, ctl)
        return code, ctl.install_args[0]

    def test_install_passes_port_home_and_allow(self):
        with mock.patch.dict(os.environ, {}):
            os.environ.pop("KINORA_HOME", None)
            code, program = self.install_cli(["--port", "9000", "--home", "/h", "--allow", "10.0.0.5", "service", "install"])
        self.assertEqual(code, 0)
        self.assertEqual(program, [sys.executable, "-m", "kinora.cli", "--no-browser",
                                   "--port", "9000", "--home", "/h", "--allow", "10.0.0.5"])

    def test_relative_home_is_made_absolute(self):
        _, program = self.install_cli(["--home", "rel/data", "service", "install"])
        self.assertEqual(program[program.index("--home") + 1], os.path.abspath("rel/data"))
        self.assertTrue(os.path.isabs(program[program.index("--home") + 1]))

    def test_tilde_home_is_expanded(self):
        _, program = self.install_cli(["--home=~/kinora-data", "service", "install"])
        self.assertEqual(program[program.index("--home") + 1], os.path.expanduser("~/kinora-data"))

    def test_env_only_home_becomes_absolute(self):
        _, program = self.install_cli(["service", "install"], env={"KINORA_HOME": "rel-env"})
        self.assertEqual(program[program.index("--home") + 1], os.path.abspath("rel-env"))

    def test_env_only_port_allow_and_host_are_carried(self):
        _, program = self.install_cli(["service", "install"], env={
            "KINORA_HOME": "rel-home", "KINORA_PORT": "9100", "KINORA_ALLOW": "10.0.0.0/24 10.1.1.1", "KINORA_HOST": "0.0.0.0"})
        self.assertEqual(program[4:], ["--port", "9100", "--home", os.path.abspath("rel-home"),
                                       "--allow", "10.0.0.0/24", "--allow", "10.1.1.1", "--host", "0.0.0.0"])

    def test_no_host_flag_unless_set(self):
        _, program = self.install_cli(["service", "install"])
        self.assertNotIn("--host", program)

    def test_install_menubar_error_is_reported(self):
        class Refusing(FakeCtl):
            def install(self, program, menubar=False):
                if menubar:
                    raise service.ServiceError("menu bar app is not available yet")
        code, _, err = self.run_cli(["service", "install", "--menubar"], Refusing())
        self.assertEqual((code, err.strip()), (2, "menu bar app is not available yet"))


class ServiceStartLock(unittest.TestCase):
    def test_acquires_after_retries(self):
        from kinora import instance
        calls, sleeps = [], []

        def acquire():
            calls.append(1)
            if len(calls) < 3:
                raise instance.AlreadyRunning("held")
        self.assertTrue(cli._acquire_service_lock(acquire=acquire, sleep=sleeps.append))
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 0.5])

    def test_gives_up_after_about_thirty_seconds(self):
        from kinora import instance
        sleeps = []

        def acquire():
            raise instance.AlreadyRunning("held")
        self.assertFalse(cli._acquire_service_lock(acquire=acquire, sleep=sleeps.append))
        self.assertEqual(len(sleeps), 59)   # 60 attempts, 0.5 s apart
        self.assertEqual(set(sleeps), {0.5})

    def test_service_stands_down_with_exit_0_and_one_line(self):
        args = cli.build_parser().parse_args([])
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"KINORA_SERVICE": "1"}), \
                mock.patch.object(cli, "_acquire_service_lock", lambda *a, **k: False), \
                mock.patch.object(cli, "_service_log_setup") as log_setup, redirect_stderr(err):
            code = cli.start(args)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "another Kinora server is running; the service is standing down\n")
        log_setup.assert_not_called()

    def test_terminal_run_keeps_exit_1_behaviour(self):
        from kinora import instance
        args = cli.build_parser().parse_args([])
        with mock.patch.dict(os.environ, {}), \
                mock.patch.object(instance, "startup", side_effect=SystemExit("already running")) as startup, \
                mock.patch.object(cli, "_acquire_service_lock") as acquire:
            os.environ.pop("KINORA_SERVICE", None)
            with self.assertRaises(SystemExit) as cm:
                cli.start(args)
        self.assertEqual(cm.exception.code, "already running")
        startup.assert_called_once()
        acquire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
