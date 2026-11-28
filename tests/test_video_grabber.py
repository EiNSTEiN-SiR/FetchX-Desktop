from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core import video_grabber as vg
from core.database import Database, Status
from core.video_grabber import (
    FormatOption,
    GrabberConfig,
    VideoError,
    VideoGrabber,
    build_choices,
    classify_url,
    codec_family,
    parse_format,
)
from tests.helpers import file_server, wait_for

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")


def run(coro, timeout=120):
    return asyncio.run(asyncio.wait_for(coro, timeout))


# ------------------------------------------------------------ pure functions --


def fmt(fid, ext, h=0, fps=0, v="none", a="none", size=0, tbr=0.0):
    return FormatOption(fid, ext, height=h, fps=fps, vcodec=v, acodec=a, filesize=size, tbr=tbr)


YOUTUBE_LIKE = [
    fmt("18", "mp4", 360, 30, "avc1.42001E", "mp4a.40.2", 20_000_000, 500),  # progressive
    fmt("137", "mp4", 1080, 30, "avc1.640028", size=90_000_000, tbr=4000),
    fmt("248", "webm", 1080, 30, "vp09.00.40.08", size=60_000_000, tbr=2500),
    fmt("299", "mp4", 1080, 60, "avc1.64002a", size=140_000_000, tbr=6000),
    fmt("136", "mp4", 720, 30, "avc1.4d401f", size=45_000_000, tbr=2000),
    fmt("394", "mp4", 144, 30, "av01.0.00M.08", size=2_000_000, tbr=100),
    fmt("140", "m4a", a="mp4a.40.2", size=10_000_000, tbr=128),
    fmt("251", "webm", a="opus", size=9_000_000, tbr=130),
]


def test_codec_family():
    assert codec_family("avc1.640028") == "H.264"
    assert codec_family("vp09.00.40.08") == "VP9"
    assert codec_family("av01.0.00M.08") == "AV1"
    assert codec_family("hev1.1.6.L93") == "HEVC"
    assert codec_family("unknown") == ""


def test_build_choices_with_ffmpeg_merges_and_orders():
    rows = build_choices(YOUTUBE_LIKE, have_ffmpeg=True)
    assert rows[0].key == "best"
    videos = [r for r in rows if r.kind == "video" and r.key != "best"]
    # highest resolution first, 60 fps before 30 fps, H.264 before VP9 at equal height/fps
    assert [(r.height, r.fps, r.codec) for r in videos][:3] == [(1080, 60, "H.264"), (1080, 30, "H.264"), (1080, 30, "VP9")]
    top = videos[0]
    assert top.selector == "299+bestaudio[ext=m4a]/bestaudio" and top.container == "mp4" and top.needs_ffmpeg
    assert top.size == 140_000_000 + 10_000_000  # video + best m4a audio
    vp9 = next(r for r in videos if r.codec == "VP9")
    assert vp9.container == "webm" and "ext=webm" in vp9.selector
    prog = next(r for r in videos if r.height == 360)
    assert prog.selector == "18" and not prog.needs_ffmpeg
    audio = [r for r in rows if r.kind == "audio"]
    assert [r.audio_codec for r in audio] == ["mp3", "m4a"]
    assert "1080p60" in top.label and "MB" in top.label


def test_build_choices_without_ffmpeg_offers_only_playable_rows():
    rows = build_choices(YOUTUBE_LIKE, have_ffmpeg=False)
    video = [r for r in rows if r.kind == "video"]
    assert [r.selector for r in video if r.key != "best"] == ["18"]
    assert next(r for r in rows if r.key == "best").selector == "b"
    audio = [r for r in rows if r.kind == "audio"]
    assert len(audio) == 1 and audio[0].key == "audio-original" and audio[0].selector == "bestaudio"


def test_video_only_fallback_when_no_audio_exists():
    rows = build_choices([fmt("v1", "mp4", 720, 30, "avc1.4d401f", size=5)], have_ffmpeg=True)
    assert any("no audio" in r.label for r in rows)
    rows = build_choices([fmt("v1", "mp4", 720, 30, "avc1.4d401f", size=5)], have_ffmpeg=False)
    assert any("FFmpeg not found" in r.label for r in rows)


