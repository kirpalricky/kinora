"""The `kinora` command: start the server, `--version`, `doctor`, `service`, `menubar`. Offline: doctor never contacts a camera.

--port and --home are applied through KINORA_PORT / KINORA_HOME before kinora.config is imported (config reads
them at import time), so every import of the heavy modules is lazy.
"""
import argparse
import ipaddress
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path


def _version():
    from kinora.config import VERSION
    return VERSION


def build_parser():
    p = argparse.ArgumentParser(prog="kinora", description="Kinora: scrubbable playback of Tapo camera SD cards, in your browser.")
    p.add_argument("command", nargs="?", choices=["doctor", "service", "menubar"],
                   help="doctor: check this computer is ready (no camera is contacted); "
                        "service: run Kinora as a macOS background service (install, uninstall, start, stop, restart, status, logs); "
                        "menubar: the menu bar controller for the service (macOS, pip install 'kinora-cams[menubar]')")
    p.add_argument("action", nargs="?", help="for service: install, uninstall, start, stop, restart, status or logs")
    p.add_argument("--menubar", action="store_true", help="with service install: also install the menu bar app as a second LaunchAgent (needs the menubar extra)")
    p.add_argument("-f", "--follow", action="store_true", help="with service logs: keep printing new lines")
    p.add_argument("--port", type=int, help="port to listen on (default 8080, or KINORA_PORT)")
    p.add_argument("--allow", action="append", metavar="IP[/BITS]",
                   help="let another device use this server: its IP or a range such as 192.168.1.0/24 (repeatable, or KINORA_ALLOW); "
                        "listens on the network. Other devices can watch but not change settings")
    p.add_argument("--host", help="address to listen on (default 127.0.0.1, or 0.0.0.0 with --allow, or KINORA_HOST)")
    p.add_argument("--no-browser", action="store_true", help="do not open a browser tab on start")
    p.add_argument("--home", metavar="PATH", help="data folder (default: the per-user data folder, or KINORA_HOME)")
    p.add_argument("--version", action="store_true", help="print the version and exit")
    return p


def apply_env(args, environ=os.environ):
    """Must run before kinora.config is imported."""
    if args.port is not None:
        if not 0 < args.port < 65536:
            sys.exit("--port must be between 1 and 65535")
        environ["KINORA_PORT"] = str(args.port)
    if args.allow:
        for a in args.allow:   # validated here: kinora.config must not be imported before the environment is complete
            try:
                ipaddress.ip_network(a, strict=False)
            except ValueError:
                sys.exit(f"--allow: not an IP address or range: {a!r}")
        environ["KINORA_ALLOW"] = ",".join(args.allow)
    if args.host:
        environ["KINORA_HOST"] = args.host
    if args.home:
        environ["KINORA_HOME"] = str(Path(args.home).expanduser())


def should_open_browser(no_browser=False, environ=None, platform=None):
    """False with --no-browser, KINORA_NO_BROWSER=1, or on Linux without a display."""
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    if no_browser or environ.get("KINORA_NO_BROWSER") == "1":
        return False
    if platform.startswith("linux") and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        return False
    return True


def _wait_then_open(port, url, opener=webbrowser.open, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        except OSError:
            time.sleep(0.2)
            continue
        try:
            opener(url)
        except Exception:
            pass
        return True
    return False


def _service_log_setup():
    """Under launchd (KINORA_SERVICE=1): rotate the log (about 5 MB x 3) and flush every line.
    Rotation happens only here, at start. launchd opened the log before this process started, so after the rename the
    descriptors are pointed at the new file (dup2). A running server never rotates in-process.
    Failure mode: if the open or a dup2 fails, fd 1/2 keep launchd's descriptor. After a rotation that descriptor points
    at kinora.log.1, so output keeps going there and is not rotated again until a later start. The server still runs."""
    from kinora import service
    path = service.log_path()
    try:
        service.rotate_log(path, max_bytes=service.LOG_MAX_BYTES, keep=service.LOG_KEEP)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    except OSError:
        pass   # logging must never stop the server
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)


