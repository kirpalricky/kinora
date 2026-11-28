"""macOS LaunchAgent for the Kinora server: plist, launchctl wrappers, log file helpers.

Pure builders (plist dict, launchctl argv, parsing) plus a `Launchctl` class whose runner is injectable, so the
tests never touch launchd. Stdlib only at import time: kinora.config and kinora.instance are imported lazily,
because `kinora` must apply --port/--home to the environment before config is imported.
A restart of the service must never log in to a camera by itself: nothing here contacts a camera.
"""
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LABEL = "com.kinora.server"
MENUBAR_LABEL = "com.kinora.menubar"
SERVICE_PATH = "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
THROTTLE_S = 300          # a crash-loop means repeated camera logins (about 30 min lockout): restart at most every 5 min
MENUBAR_THROTTLE_S = 60   # the menu bar app never logs in to a camera: a shorter throttle is enough
MENUBAR_MISSING = "install the menu bar extra: pip install 'kinora-cams[menubar]'"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3
_SECRET_WORDS = ("PASS", "TOKEN", "SECRET")   # PASSWORD contains PASS

_STATE = re.compile(r"^\t?state = (.+?)\s*$", re.M)          # top-level keys only (one tab or none)
_PID = re.compile(r"^\t?pid = (\d+)\s*$", re.M)
_EXIT = re.compile(r"^\t?last exit code = (.+?)\s*$", re.M)


class ServiceError(Exception):
    """One line for the user. The CLI prints it on stderr and exits 2."""


def require_macos(platform=None):
    if (sys.platform if platform is None else platform) != "darwin":
        raise ServiceError("kinora service is only available on macOS")


def _home(home=None):
    return Path(home) if home is not None else Path.home()


def plist_path(label=LABEL, home=None):
    return _home(home) / "Library" / "LaunchAgents" / f"{label}.plist"


def log_path(home=None):
    return _home(home) / "Library" / "Logs" / "Kinora" / "kinora.log"


def menubar_log_path(home=None):
    return _home(home) / "Library" / "Logs" / "Kinora" / "menubar.log"


def build_plist(program_args, log_file, env=None, label=LABEL, home=None, throttle=THROTTLE_S):
    """The launchd job as a dict for plistlib. Refuses any environment key that names a secret: passwords stay in
    the Keychain / the private creds file, never in the plist."""
    extras = {str(k): str(v) for k, v in dict(env or {}).items()}
    for key in extras:
        if any(word in key.upper() for word in _SECRET_WORDS):
            raise ValueError(f"refusing to write a secret into the service environment ({key})")
    environment = {"PATH": SERVICE_PATH, **extras, "KINORA_SERVICE": "1"}
    return {
        "Label": label,
        "ProgramArguments": [str(a) for a in program_args],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},      # restart only after a crash, never after a clean exit
        "ThrottleInterval": throttle,
        "ProcessType": "Interactive",
        "WorkingDirectory": str(_home(home)),   # launchd starts in /: relative paths must not depend on it
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
        "EnvironmentVariables": environment,
    }


def server_program_args(port=None, home=None, allow=(), python=sys.executable, host=None):
    args = [str(python), "-m", "kinora.cli", "--no-browser"]
    if port is not None:
        args += ["--port", str(port)]
    if home:
        args += ["--home", str(home)]
    for a in allow:
        args += ["--allow", str(a)]
    if host:
        args += ["--host", str(host)]
    return args


def menubar_program_args(server_args):
    """`python -m kinora.cli menubar`, with the --port and --home of the server command, so the menu bar app
    reads the same data folder and port. The menu bar app never starts a server."""
    args = [str(server_args[0]), "-m", "kinora.cli", "menubar"]
    for flag in ("--port", "--home"):
        if flag in server_args:
            i = list(server_args).index(flag)
            args += [flag, str(server_args[i + 1])]
    return args


def menubar_plist(program_args, home=None):
    """The menu bar LaunchAgent (com.kinora.menubar): relaunched only after a crash, logs to menubar.log."""
    return build_plist(program_args, menubar_log_path(home), label=MENUBAR_LABEL, home=home, throttle=MENUBAR_THROTTLE_S)