def test_parse_format_fallbacks():
    f = parse_format({"format_id": "x", "ext": "mp4", "vcodec": "avc1", "acodec": "none", "format_note": "720p60"})
    assert f.height == 720 and f.has_video and not f.has_audio
    hls = parse_format({"format_id": "1", "ext": "mp4", "height": 480, "vcodec": "avc1", "acodec": "mp4a", "tbr": 800}, duration=100)
    assert hls.filesize == 800 * 1000 // 8 * 100  # estimated from bitrate x duration
    direct = parse_format({"format_id": "mp4", "ext": "mp4", "vcodec": None, "acodec": None})
    assert direct.has_video and direct.has_audio


def test_classify_url():
    assert classify_url("https://cdn.example.com/live/master.m3u8?token=1") == "stream"
    assert classify_url("https://example.com/x/manifest.mpd") == "stream"
    assert classify_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "site"
    assert classify_url("https://example.com/files/archive.zip") is None
    assert classify_url("ftp://example.com/a.mp4") is None


def test_find_ffmpeg_prefers_configured_path(tmp_path, monkeypatch):
    fake = tmp_path / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    fake.write_text("")
    assert vg.find_ffmpeg(str(tmp_path)) == str(fake)
    assert vg.find_ffmpeg(str(fake)) == str(fake)
    monkeypatch.setattr(vg.shutil, "which", lambda _n: None)
    assert vg.find_ffmpeg("") is None


