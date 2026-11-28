"""Log lines for the Diagnostics pane (GET /api/setup/logs). Pure functions, no I/O.

redact(line) hides passwords, tokens and the credentials and paths of stream URLs. humanize(line) turns the common
log lines into plain sentences. Every line the server returns goes through redact first; humanize redacts its input
too, so its text can never carry a secret even when it is called on a raw line.
"""
import re

from kinora import config

# ---- redaction ----------------------------------------------------------------------------------------------------
# rtsp(s)://[user:pass@]host/path?query: the credentials and the path are dropped, the host stays (for orientation).
_RTSP = re.compile(r"\b(rtsps?)://(?:([^\s'\"<>]*)@)?([^\s/?#'\"<>]+)[^\s'\"<>]*", re.I)
# any other URL with user:pass@ in it
_USERINFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^\s'\"<>]*@", re.I)
# key=value and "key": "value" for the secret words (TAPO_PASS=, "password": "...", stok=..., Authorization: Bearer ...)
_SECRET = re.compile(
    r"""((?:password|passwd|pass|pwd|token|secret|authorization|stok)(?![A-Za-z]))"""   # no prefix: a longer word keeps its start
    r"""(["']?\s*[:=]\s*)((?:Bearer |Basic )?)("(?:[^"\\]|\\.)*"?|'(?:[^'\\]|\\.)*'?|[^\s"']+)""", re.I)
# long values of URL query parameters (session and stream tokens)
_QUERY_TOKEN = re.compile(r"([?&][A-Za-z0-9_.-]+=)([A-Za-z0-9%+/_=.-]{20,})")
# long hex strings anywhere (keys and digests)
_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def _rtsp_repl(m):
    scheme, userinfo, host = m.group(1), m.group(2), m.group(3)
    return f"{scheme}://***@{host}/..." if userinfo is not None else f"{scheme}://{host}/..."


def _secret_repl(m):
    key, sep, scheme, value = m.group(1), m.group(2), m.group(3), m.group(4)
    if value[:1] in ("'", '"'):
        return f"{key}{sep}{scheme}{value[0]}***{value[0]}"
    return f"{key}{sep}{scheme}***"


def redact(line):
    """The line with secrets masked: no password, token or stok, no user:pass@, no RTSP path or query."""
    text = _RTSP.sub(_rtsp_repl, str(line))
    text = _USERINFO.sub(r"\1***@", text)
    text = _SECRET.sub(_secret_repl, text)
    text = _QUERY_TOKEN.sub(r"\1***", text)
    return _HEX.sub("***", text)


# ---- humanizing ---------------------------------------------------------------------------------------------------
LEVELS = ("info", "warn", "error")
# (pattern, template, level). The first pattern that matches wins; {cid} is shown as the camera's display name ({name}).
# Patterns are written against the log lines of kinora/server.py, kinora/services/play.py, kinora/cli.py, kinora/services/
# live.py and kinora/camera/gate.py. A line that matches nothing passes through redacted, with the generic level below.
_TABLE = [
    (r"^\[thumb (?P<cid>\S+) \S+\] unsupported: ", "{name}: the camera did not answer for thumbnails", "warn"),
    (r"^\[thumb (?P<cid>\S+) batch\] session reuse unsupported", "{name}: the camera does not reuse one connection for several thumbnails", "info"),
    (r"^\[thumb (?P<cid>\S+) [^\]]*\] no image: ", "{name}: no picture for one recording time (the camera has no snapshot there)", "info"),
    (r"^\[thumb (?P<cid>\S+) batch[^\]]*\] n=(?P<n>\d+) ok=(?P<ok>\d+)", "{name}: thumbnails saved, {ok} of {n}", "info"),
    (r"^\[thumb (?P<cid>\S+) batch[^\]]*\] failed: ", "{name}: a batch of thumbnails failed", "warn"),
    (r"^\[thumb (?P<cid>\S+) batch[^\]]*\] requested thumbnail timed out", "{name}: a thumbnail request timed out", "warn"),
    (r"^\[thumb (?P<cid>\S+) [^\]]*\] failed: ", "{name}: a thumbnail could not be made", "warn"),
    (r"^\[thumb (?P<cid>\S+) [^\]]*\] (?P<msg>.*)", "{name}: thumbnail: {msg}", "info"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] started:", "{name}: playback started", "info"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] error: (?P<msg>.*)", "{name}: playback error: {msg}", "error"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] no data from the camera", "{name}: no video came from the camera for a while", "warn"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] camera/pytapo ended the stream", "{name}: the camera ended the stream", "info"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] ending: state=(?P<state>\S+)", "{name}: playback ended ({state})", "info"),
    (r"^\[play (?P<cid>\S+) \S+ \+[\d.]+s\] (?P<msg>.*)", "{name}: playback: {msg}", "info"),
    (r"^Kinora (?P<version>\S+): (?P<url>\S+)", "Kinora {version} is running at {url}", "info"),
    (r"^another Kinora server is running", "Another Kinora is already running, so this service stood down", "warn"),
    (r"^Other devices allowed: (?P<list>.*)", "Other devices allowed: {list}", "info"),
    (r"^Other devices on your network can open (?P<addr>.*)", "Other devices on your network can open {addr}", "info"),
    (r"^WARNING: (?P<msg>.*)", "Warning: {msg}", "warn"),
    (r"^cache prune failed: (?P<msg>.*)", "Cleaning the cache failed: {msg}", "warn"),
    (r"^live: stopping the relay of (?P<cid>\S+) failed: (?P<msg>.*)", "{name}: stopping the live view failed: {msg}", "warn"),
    (r"^\[gate\] (?P<msg>.*)", "{msg}", "warn"),
]
_COMPILED = [(re.compile(pattern), template, level) for pattern, template, level in _TABLE]
_ERROR = re.compile(r"Traceback|Error|Exception")
_WARN = re.compile(r"(?i)lockout|locked out|suspension|login failed|failed login|blocked|refused")


def _name(cid):
    cam = config.CAMS.get(cid)
    return cam.get("name", cid) if isinstance(cam, dict) else cid


def humanize(line):
    """(text, level) for one log line. level is info, warn or error. Unknown lines keep their (redacted) text."""
    text = redact(line)
    for pattern, template, level in _COMPILED:
        m = pattern.search(text)
        if m:
            fields = {k: v or "" for k, v in m.groupdict().items()}
            fields["name"] = _name(fields["cid"]) if "cid" in fields else ""
            return template.format_map(fields), level
    if _ERROR.search(text):
        return text, "error"
    if _WARN.search(text):
        return text, "warn"
    return text, "info"