def _acquire_service_lock(acquire=None, sleep=time.sleep, attempts=60):
    """Under launchd: take the instance lock, retrying about every 0.5 s for ~30 s (a previous server may still be
    exiting). False when it stays held: the caller stands down with exit 0, so KeepAlive does not restart it."""
    from kinora import instance
    acquire = instance.acquire if acquire is None else acquire
    for i in range(attempts):
        try:
            acquire()
            return True
        except instance.AlreadyRunning:
            if i < attempts - 1:
                sleep(0.5)
    return False


def start(args):
    from kinora import config, instance
    if os.environ.get("KINORA_SERVICE") == "1":
        if not _acquire_service_lock():
            print("another Kinora server is running; the service is standing down", file=sys.stderr, flush=True)
            return 0
        _service_log_setup()
    else:
        instance.startup()   # one server per machine, before kinora.server is imported
    from kinora import server
    url = f"http://127.0.0.1:{config.PORT}"
    on_started = None
    if should_open_browser(args.no_browser):
        def on_started():
            threading.Thread(target=_wait_then_open, args=(config.PORT, url), daemon=True).start()
    print(f"Kinora {config.VERSION}: {url}  (Ctrl+C to stop)", flush=True)
    if config.ALLOW:
        print(f"Other devices allowed: {', '.join(str(n) for n in config.ALLOW)} (listening on {config.HOST}:{config.PORT})", flush=True)
    server.main(on_started=on_started)
    return 0


# ---- doctor ---------------------------------------------------------------------------------
OK, WARN, FAIL = "ok", "warn", "FAIL"


def _port_check(port):
    """(status, text): free, or already answered by a Kinora server, or taken by something else."""
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", port))
        return OK, f"port {port} is free"
    except OSError:
        pass
    finally:
        s.close()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=2) as r:
            if r.status == 200:
                return OK, f"port {port} is in use by a running Kinora (http://localhost:{port})"
    except Exception:
        pass
    return FAIL, f"port {port} is in use by another program: stop it, or start Kinora with --port <number>"


def _data_folder_check(home):
    try:
        home.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=home):
            pass
    except OSError as e:
        return FAIL, f"data folder {home} is not writable ({e.strerror}): choose another with --home"
    return OK, f"data folder {home} (writable)"


def run_doctor(home=None, port=None, which=shutil.which, keyring_status=None, port_check=_port_check,
               hint=None, out=print):
    """Print the checklist, return the exit code (1 when anything FAILs). All probes are injectable for tests."""
    from kinora import binaries, config
    home = Path(config.HOME) if home is None else Path(home)
    port = config.PORT if port is None else port
    hint = binaries.install_hint() if hint is None else hint
    rows = []
    v = sys.version_info
    rows.append((OK if v >= (3, 11) else FAIL, f"Python {v.major}.{v.minor}.{v.micro}" + ("" if v >= (3, 11) else " (Kinora needs 3.11 or newer)")))
    rows.append(_data_folder_check(home))
    for tool in ("ffmpeg", "ffprobe"):
        found = which(tool)
        rows.append((OK, f"{tool}: {found}") if found else (FAIL, f"{tool} not found on PATH. Install FFmpeg: {hint}"))
    if keyring_status is None:
        from kinora import creds
        keyring_status = creds.backend_status
    try:
        ks = keyring_status()
    except Exception as e:
        ks = {"ok": False, "backend": None, "reason": str(e) or type(e).__name__}
    rows.append((OK, f"keyring: {ks.get('backend')}") if ks.get("ok") else
                (WARN, f"keyring not usable ({ks.get('reason')}): Kinora can store passwords in a private file instead (Settings)"))
    rows.append(port_check(port))
    rows.append((OK, f"Kinora {_version()}"))
    for status, text in rows:
        out(f"[{status:>4}] {text}")
    failed = sum(1 for s, _ in rows if s == FAIL)
    out("Everything looks good." if not failed else f"{failed} problem(s) to fix before Kinora will work fully.")
    return 1 if failed else 0