# --------------------------------------------------------------- real media --


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> dict[str, bytes]:
    if FFMPEG is None:
        pytest.skip("ffmpeg not installed")
    root = tmp_path_factory.mktemp("media")

    def ff(*args, cwd=None):
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", *args], check=True, cwd=cwd)

    ff("-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=25", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
       "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(root / "clip.mp4"))
    # a bigger, high-entropy file so pause/resume has time to act
    ff("-f", "lavfi", "-i", "mandelbrot=size=320x240:rate=25", "-t", "6", "-c:v", "libx264", "-b:v", "1500k",
       "-pix_fmt", "yuv420p", str(root / "big.mp4"))
    (root / "hls").mkdir()
    (root / "dash").mkdir()
    ff("-i", str(root / "clip.mp4"), "-c", "copy", "-f", "hls", "-hls_time", "1", "-hls_playlist_type", "vod", str(root / "hls" / "index.m3u8"))
    # ffmpeg's DASH muxer only splits the output path on "/", so on Windows a backslash path made it
    # write the segments next to the current directory instead of next to the manifest.
    # A relative output name run from inside the folder works on every platform.
    ff("-i", (root / "clip.mp4").as_posix(), "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash",
       "-seg_duration", "1", "manifest.mpd", cwd=str(root / "dash"))
    files = {"/" + p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    # ffmpeg on Windows may write backslash separators into manifests; URLs need forward slashes.
    for key in list(files):
        if key.endswith((".mpd", ".m3u8")):
            files[key] = files[key].replace(b"\\", b"/")
    return files


def streams(path: str) -> list[str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout
    return sorted(out.split())


class Env:
    def __init__(self, tmp: Path, srv) -> None:
        self.tmp, self.srv = tmp, srv
        self.db = Database(tmp / "v.db")
        self.db.set_setting("download_dir", str(tmp / "dl"))
        self.grabber = VideoGrabber(self.db, GrabberConfig(trust_env=False, sample_interval=0.05, db_interval=0.1))

    async def __aenter__(self):
        await self.grabber.start()
        return self

    async def __aexit__(self, *exc):
        await self.grabber.close()
        self.db.close()

    def rec(self, i):
        return self.db.get_download(i)


@needs_ffmpeg
def test_probe_direct_hls_and_dash(tmp_path, media):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            direct = await env.grabber.probe(srv.url("/clip.mp4"))
            assert direct.formats and direct.choices[0].key == "best"
            dash = await env.grabber.probe(srv.url("/dash/manifest.mpd"))
            kinds = {(f.has_video, f.has_audio) for f in dash.formats}
            assert kinds == {(True, False), (False, True)}  # separate streams
            video = next(c for c in dash.choices if c.kind == "video" and c.key != "best")
            assert video.needs_ffmpeg and video.selector.endswith("bestaudio[ext=m4a]/bestaudio")
            hls = await env.grabber.probe(srv.url("/hls/index.m3u8"))
            assert hls.choices
            with pytest.raises(VideoError):
                await env.grabber.probe(srv.url("/missing.mp4"))
    run(go())


@needs_ffmpeg
def test_download_direct_hls_dash_merge_and_mp3(tmp_path, media):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            g = env.grabber
            events = []
            g.subscribe(events.append)

            direct = await g.probe(srv.url("/clip.mp4"))
            a = await g.add(srv.url("/clip.mp4"), info=direct, choice=direct.choices[0])
            hls = await g.probe(srv.url("/hls/index.m3u8"))
            b = await g.add(srv.url("/hls/index.m3u8"), info=hls, choice=hls.choices[0])
            dash = await g.probe(srv.url("/dash/manifest.mpd"))
            merged = next(c for c in dash.choices if c.kind == "video" and c.key != "best")
            c = await g.add(srv.url("/dash/manifest.mpd"), info=dash, choice=merged)
            mp3 = next(x for x in dash.choices if x.audio_codec == "mp3")
            d = await g.add(srv.url("/dash/manifest.mpd"), info=dash, choice=mp3, filename="song")

            for i in (a, b, c, d):
                await wait_for(env.db, i, {"completed"}, timeout=60)
            ra, rb, rc, rd = (env.rec(i) for i in (a, b, c, d))
            assert streams(ra.path) == ["audio", "video"]
            assert streams(rb.path) == ["audio", "video"]
            assert streams(rc.path) == ["audio", "video"]  # video+audio muxed from two DASH streams
            assert rd.filename == "song.mp3" and streams(rd.path) == ["audio"]
            assert rd.category == "Music" and ra.category == "Video"
            assert ra.total_size == os.path.getsize(ra.path) and ra.downloaded == ra.total_size
            assert any(e.kind == "progress" or e.kind == "status" for e in events)
    run(go())


@needs_ffmpeg
def test_pause_and_resume_continues_from_part_file(tmp_path, media):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            srv.delay = 0.04
            g = env.grabber
            did = await g.add(srv.url("/big.mp4"), filename="big")
            for _ in range(200):
                snap = g.snapshot(did)
                if snap and snap.downloaded > 100_000:
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("download never made progress")
            await g.pause(did)
            assert env.rec(did).status == Status.PAUSED
            srv.delay = 0
            await g.start_download(did)
            rec = await wait_for(env.db, did, {"completed"}, timeout=60)
            assert os.path.getsize(rec.path) == len(media["/big.mp4"])
            assert streams(rec.path) == ["video"]
            assert any(s > 0 for s in srv.range_starts()), "resume should use a ranged request"
    run(go())


@needs_ffmpeg
def test_missing_ffmpeg_gives_clear_error(tmp_path, media, monkeypatch):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            dash = await env.grabber.probe(srv.url("/dash/manifest.mpd"))
            merged = next(c for c in dash.choices if c.kind == "video" and c.key != "best")
            monkeypatch.setattr(vg, "find_ffmpeg", lambda _c="": None)
            did = await env.grabber.add(srv.url("/dash/manifest.mpd"), info=dash, choice=merged)
            rec = await wait_for(env.db, did, {"error"})
            assert "FFmpeg" in rec.error
    run(go())


@needs_ffmpeg
def test_unreachable_url_reports_error_and_remove_works(tmp_path, media):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            did = await env.grabber.add(srv.url("/nope.mp4"))
            rec = await wait_for(env.db, did, {"error"})
            assert rec.error
            await env.grabber.remove(did)
            assert env.rec(did) is None
    run(go())


@needs_ffmpeg
def test_global_speed_limit_applies_to_running_ytdlp(tmp_path, media):
    async def go():
        async with file_server(media) as srv, Env(tmp_path, srv) as env:
            size = len(media["/big.mp4"])
            env.grabber.set_global_limit(size // 3)  # should take roughly 3 s
            t0 = asyncio.get_running_loop().time()
            did = await env.grabber.add(srv.url("/big.mp4"), filename="big")
            await wait_for(env.db, did, {"completed"}, timeout=40)
            assert asyncio.get_running_loop().time() - t0 > 1.5
    run(go())