def write_plist(path, plist):
    """Atomic write (temp file in the same folder, then os.replace), mode 0644. Creates the plist and log folders."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    log = plist.get("StandardOutPath")
    if log:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
    data = plistlib.dumps(plist, fmt=plistlib.FMT_XML)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


# ---- launchctl argv (returned, never run here) -----------------------------------------------
def bootstrap_argv(plist, uid):
    return ["launchctl", "bootstrap", f"gui/{uid}", str(plist)]


def bootout_argv(label, uid):
    return ["launchctl", "bootout", f"gui/{uid}/{label}"]


def kickstart_argv(label, uid, kill=False):
    argv = ["launchctl", "kickstart"]
    if kill:
        argv.append("-k")
    return argv + [f"gui/{uid}/{label}"]


def print_argv(label, uid):
    return ["launchctl", "print", f"gui/{uid}/{label}"]


def parse_print(returncode, text):
    """State of the job from `launchctl print gui/<uid>/<label>`. A non-zero exit means the job is not loaded."""
    if returncode != 0:
        return {"installed": False, "state": "not-installed", "pid": None, "last_exit": None}
    text = text or ""
    st = _STATE.search(text)
    pid = _PID.search(text)
    ex = _EXIT.search(text)
    # "spawn scheduled": launchd is waiting out ThrottleInterval before restarting a crashed job ("waiting").
    # Not running, so the CLI status exits 1 for it, like stopped.
    raw = st.group(1) if st else ""
    state = {"running": "running", "spawn scheduled": "waiting"}.get(raw, "stopped")
    return {
        "installed": True,
        "state": state,
        "pid": int(pid.group(1)) if pid else None,
        "last_exit": ex.group(1) if ex else None,
    }


def _first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:200]
    return ""


def _err(what, cp):
    return ServiceError(f"{what}: {_first_line(cp.stderr) or f'launchctl exit {cp.returncode}'}")


def _default_import_check(argv):
    """Run `python -c "import kinora.cli"` from / (as launchd will): the exit status, 1 when it cannot run at all."""
    try:
        return subprocess.run(argv, cwd="/", capture_output=True, text=True, timeout=60).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def _instance_lock_held():
    """True when another process holds the machine-wide Kinora lock. Takes the lock and releases it at once."""
    from kinora import instance
    try:
        f = instance._take(instance.lock_path(), "held")
    except instance.AlreadyRunning:
        return True
    f.close()   # closing the handle releases the lock
    return False


class Launchctl:
    """Lifecycle of the LaunchAgent. `runner` takes an argv list and returns a CompletedProcess-like object."""

    def __init__(self, runner=subprocess.run, uid=None, label=LABEL, home=None, platform=None,
                 lock_held=None, sleep=time.sleep, import_check=None):
        self.runner = runner
        self.import_check = _default_import_check if import_check is None else import_check
        self._uid = uid
        self.label = label
        self.home = home
        self.platform = platform
        self.lock_held = _instance_lock_held if lock_held is None else lock_held
        self.sleep = sleep

    @property
    def uid(self):
        return os.getuid() if self._uid is None else self._uid

    def plist(self):
        return plist_path(self.label, self.home)

    def _check(self):
        require_macos(self.platform)

    def _run(self, argv):
        try:
            return self.runner(argv, capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            raise ServiceError("launchctl was not found")
        except subprocess.TimeoutExpired:
            raise ServiceError(f"launchctl did not answer ({argv[1]})")

    def _probe(self):
        cp = self._run(print_argv(self.label, self.uid))
        return parse_print(cp.returncode, cp.stdout)

    def _bootout(self, required=True):
        cp = self._run(bootout_argv(self.label, self.uid))
        if cp.returncode != 0 and required:
            raise _err("could not stop the Kinora service", cp)
        for _ in range(20):   # launchd may still be exiting the old process: a bootstrap now could fail on the lock
            if not self._probe()["installed"]:
                return
            self.sleep(0.25)

    def _bootstrap(self):
        cp = self._run(bootstrap_argv(self.plist(), self.uid))
        if cp.returncode != 0:
            raise _err("could not start the Kinora service", cp)

    def _kickstart(self, kill=False):
        cp = self._run(kickstart_argv(self.label, self.uid, kill=kill))
        if cp.returncode != 0:
            raise _err("could not start the Kinora service", cp)

    def _busy(self):
        return ServiceError("another Kinora server is already running on this machine: stop it first, "
                            "then run kinora service install")

    def _menubar(self):
        """The menu bar agent: same runner and uid, its own label and plist. Its lock check is off: the server holds the lock."""
        return Launchctl(runner=self.runner, uid=self._uid, label=MENUBAR_LABEL, home=self.home, platform=self.platform,
                         lock_held=lambda: False, sleep=self.sleep, import_check=self.import_check)

    def _write_and_start(self, probe, program_args, env, log_file, throttle):
        try:
            plist = build_plist(program_args, log_file, env=env, label=self.label, home=self.home, throttle=throttle)
        except ValueError as e:
            raise ServiceError(str(e))
        path = self.plist()
        try:
            write_plist(path, plist)
        except OSError as e:
            raise ServiceError(f"could not write {path}: {e.strerror or e}")
        if probe["installed"]:
            self._bootout(required=False)   # reinstall: a failure here (already gone) is not an error
        self._bootstrap()   # RunAtLoad: bootstrap starts it

    def install(self, program_args, menubar=False, env=None):
        self._check()
        menubar_args = menubar_program_args(program_args) if menubar else None
        if menubar_args is not None and self.import_check([str(menubar_args[0]), "-c", "import rumps"]) != 0:
            raise ServiceError(MENUBAR_MISSING)   # checked first: nothing is written when the extra is missing
        probe = self._probe()
        if probe["state"] != "running" and self.lock_held():   # our own job holds the lock while it runs
            raise self._busy()
        interpreter = str(program_args[0])
        if self.import_check([interpreter, "-c", "import kinora.cli"]) != 0:
            raise ServiceError(f"kinora is not installed in {interpreter}: install it there first "
                               "(for example: pipx install kinora-cams), then run kinora service install")
        self._write_and_start(probe, program_args, env, log_path(self.home), THROTTLE_S)
        if menubar_args is not None:
            agent = self._menubar()
            agent._write_and_start(agent._probe(), menubar_args, None, menubar_log_path(self.home), MENUBAR_THROTTLE_S)

    def start(self):
        self._check()
        probe = self._probe()
        if probe["state"] != "running" and self.lock_held():
            raise self._busy()
        if probe["installed"]:
            self._kickstart()
            return
        if not self.plist().exists():
            raise ServiceError("Kinora service is not installed: run kinora service install")
        self._bootstrap()

    def stop(self):
        self._check()
        if self._probe()["installed"]:
            self._bootout()   # a clean stop: launchd does not restart a job that was booted out

    def restart(self):
        self._check()
        probe = self._probe()
        if not probe["installed"]:
            if not self.plist().exists():
                raise ServiceError("Kinora service is not installed: run kinora service install")
            self.start()   # stopped (booted out, plist kept): restart brings it back, like start
            return
        if probe["state"] != "running" and self.lock_held():
            raise self._busy()
        self._kickstart(kill=True)

    def uninstall(self):
        self._check()
        if self._probe()["installed"]:
            self._bootout(required=False)
            if self._probe()["installed"]:
                raise ServiceError("could not stop the Kinora service: it is still loaded, so the plist was kept")
        try:
            self.plist().unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ServiceError(f"could not delete {self.plist()}: {e.strerror or e}")
        agent = self._menubar()   # the menu bar agent: decided by launchd (loaded?), not by its plist file
        if agent._probe()["installed"]:
            agent._bootout(required=False)
            if agent._probe()["installed"]:
                raise ServiceError("could not stop the menu bar app: it is still loaded, so its plist was kept")
        try:
            agent.plist().unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ServiceError(f"could not delete {agent.plist()}: {e.strerror or e}")

    def status(self):
        self._check()
        st = self._probe()
        st["plist"] = self.plist().exists()
        return st


def follow_log(n=200, path=None, platform=None, runner=subprocess.call):
    """`tail -n N -f` on the service log (Ctrl+C ends it). Returns tail's exit status."""
    require_macos(platform)
    return runner(["tail", "-n", str(n), "-f", str(path or log_path())])


