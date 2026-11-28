"""Streamed playback carries the camera's G.711 audio: synthetic TS + raw A-law behind a fake camera session. No camera, no network."""
import asyncio, contextlib, json, subprocess, sys, tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kinora import config, p2p_media  # noqa: E402
from kinora.binaries import ffmpeg_path  # noqa: E402
from kinora.camera import session  # noqa: E402
from kinora.camera.slots import slots  # noqa: E402
from kinora.services import play as p2p_play  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="playaudio-"))
subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "12", "-c:v", "libx264",
                "-g", "30", "-pix_fmt", "yuv420p", "-f", "mpegts", str(TMP / "v.ts")], check=True)
subprocess.run([ffmpeg_path(), "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000", "-t", "12", "-ac", "1",
                "-f", "alaw", str(TMP / "a.raw")], check=True)
VIDEO, AUDIO = (TMP / "v.ts").read_bytes(), (TMP / "a.raw").read_bytes()
CH = 188 * 40


def make_open(with_audio, audio_from=0):
    class MS:
        async def transceive(self, req):
            yield SimpleNamespace(session=5, mimetype="application/json", plaintext=b"{}", audioPayload=b"", audioPayloadType=None)
            n = len(range(0, len(VIDEO), CH))
            step = len(AUDIO) // n
            for i, off in enumerate(range(0, len(VIDEO), CH)):
                aud = AUDIO[i * step:(i + 1) * step] if with_audio and i >= audio_from else b""
                yield SimpleNamespace(session=5, mimetype="video/mp2t", plaintext=VIDEO[off:off + CH], audioPayload=aud, audioPayloadType=None)
                await asyncio.sleep(0.12)   # ~7 s of stream: longer than AUDIO_WAIT_S, so the no-audio case starts ffmpeg video-only
            await asyncio.sleep(60)

    @contextlib.asynccontextmanager
    async def fake_open(call, cam, days):
        async def send_play(*a, **k): pass
        yield SimpleNamespace(ms=MS(), uid=1, codes=[], needs_play=True, first_request=lambda s, scale="1/1": "{}", send_play=send_play)
    return fake_open


def streams(d):
    out = subprocess.run([ffmpeg_path().replace("ffmpeg", "ffprobe"), "-v", "error", "-show_entries", "stream=codec_type,codec_name",
                          "-of", "json", str(d / "seg_00000.ts")], capture_output=True, text=True).stdout
    return sorted((s["codec_type"], s["codec_name"]) for s in json.loads(out).get("streams", []))


async def main():
    async def api(cam, fn): return fn(None)
    saved = (session.api, config.PLAY_ROOT)
    session.api, config.PLAY_ROOT = api, TMP / "play"
    slots.lock("c199")
    slots.register_live(lambda cid: False, lambda cid: 0, lambda cam: asyncio.sleep(0))
    p2p_play.startup()
    cam = {"id": "c199", "name": "Baby Room", "stream_playback": True}
    ok = True
    def check(name, cond, extra=""):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + name, extra)
        ok &= bool(cond)

    for with_audio, scale, audio_from in ((True, "1/1", 0), (True, "1/1", 6), (False, "1/1", 0), (True, "16/1", 0)):
        p2p_media.open_playback = make_open(with_audio, audio_from)
        p2p_play._last_setup["c199"] = 0
        p = await p2p_play.start(cam, 1000, scale)
        await asyncio.sleep(5)
        await p2p_play.stop("c199")
        s = streams(p.dir)
        want_audio = with_audio and scale == "1/1"
        label = "audio=%s from chunk %d scale=%s" % (with_audio, audio_from, scale)
        check(label + ": has H.264 video", ("video", "h264") in s, str(s))
        check(label + ": AAC audio present" if want_audio else label + ": no audio stream", (("audio", "aac") in s) == want_audio, str(s))
        check(label + ": ENDLIST written", "#EXT-X-ENDLIST" in (p.dir / "index.m3u8").read_text())
        check(label + ": audio pipe closed", p.audio_w is None)
    session.api, config.PLAY_ROOT = saved
    print("ALL PASS" if ok else "SOME FAILED")
    return ok

sys.exit(0 if asyncio.run(main()) else 1)
