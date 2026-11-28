"""Diagnostics log lines (kinora/logview.py): the redact() table and the humanize() table. Pure functions, offline.
Every secret here is obviously fake and every address is from the documentation range (192.0.2.0/24).
Run: .venv/bin/python -m unittest tests.test_logview   (from the repo root)
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
if "KINORA_HOME" not in os.environ:   # config reads it once, at import
    os.environ["KINORA_HOME"] = tempfile.mkdtemp(prefix="kinora-logview-test-")
os.environ.setdefault("KINORA_NO_INSTANCE_LOCK", "1")

from kinora import config, logview  # noqa: E402

REDACT = [
    # rtsp(s) with credentials: the credentials and the path/query go, the host stays
    ("rtsp://rtspadmin:FAKE-PW-1234@192.0.2.10:554/stream1?token=FAKETOKEN", "rtsp://***@192.0.2.10:554/..."),
    ("rtsps://user:FAKE-PW@cam.example:8800/x", "rtsps://***@cam.example:8800/..."),
    ("refused at rtsp://user:p@ss@192.0.2.11/s1 today", "refused at rtsp://***@192.0.2.11/... today"),
    # rtsp without credentials: no secret, but the path is still dropped
    ("rtsp://192.0.2.12:554/stream2", "rtsp://192.0.2.12:554/..."),
    # JSON and key=value forms of the secret words
    ('{"password": "FAKE-PW-JSON", "user": "u"}', '{"password": "***", "user": "u"}'),
    ("'token': 'FAKE-TOKEN'", "'token': '***'"),
    ("stok=FAKESTOK123&x=1", "stok=***"),   # an unquoted value runs to whitespace or a quote
    ("rtsp://u:pa/ss@192.0.2.1/s1", "rtsp://***@192.0.2.1/..."),   # userinfo runs to the LAST @ before the host
    ('{"password": "a\\"b"}', '{"password": "***"}'),   # an escaped quote stays inside the quoted value
    ("password=ab,cd end", "password=*** end"),
    ("xpassword=FAKE-XPW", "xpassword=***"),   # a longer word that ends in a secret word is still a secret key
    ("TAPO_CLOUD_PASS=FAKE-PW rest", "TAPO_CLOUD_PASS=*** rest"),
    ("Authorization: Bearer FAKE-BEARER", "Authorization: Bearer ***"),
    ("tokens: 3 passed", "tokens: 3 passed"),   # whole words only: "tokens" and "passed" are not secret keys
    # user:pass@ in any URL
    ("GET http://user:FAKE-PW@cam.example/x", "GET http://***@cam.example/x"),
    # long query values and long hex
    ("GET /api?session=ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ok", "GET /api?session=*** ok"),
    ("key 0123456789abcdef0123456789abcdef01234567 here", "key *** here"),
    # plain lines come back untouched
    ("Kinora 1.1.2: http://127.0.0.1:8080  (Ctrl+C to stop)", "Kinora 1.1.2: http://127.0.0.1:8080  (Ctrl+C to stop)"),
    ("[thumb c100 native] unsupported: nope", "[thumb c100 native] unsupported: nope"),
    ("", ""),
]

# humanize(line) -> (text, level). Baby Room is the display name of the camera id bb1 (patched in for the test).
HUMAN = [
    ("[thumb bb1 native] unsupported: refused", "Baby Room: the camera did not answer for thumbnails", "warn"),
    ("[thumb bb1 snapshot] unsupported: refused", "Baby Room: the camera did not answer for thumbnails", "warn"),
    ("[thumb bb1 batch] session reuse unsupported", "Baby Room: the camera does not reuse one connection for several thumbnails", "info"),
    ("[thumb bb1 batch 1700000000] failed: NoFrame (stage: still)", "Baby Room: a batch of thumbnails failed", "warn"),
    ("[thumb bb1 batch] n=3 ok=2 cause=None stage=still codes=[]", "Baby Room: thumbnails saved, 2 of 3", "info"),
    ("[thumb bb1 batch 1700000000] requested thumbnail timed out after 25s at stage still", "Baby Room: a thumbnail request timed out", "warn"),
    ("[thumb bb1 1700000000] failed: ValueError: bad", "Baby Room: a thumbnail could not be made", "warn"),
    ("[thumb bb1 1700000000] no image: none there", "Baby Room: no picture for one recording time (the camera has no snapshot there)", "info"),
    ("[play bb1 s1 +1.2s] started: ts=1 scale=1 direct ffmpeg pid 3", "Baby Room: playback started", "info"),
    ("[play bb1 s1 +4.0s] error: no session (codes [1])", "Baby Room: playback error: no session (codes [1])", "error"),
    ("[play bb1 s1 +9.0s] no data from the camera for 20s (chunks=0 bytes=0)", "Baby Room: no video came from the camera for a while", "warn"),
    ("[play bb1 s1 +9.0s] camera/pytapo ended the stream (chunks=3 bytes=9)", "Baby Room: the camera ended the stream", "info"),
    ("[play bb1 s1 +9.0s] ending: state=done message='' chunks=3", "Baby Room: playback ended (done)", "info"),
    ("[play bb1 s1 +0.5s] something else", "Baby Room: playback: something else", "info"),
    ("Kinora 1.1.2: http://127.0.0.1:8080  (Ctrl+C to stop)", "Kinora 1.1.2 is running at http://127.0.0.1:8080", "info"),
    ("another Kinora server is running; the service is standing down",
     "Another Kinora is already running, so this service stood down", "warn"),
    ("Other devices allowed: Anna's laptop", "Other devices allowed: Anna's laptop", "info"),
    ("WARNING: ffmpeg not found", "Warning: ffmpeg not found", "warn"),
    ("cache prune failed: disk full", "Cleaning the cache failed: disk full", "warn"),
    ("live: stopping the relay of bb1 failed: gone", "Baby Room: stopping the live view failed: gone", "warn"),
    ("[gate] Baby Room: waiting 30 s before the next login", "Baby Room: waiting 30 s before the next login", "warn"),
    ("Temporary Suspension: 1200 s", "Temporary Suspension: 1200 s", "warn"),
    ("Traceback (most recent call last):", "Traceback (most recent call last):", "error"),
    ("ValueError: Exception text", "ValueError: Exception text", "error"),
    ("hello world", "hello world", "info"),
    ("[thumb zz9 native] unsupported: x", "zz9: the camera did not answer for thumbnails", "warn"),   # unknown id: the id itself
    ("", "", "info"),
]


class Redact(unittest.TestCase):
    def test_table(self):
        for raw, want in REDACT:
            self.assertEqual(logview.redact(raw), want, raw)

    def test_long_runs_are_fast(self):
        import time
        for line in ("a" * 1_000_000, "x" * 1_000_000 + " password=y", "0" * 1_000_000, "-" * 1_000_000):
            t0 = time.perf_counter()
            logview.redact(line)
            logview.humanize(line)
            self.assertLess(time.perf_counter() - t0, 1.0)

    def test_no_secret_survives(self):
        line = "rtsp://admin:FAKE-SECRET-XYZ@192.0.2.10/s?stok=FAKE-STOK-XYZ&token=FAKE-XYZ password=FAKE-XYZ"
        out = logview.redact(line)
        for secret in ("FAKE-SECRET-XYZ", "FAKE-STOK-XYZ", "admin", "stream", "password=FAKE"):
            self.assertNotIn(secret, out)


class Humanize(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(config.CAMS, {"bb1": {"id": "bb1", "name": "Baby Room"}})
        patch.start()
        self.addCleanup(patch.stop)

    def test_table(self):
        for line, text, level in HUMAN:
            self.assertEqual(logview.humanize(line), (text, level), line)

    def test_levels_are_known(self):
        for line, _, _ in HUMAN:
            self.assertIn(logview.humanize(line)[1], logview.LEVELS)

    def test_text_is_redacted_even_when_called_on_a_raw_line(self):
        text, level = logview.humanize("[play bb1 s1 +1.0s] error: rtsp://u:FAKE-PW-ERR@192.0.2.10/s1 failed")
        self.assertEqual((text, level), ("Baby Room: playback error: rtsp://***@192.0.2.10/... failed", "error"))
        self.assertNotIn("FAKE-PW-ERR", text)



class LogTail(unittest.TestCase):
    """service.read_log_tail: bounded reads, the partial first line dropped after a seek, undecodable bytes kept."""

    def setUp(self):
        from kinora import service
        self.read = service.read_log_tail
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "kinora.log"

    def test_five_megabyte_log_reads_only_the_tail(self):
        body = "".join(f"line {i:07d} " + "x" * 40 + "\n" for i in range(120_000))   # about 5 MB
        self.path.write_text(body, encoding="utf-8")
        self.assertGreater(self.path.stat().st_size, 5 * 1024 * 1024 - 1)
        lines = self.read(5, self.path)
        self.assertEqual([x[:12] for x in lines], [f"line {i:07d}" for i in range(119_995, 120_000)])

    def test_one_megabyte_line_without_newline_gives_no_partial_line(self):
        self.path.write_bytes(b"first\n" + b"y" * 1_000_000)
        self.assertEqual(self.read(10, self.path), [])   # the only line is cut by the seek, so it is dropped

    def test_small_file_is_read_whole(self):
        self.path.write_bytes(b"a\nb\r\nc")
        self.assertEqual(self.read(10, self.path), ["a", "b", "c"])
        self.path.write_bytes(b"a\nb\n")
        self.assertEqual(self.read(10, self.path), ["a", "b"])
        self.assertEqual(self.read(1, self.path), ["b"])
        self.assertEqual(self.read(0, self.path), [])

    def test_undecodable_bytes_do_not_raise(self):
        self.path.write_bytes(b"ok\n\xff\xfe bad\n")
        lines = self.read(5, self.path)
        self.assertEqual(lines[0], "ok")
        self.assertIn("\ufffd", lines[1])

    def test_missing_file(self):
        self.assertEqual(self.read(5, self.path / "nope.log"), [])


class Cut(unittest.TestCase):
    def test_long_line_is_cut_after_redaction(self):
        from kinora.services import setup
        secret_line = "rtsp://u:FAKE-PW-CUT@192.0.2.1/s1 " + "x" * 5000
        safe = logview.redact(secret_line)
        out = setup._cut(safe)
        self.assertEqual(len(out), setup.LOG_LINE_CHARS + 1)
        self.assertTrue(out.endswith("…"))
        self.assertNotIn("FAKE-PW-CUT", out)
        self.assertEqual(setup._cut("short"), "short")


if __name__ == "__main__":
    unittest.main()