def rotate_log(path, max_bytes=LOG_MAX_BYTES, keep=LOG_KEEP):
    """kinora.log -> .1 -> .2 -> .3 (the oldest is dropped), only when the file is larger than max_bytes.
    Returns True when it rotated. Called at server start only: launchd holds the log descriptor of a running server."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return False
    if size <= max_bytes:
        return False
    for i in range(keep, 0, -1):
        src = p if i == 1 else p.with_name(f"{p.name}.{i - 1}")
        try:
            os.replace(src, p.with_name(f"{p.name}.{i}"))
        except FileNotFoundError:
            pass
    return True


LOG_TAIL_BYTES = 256 * 1024   # the diagnostics read never looks further back than this, whatever the log holds


def read_log_tail(n, path=None):
    """The last n lines of the log, without their line endings. [] when the file is missing. Reads at most the last
    LOG_TAIL_BYTES: a seek drops the partial first line, and undecodable bytes become U+FFFD."""
    p = Path(path) if path else log_path()
    if n <= 0:
        return []
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - LOG_TAIL_BYTES)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").split("\n")
    if start > 0:
        lines = lines[1:]   # the first piece may start in the middle of a line
    if lines and lines[-1] == "":
        lines.pop()   # the newline that ends the last line
    return [line.rstrip("\r") for line in lines[-n:]]