SERVICE_ACTIONS = ("install", "uninstall", "start", "stop", "restart", "status", "logs")


def service_command(args, ctl=None, out=print):
    """`kinora service <action>`. Returns the exit code. ServiceError is printed on one stderr line, exit 2.
    ctl: a service.Launchctl (or a stand-in for tests)."""
    from kinora import service
    action = args.action
    try:
        if action == "logs":
            service.require_macos()
            return _service_logs(args, out)
        ctl = service.Launchctl() if ctl is None else ctl
        if action == "install":
            ctl.install(_service_program(service), menubar=args.menubar)
            out(f"Kinora service installed and started. Logs: {service.log_path()}")
            return 0
        if action == "status":
            st = ctl.status()
            if st["state"] == "running":
                from kinora import instance
                pid = f" (pid {st['pid']})" if st.get("pid") else ""
                out(f"Kinora is running{pid}: {instance.running_url()}")
                return 0
            if st["state"] == "waiting":   # launchd is throttling a restart after a crash: not running, so exit 1
                out("Kinora is waiting to restart after a crash (launchd retries after ThrottleInterval)")
                return 1
            out("Kinora is not running" if st.get("plist") or st.get("installed") else "Kinora service is not installed")
            return 1
        if action == "uninstall":
            ctl.uninstall()
            out("Kinora service uninstalled.")
        elif action == "start":
            ctl.start()
            out("Kinora service started.")
        elif action == "stop":
            ctl.stop()
            out("Kinora service stopped.")
        else:
            ctl.restart()
            out("Kinora service restarted.")
        return 0
    except service.ServiceError as e:
        print(str(e), file=sys.stderr)
        return 2


def _service_program(service):
    """The server command the service will run, with the settings this process resolved: the data folder as an
    absolute path (launchd starts in /), and the port, allowed devices and host from the environment (--flags are
    already in it, see apply_env). Secrets never go in: only these settings are passed."""
    from kinora import config
    home = os.path.abspath(str(config.resolve_home()))
    port = os.environ.get("KINORA_PORT") or None
    allow = [a for a in re.split(r"[\s,]+", os.environ.get("KINORA_ALLOW", "")) if a]
    host = os.environ.get("KINORA_HOST") or None
    return service.server_program_args(port=int(port) if port else None, home=home, allow=allow, host=host)


def _service_logs(args, out):
    from kinora import service
    path = service.log_path()
    if args.follow:
        try:
            return service.follow_log(path=path)
        except KeyboardInterrupt:
            return 0
    lines = service.read_log_tail(200, path=path)
    if not lines and not path.exists():
        out(f"no log yet: {path}")
    for line in lines:
        out(line)
    return 0


def _menubar_command():
    from kinora import menubar, service
    try:
        return menubar.run()
    except service.ServiceError as e:
        print(str(e), file=sys.stderr)
        return 2


def _check_action(parser, args):
    if args.command == "service":
        if args.action is None:
            parser.error("kinora service needs an action: " + ", ".join(SERVICE_ACTIONS))
        if args.action not in SERVICE_ACTIONS:
            parser.error(f"unknown service action {args.action!r}: choose " + ", ".join(SERVICE_ACTIONS))
    elif args.action is not None:
        parser.error(f"{args.command} takes no action (got {args.action!r})")


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        print(f"kinora {_version()}")
        return 0
    _check_action(parser, args)
    apply_env(args)
    if args.command == "doctor":
        return run_doctor()
    if args.command == "service":
        return service_command(args)
    if args.command == "menubar":
        return _menubar_command()
    return start(args)


if __name__ == "__main__":
    sys.exit(main())
