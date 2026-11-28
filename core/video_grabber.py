"""Universal video & stream grabber (yt-dlp + FFmpeg).

* :meth:`VideoGrabber.probe` inspects a page / ``.m3u8`` / ``.mpd`` URL and returns a
  :class:`VideoInfo` whose ``choices`` drive the format picker dialog (resolution, FPS,
  codec, estimated size, plus audio-only MP3 / M4A).
* :meth:`VideoGrabber.add` stores a ``kind="video"`` row in the same database table as
  normal downloads, and the grabber exposes the same control surface as
  :class:`core.engine.DownloadEngine` (``start_download`` / ``pause`` / ``remove`` /
  ``snapshot`` / ``subscribe``), so the queue manager and GUI treat both alike.
* Separate video + audio streams are muxed by FFmpeg (through yt-dlp).

yt-dlp has no native pause, so pausing cancels the job from a progress hook; yt-dlp keeps
its ``.part`` files and continues from them on resume.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .database import UNKNOWN_SIZE, Database, DownloadRecord, Status
from .engine import EngineEvent, Listener, Snapshot
from .utils import format_size, sanitize_filename, STREAM_EXTENSIONS, unique_name, url_extension

log = logging.getLogger("fetchx.video")

MiB = 1024 * 1024
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class VideoError(Exception):
    """A user-presentable failure (unsupported site, geo-block, private video...)."""


# --------------------------------------------------------------------------- #
# FFmpeg discovery
# --------------------------------------------------------------------------- #


def find_ffmpeg(configured: str = "") -> Optional[str]:
    """Path to an ffmpeg executable, or None.

    Order: explicit setting, next to the FetchX executable (PyInstaller bundle), PATH.
    """
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    candidates: list[Path] = []
    if configured:
        p = Path(configured)
        candidates.append(p / exe if p.is_dir() else p)
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        candidates.append(Path(bundle) / exe)
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / exe)
    for c in candidates:
        if c.is_file():
            return str(c)
    return shutil.which("ffmpeg")


# --------------------------------------------------------------------------- #
# Data model for the format picker
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class FormatOption:
    """One concrete stream as reported by yt-dlp."""

    format_id: str
    ext: str
    height: int = 0
    width: int = 0
    fps: float = 0.0
    vcodec: str = "none"
    acodec: str = "none"
    filesize: int = 0  # bytes; exact or estimated, 0 = unknown
    tbr: float = 0.0  # kbit/s
    protocol: str = ""
    note: str = ""

    @property
    def has_video(self) -> bool:
        return self.vcodec != "none"

    @property
    def has_audio(self) -> bool:
        return self.acodec != "none"


@dataclass(slots=True)
class FormatChoice:
    """A row of the picker: everything needed to start the download."""

    key: str
    label: str
    selector: str  # yt-dlp format selector
    kind: str  # "video" | "audio"
    container: str  # merge/output container for video; "" for audio
    height: int = 0
    fps: int = 0
    codec: str = ""  # "H.264", "VP9", "AV1", "MP3", ...
    size: int = 0  # estimated bytes, 0 = unknown
    audio_codec: str = ""  # audio rows: mp3 | m4a | "" (keep original)
    needs_ffmpeg: bool = False


@dataclass(slots=True)
class VideoInfo:
    url: str
    title: str
    extractor: str
    duration: float = 0.0
    uploader: str = ""
    thumbnail: str = ""
    is_live: bool = False
    formats: list[FormatOption] = field(default_factory=list)
    choices: list[FormatChoice] = field(default_factory=list)
    ffmpeg: bool = True  # whether FFmpeg was available when choices were built


@dataclass(slots=True)
class PlaylistEntry:
    title: str
    url: str


@dataclass(slots=True)
class GrabberConfig:
    proxy: Optional[str] = None
    trust_env: bool = True  # False forces a direct connection (proxy="")
    cookies_file: str = ""  # Netscape cookies.txt
    socket_timeout: float = 30.0
    retries: int = 10
    sample_interval: float = 0.5
    db_interval: float = 1.0
    http_chunk_size: int = 10 * MiB  # avoids per-connection throttling on some CDNs
    max_fragment_threads: int = 16


# --------------------------------------------------------------------------- #
# Classification and format building (pure functions, unit-tested)
# --------------------------------------------------------------------------- #

_EXTRACTORS: Optional[list[Any]] = None


def _site_extractors() -> list[Any]:
    global _EXTRACTORS
    if _EXTRACTORS is None:
        from yt_dlp.extractor import gen_extractor_classes

        _EXTRACTORS = [ie for ie in gen_extractor_classes() if ie.IE_NAME not in ("generic", "html5")]
    return _EXTRACTORS


def classify_url(url: str) -> Optional[str]:
    """``"stream"`` for raw HLS/DASH manifests, ``"site"`` for a site yt-dlp has a
    dedicated extractor for, else ``None`` (treat as an ordinary file download)."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if url_extension(url) in STREAM_EXTENSIONS:
        return "stream"
    for ie in _site_extractors():
        try:
            if ie.suitable(url):
                return "site"
        except Exception:  # a broken regex in one extractor must not break us
            continue
    return None


def should_handle(url: str) -> bool:
    return classify_url(url) is not None


def codec_family(vcodec: str) -> str:
    v = (vcodec or "").lower()
    if v.startswith(("avc", "h264")):
        return "H.264"
    if v.startswith(("hev", "hvc", "h265")):
        return "HEVC"
    if v.startswith(("vp09", "vp9")):
        return "VP9"
    if v.startswith("vp8"):
        return "VP8"
    if v.startswith("av01") or v.startswith("av1"):
        return "AV1"
    if v in ("", "unknown"):
        return ""  # progressive direct files rarely declare their codec
    return v.split(".")[0].upper()


_CODEC_RANK = {"H.264": 0, "VP9": 1, "AV1": 2, "HEVC": 3}
_CONTAINER_FOR = {"H.264": "mp4", "HEVC": "mp4", "VP9": "webm", "VP8": "webm", "AV1": "mkv"}
_AUDIO_EXT_FOR = {"mp4": "m4a", "webm": "webm"}


def parse_format(raw: dict[str, Any], duration: float = 0.0) -> FormatOption:
    vcodec = raw.get("vcodec")
    acodec = raw.get("acodec")
    # yt-dlp reports None for "unknown" (typical for progressive direct files): assume both
    vcodec = "none" if vcodec == "none" else (vcodec or "unknown")
    acodec = "none" if acodec == "none" else (acodec or "unknown")
    if vcodec == "unknown" and acodec == "unknown" and raw.get("resolution") == "audio only":
        vcodec = "none"
    height = int(raw.get("height") or 0)
    if not height:
        m = re.search(r"(\d{3,4})p", str(raw.get("format_note") or raw.get("format") or ""))
        height = int(m.group(1)) if m else 0
    tbr = float(raw.get("tbr") or 0)
    size = int(raw.get("filesize") or raw.get("filesize_approx") or 0)
    if not size and tbr and duration:
        size = int(tbr * 1000 / 8 * duration)  # HLS/DASH variants rarely carry a size
    return FormatOption(
        format_id=str(raw.get("format_id") or ""),
        ext=str(raw.get("ext") or ""),
        height=height,
        width=int(raw.get("width") or 0),
        fps=float(raw.get("fps") or 0),
        vcodec=vcodec,
        acodec=acodec,
        filesize=size,
        tbr=tbr,
        protocol=str(raw.get("protocol") or ""),
        note=str(raw.get("format_note") or ""),
    )


def _label(height: int, fps: int, codec: str, container: str, size: int, suffix: str = "") -> str:
    res = "Original" if not height else (f"{height}p{fps}" if fps > 30 else f"{height}p")
    parts = [res, codec, container.upper()]
    if size:
        parts.append("~" + format_size(size))
    return " · ".join(p for p in parts if p) + suffix


def build_choices(formats: list[FormatOption], have_ffmpeg: bool) -> list[FormatChoice]:
    """Turn raw formats into the picker rows, best first.

    Video rows: one per (height, fps, codec family). Separate audio is merged by FFmpeg;
    without FFmpeg only progressive (video+audio in one stream) rows are offered.
    Audio rows: MP3 and M4A extraction (needs FFmpeg) or the original audio stream.
    """
    audio_only = [f for f in formats if f.has_audio and not f.has_video]
    videos = [f for f in formats if f.has_video]
    best_audio = max(audio_only, key=lambda f: (f.tbr, f.filesize), default=None)

    def best_audio_for(container: str) -> Optional[FormatOption]:
        wanted = _AUDIO_EXT_FOR.get(container)
        pool = [a for a in audio_only if a.ext == wanted] or audio_only
        return max(pool, key=lambda f: (f.tbr, f.filesize), default=None)

    # keep the highest-bitrate stream for each (height, fps, codec)
    best: dict[tuple[int, int, str, bool], FormatOption] = {}
    for f in videos:
        key = (f.height, round(f.fps), codec_family(f.vcodec), f.has_audio)
        cur = best.get(key)
        if cur is None or (f.tbr, f.filesize) > (cur.tbr, cur.filesize):
            best[key] = f

    rows: list[FormatChoice] = []
    for (height, fps, family, progressive), f in best.items():
        if progressive:
            container = f.ext or _CONTAINER_FOR.get(family, "mp4")
            rows.append(FormatChoice(
                key=f"v{height}-{fps}-{family}-p", label=_label(height, fps, family, container, f.filesize),
                selector=f.format_id, kind="video", container=container, height=height, fps=fps,
                codec=family, size=f.filesize,
            ))
            continue
        container = _CONTAINER_FOR.get(family, "mkv")
        audio = best_audio_for(container)
        if have_ffmpeg and audio is not None:
            ext_pref = _AUDIO_EXT_FOR.get(container)
            audio_sel = f"bestaudio[ext={ext_pref}]/bestaudio" if ext_pref else "bestaudio"
            rows.append(FormatChoice(
                key=f"v{height}-{fps}-{family}", label=_label(height, fps, family, container, f.filesize + audio.filesize),
                selector=f"{f.format_id}+{audio_sel}", kind="video", container=container,
                height=height, fps=fps, codec=family, size=f.filesize + audio.filesize, needs_ffmpeg=True,
            ))
        elif not have_ffmpeg:
            continue  # cannot merge; progressive rows (if any) are offered instead
        else:  # video-only stream and no audio exists at all
            rows.append(FormatChoice(
                key=f"v{height}-{fps}-{family}-vo", label=_label(height, fps, family, container, f.filesize, " (no audio)"),
                selector=f.format_id, kind="video", container=container, height=height, fps=fps,
                codec=family, size=f.filesize,
            ))
    rows.sort(key=lambda r: (-r.height, -r.fps, _CODEC_RANK.get(r.codec, 9)))

    if not rows and videos:  # no FFmpeg and only video-only streams: still offer the best, labelled
        f = max(videos, key=lambda f: (f.height, f.tbr))
        fam = codec_family(f.vcodec)
        rows.append(FormatChoice(
            key="video-only", label=_label(f.height, round(f.fps), fam, f.ext, f.filesize, " (video only - FFmpeg not found)"),
            selector=f.format_id, kind="video", container=f.ext, height=f.height, fps=round(f.fps),
            codec=fam, size=f.filesize,
        ))

    if rows:
        top = rows[0]
        rows.insert(0, FormatChoice(
            key="best", label="Best available quality", selector="bv*+ba/b" if have_ffmpeg else "b",
            kind="video", container=top.container if top.needs_ffmpeg else "", height=top.height,
            fps=top.fps, codec=top.codec, size=top.size, needs_ffmpeg=have_ffmpeg,
        ))

    if audio_only or (videos and any(v.has_audio for v in videos)):
        size = best_audio.filesize if best_audio else 0
        if have_ffmpeg:
            for codec in ("mp3", "m4a"):
                rows.append(FormatChoice(
                    key=f"audio-{codec}", label=f"Audio only · {codec.upper()}" + (f" · ~{format_size(size)}" if size else ""),
                    selector="bestaudio/best", kind="audio", container="", codec=codec.upper(),
                    size=size, audio_codec=codec, needs_ffmpeg=True,
                ))
        elif best_audio:
            rows.append(FormatChoice(
                key="audio-original", label=f"Audio only · {best_audio.ext.upper()} (original)" + (f" · ~{format_size(size)}" if size else ""),
                selector="bestaudio", kind="audio", container="", codec=best_audio.ext.upper(), size=size,
            ))
    return rows


def _clean_error(exc: BaseException) -> str:
    msg = _ANSI.sub("", str(exc)).strip()
    msg = re.sub(r"^(ERROR:\s*)+", "", msg)
    return msg.splitlines()[-1] if msg else type(exc).__name__


# --------------------------------------------------------------------------- #
# Runtime
# --------------------------------------------------------------------------- #


def _cancel_exc() -> type:
    from yt_dlp.utils import DownloadCancelled

    class _Cancelled(DownloadCancelled):
        msg = "cancelled by FetchX"

    return _Cancelled


@dataclass(slots=True)
class _Job:
    rec: DownloadRecord
    cancel: threading.Event = field(default_factory=threading.Event)
    runner: Optional["asyncio.Task[None]"] = None
    ydl: Any = None
    files: dict[str, tuple[int, int]] = field(default_factory=dict)  # filename -> (downloaded, total)
    speed: float = 0.0
    eta: Optional[float] = None
    note: str = ""
    expected_total: int = 0
    final_paths: list[str] = field(default_factory=list)

    def downloaded(self) -> int:
        return sum(d for d, _ in self.files.values())

    def total(self) -> int:
        known = sum(t for _, t in self.files.values())
        return max(self.expected_total, known)


class VideoGrabber:
    """yt-dlp backed counterpart of :class:`DownloadEngine` for ``kind="video"`` rows."""

    def __init__(self, db: Database, config: Optional[GrabberConfig] = None) -> None:
        self.db = db
        self.config = config or GrabberConfig()
        self.global_limit = 0  # bytes/s shared by active grabs; set by the queue manager
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._jobs: dict[int, _Job] = {}
        self._zombies: dict[int, asyncio.Event] = {}  # worker threads that outlived a pause
        self._listeners: list[Listener] = []
        self._Cancelled: Optional[type] = None

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()

    async def close(self) -> None:
        await self.stop_all()

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _emit(self, kind: str, download_id: int, snapshot: Optional[Snapshot] = None) -> None:
        if not self._listeners:
            return
        event = EngineEvent(kind, download_id, snapshot)
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                log.exception("event listener failed")

    @property
    def ffmpeg(self) -> Optional[str]:
        return find_ffmpeg(self.db.get_setting("ffmpeg_location") or "")

    # ------------------------------------------------------------------ probe

    def _base_opts(self, headers: Optional[dict[str, str]]) -> dict[str, Any]:
        cfg = self.config
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": cfg.socket_timeout,
            "retries": cfg.retries,
            "noplaylist": True,
            "logger": _QuietLogger(),
        }
        if headers:
            opts["http_headers"] = dict(headers)
        if cfg.proxy is not None:
            opts["proxy"] = cfg.proxy
        elif not cfg.trust_env:
            opts["proxy"] = ""
        if cfg.cookies_file and os.path.isfile(cfg.cookies_file):
            opts["cookiefile"] = cfg.cookies_file
        return opts

    async def probe(self, url: str, headers: Optional[dict[str, str]] = None) -> VideoInfo:
        """Inspect ``url`` without downloading. Raises :class:`VideoError`."""
        return await asyncio.to_thread(self._probe_blocking, url, headers)

    def _probe_blocking(self, url: str, headers: Optional[dict[str, str]]) -> VideoInfo:
        import yt_dlp

        opts = self._base_opts(headers)
        opts["skip_download"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except yt_dlp.utils.YoutubeDLError as exc:
            raise VideoError(_clean_error(exc)) from exc
        if info is None:
            raise VideoError("Nothing downloadable was found at this address")
        if info.get("_type") == "playlist":
            entries = [e for e in (info.get("entries") or []) if e]
            if len(entries) == 1:
                info = entries[0]
            else:
                raise VideoError(f"This address is a playlist with {len(entries) or 'several'} items")
        duration = float(info.get("duration") or 0)
        raw_formats = info.get("formats") or [info]
        formats = [parse_format(f, duration) for f in raw_formats if f.get("format_id") or f is info]
        if not formats:
            raise VideoError("No downloadable formats were found")
        have_ffmpeg = self.ffmpeg is not None
        return VideoInfo(
            url=url,
            title=str(info.get("title") or "video"),
            extractor=str(info.get("extractor_key") or info.get("extractor") or ""),
            duration=duration,
            uploader=str(info.get("uploader") or info.get("channel") or ""),
            thumbnail=str(info.get("thumbnail") or ""),
            is_live=bool(info.get("is_live")),
            formats=formats,
            choices=build_choices(formats, have_ffmpeg),
            ffmpeg=have_ffmpeg,
        )

    async def list_playlist(self, url: str, headers: Optional[dict[str, str]] = None) -> list[PlaylistEntry]:
        def work() -> list[PlaylistEntry]:
            import yt_dlp

            opts = self._base_opts(headers)
            opts.update(extract_flat="in_playlist", noplaylist=False, skip_download=True)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
            except yt_dlp.utils.YoutubeDLError as exc:
                raise VideoError(_clean_error(exc)) from exc
            out = []
            for e in (info or {}).get("entries") or []:
                if e and (e.get("url") or e.get("webpage_url")):
                    out.append(PlaylistEntry(str(e.get("title") or e.get("id") or ""), str(e.get("webpage_url") or e["url"])))
            return out

        return await asyncio.to_thread(work)

    # --------------------------------------------------------------- add / control

    async def add(
        self,
        url: str,
        *,
        choice: Optional[FormatChoice] = None,
        info: Optional[VideoInfo] = None,
        title: str = "",
        save_dir: Optional[str] = None,
        filename: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        speed_limit: int = 0,
        queue_id: Optional[int] = None,
        category: str = "",
        extra: Optional[dict[str, Any]] = None,
        start: bool = True,
    ) -> int:
        """Register a video download. Without ``choice`` the best quality is used."""
        directory = os.path.abspath(save_dir or self._download_dir())
        os.makedirs(directory, exist_ok=True)
        title = title or (info.title if info else "") or "video"
        container = choice.container if choice and choice.container else "mp4"
        if choice and choice.kind == "audio":
            container = choice.audio_codec or "m4a"
        stem = sanitize_filename(os.path.splitext(filename)[0] if filename else title)
        provisional = unique_name(
            directory, f"{stem}.{container}",
            taken=self.db.names_in_use(directory),
        )
        meta: dict[str, Any] = {
            "selector": choice.selector if choice else "bv*+ba/b",
            "container": container if not (choice and choice.kind == "audio") else "",
            "audio_codec": choice.audio_codec if choice else "",
            "needs_ffmpeg": bool(choice.needs_ffmpeg) if choice else True,
            "title": title,
            "stem": os.path.splitext(provisional)[0] if filename else "",
            **(extra or {}),
        }
        download_id = self.db.add_download(
            url, provisional, directory,
            kind="video", category=category or ("Music" if choice and choice.kind == "audio" else "Video"),
            headers=dict(headers or {}), speed_limit=speed_limit, queue_id=queue_id,
            total_size=choice.size if choice and choice.size else UNKNOWN_SIZE,
            filename_locked=bool(filename), extra=meta, status=Status.PAUSED,
        )
        rec = self.db.get_download(download_id)
        assert rec is not None
        self._emit("added", download_id, self._snapshot_for(rec))
        if start:
            await self.start_download(download_id)
        return download_id

    def _download_dir(self) -> str:
        return self.db.get_setting("download_dir") or os.path.join(os.path.expanduser("~"), "Downloads")

    async def start_download(self, download_id: int) -> None:
        rec = self.db.get_download(download_id)
        if rec is None or rec.status == Status.COMPLETED or download_id in self._jobs:
            return
        self._set_status(rec, Status.QUEUED)
        job = _Job(rec)
        self._jobs[download_id] = job
        job.runner = asyncio.create_task(self._run(job), name=f"fetchx-video-{download_id}")
        job.runner.add_done_callback(lambda _t, i=download_id, j=job: self._jobs.get(i) is j and self._jobs.pop(i, None))

    async def start_all(self) -> None:
        for rec in self.db.list_downloads(
            statuses=[Status.PAUSED, Status.QUEUED, Status.ERROR, Status.EXPIRED], kind="video"
        ):
            await self.start_download(rec.id)

    async def pause(self, download_id: int) -> None:
        job = self._jobs.get(download_id)
        if job is None:
            return
        job.cancel.set()
        if job.runner:
            job.runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await job.runner

    async def stop_all(self) -> None:
        await asyncio.gather(*(self.pause(i) for i in list(self._jobs)))

    async def remove(self, download_id: int, *, delete_file: bool = False) -> None:
        await self.pause(download_id)
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        self.db.delete_download(download_id)
        if delete_file:
            with contextlib.suppress(OSError):
                if rec.status == Status.COMPLETED:
                    os.remove(rec.path)
        self._emit("removed", download_id)

    def set_download_limit(self, download_id: int, bytes_per_second: int) -> None:
        self.db.update_download(download_id, speed_limit=max(0, int(bytes_per_second)))
        self.apply_limits()

    def set_global_limit(self, bytes_per_second: int) -> None:
        self.global_limit = max(0, int(bytes_per_second))
        self.apply_limits()

    def apply_limits(self) -> None:
        """Push rate limits into running yt-dlp instances (it re-reads them continuously)."""
        active = max(1, len(self._jobs))
        for job in self._jobs.values():
            if job.ydl is None:
                continue
            per = self.db.get_download(job.rec.id)
            own = per.speed_limit if per else 0
            shared = self.global_limit // active if self.global_limit else 0
            limits = [x for x in (own, shared) if x > 0]
            job.ydl.params["ratelimit"] = min(limits) if limits else None

    # ------------------------------------------------------------ introspection

    @property
    def total_speed(self) -> float:
        return sum(j.speed for j in self._jobs.values())

    @property
    def active_ids(self) -> list[int]:
        return list(self._jobs)

    def snapshot(self, download_id: int) -> Optional[Snapshot]:
        job = self._jobs.get(download_id)
        rec = job.rec if job else self.db.get_download(download_id)
        return self._snapshot_for(rec, job) if rec else None

    def _snapshot_for(self, rec: DownloadRecord, job: Optional[_Job] = None) -> Snapshot:
        job = job or self._jobs.get(rec.id)
        if job is not None and job.files:
            downloaded, total = job.downloaded(), job.total() or UNKNOWN_SIZE
        else:
            downloaded, total = rec.downloaded, rec.total_size
        chunks = ((0, total - 1, min(downloaded, total)),) if total > 0 else ()
        return Snapshot(
            rec.id, rec.status, rec.filename, downloaded, total,
            job.speed if job else 0.0, job.eta if job else None, chunks,
            1 if job and rec.status == Status.DOWNLOADING else 0,
            job.note if job else "", rec.error,
        )

    def _set_status(self, rec: DownloadRecord, status: Status, error: str = "") -> None:
        rec.status = status
        rec.error = error
        changes: dict[str, Any] = {"status": status, "error": error}
        if status == Status.CONNECTING:
            rec.last_try = time.time()
            changes["last_try"] = rec.last_try
        self.db.update_download(rec.id, **changes)
        self._emit("status", rec.id, self._snapshot_for(rec))

    # ----------------------------------------------------------------- the job

    async def _run(self, job: _Job) -> None:
        rec = job.rec
        reporter: Optional["asyncio.Task[None]"] = None
        try:
            zombie = self._zombies.get(rec.id)
            if zombie is not None:  # an earlier, paused run is still winding down
                await zombie.wait()
            job.expected_total = rec.total_size if rec.total_size > 0 else 0
            self._set_status(rec, Status.CONNECTING)
            done = asyncio.Event()
            self._zombies[rec.id] = done
            reporter = asyncio.create_task(self._report_loop(job))
            loop = asyncio.get_running_loop()

            def work() -> list[str]:
                try:
                    return self._download_blocking(job)
                finally:
                    loop.call_soon_threadsafe(done.set)

            paths = await asyncio.to_thread(work)
            await self._finish(job, paths)
        except asyncio.CancelledError:
            job.cancel.set()
            self._set_status(rec, Status.PAUSED)
            raise
        except VideoError as exc:
            self._set_status(rec, Status.ERROR, str(exc))
        except Exception as exc:
            if self._Cancelled is not None and isinstance(exc, self._Cancelled):
                self._set_status(rec, Status.PAUSED)
            else:
                log.exception("video download %s failed", rec.id)
                self._set_status(rec, Status.ERROR, _clean_error(exc))
        finally:
            if reporter:
                reporter.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reporter
            job.speed = 0.0
            ev = self._zombies.get(rec.id)
            if ev is not None and ev.is_set():
                self._zombies.pop(rec.id, None)

    async def _finish(self, job: _Job, paths: list[str]) -> None:
        rec = job.rec
        path = next((p for p in reversed(paths) if os.path.isfile(p)), "")
        if not path:
            raise VideoError("The download finished but no output file was produced")
        size = os.path.getsize(path)
        rec.save_dir, rec.filename = os.path.split(path)
        rec.downloaded = rec.total_size = size
        rec.finished_at = time.time()
        self.db.update_download(
            rec.id, save_dir=rec.save_dir, filename=rec.filename, downloaded=size,
            total_size=size, finished_at=rec.finished_at,
        )
        self._set_status(rec, Status.COMPLETED)

    async def _report_loop(self, job: _Job) -> None:
        cfg = self.config
        last_db = 0.0
        while True:
            await asyncio.sleep(cfg.sample_interval)
            if job.files:
                if job.rec.status == Status.CONNECTING:
                    self._set_status(job.rec, Status.DOWNLOADING)
                job.rec.downloaded = job.downloaded()
                if time.monotonic() - last_db >= cfg.db_interval:
                    last_db = time.monotonic()
                    changes: dict[str, Any] = {"downloaded": job.rec.downloaded}
                    if job.total() > 0:
                        changes["total_size"] = job.rec.total_size = job.total()
                    self.db.update_download(job.rec.id, **changes)
            self._emit("progress", job.rec.id, self._snapshot_for(job.rec, job))

    # -- runs on a worker thread

    def _download_blocking(self, job: _Job) -> list[str]:
        import yt_dlp

        rec = job.rec
        meta = rec.extra
        self._Cancelled = self._Cancelled or _cancel_exc()
        cancelled_exc = self._Cancelled
        ffmpeg = self.ffmpeg
        if meta.get("needs_ffmpeg") and not ffmpeg:
            raise VideoError(
                "FFmpeg was not found. Install it (winget install Gyan.FFmpeg) or put ffmpeg.exe next to FetchX.exe."
            )

        def progress(d: dict[str, Any]) -> None:
            if job.cancel.is_set():
                raise cancelled_exc()
            name = d.get("filename") or (d.get("info_dict") or {}).get("filepath") or "?"
            if d.get("status") == "downloading":
                done = int(d.get("downloaded_bytes") or 0)
                total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
                job.files[name] = (done, max(total, done))
                job.speed = float(d.get("speed") or 0)
                job.eta = d.get("eta")
                job.note = ""
            elif d.get("status") == "finished":
                size = int(d.get("total_bytes") or d.get("downloaded_bytes") or 0)
                job.files[name] = (size, size)

        def pp_hook(d: dict[str, Any]) -> None:
            if job.cancel.is_set():
                raise cancelled_exc()
            if d.get("status") == "started":
                kind = d.get("postprocessor", "")
                job.note = "Merging audio and video…" if "Merger" in kind else "Converting…"
                job.speed = 0.0

        stem = meta.get("stem") or "%(title).150B [%(id)s]"
        opts = self._base_opts(rec.headers)
        opts.update(
            format=meta.get("selector") or "bv*+ba/b",
            outtmpl=os.path.join(rec.save_dir, f"{stem}.%(ext)s"),
            continuedl=True,
            windowsfilenames=True,
            progress_hooks=[progress],
            postprocessor_hooks=[pp_hook],
            post_hooks=[job.final_paths.append],
            http_chunk_size=self.config.http_chunk_size,
            concurrent_fragment_downloads=max(
                1, min(self.config.max_fragment_threads, rec.connections or int(self.db.get_setting("max_connections") or 8))
            ),
            fragment_retries=self.config.retries,
        )
        if ffmpeg:
            opts["ffmpeg_location"] = ffmpeg
        if meta.get("container"):
            opts["merge_output_format"] = meta["container"]
        if meta.get("audio_codec"):
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": meta["audio_codec"], "preferredquality": "192"}
            ]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                job.ydl = ydl
                self.apply_limits_threadsafe()
                info = ydl.extract_info(rec.url, download=True)
                if info is None:
                    raise VideoError("Nothing was downloaded")
                paths = list(job.final_paths)
                for d in info.get("requested_downloads") or []:
                    if d.get("filepath"):
                        paths.append(d["filepath"])
                if not paths:
                    with contextlib.suppress(Exception):
                        paths.append(ydl.prepare_filename(info))
                return paths
        except cancelled_exc:
            raise
        except yt_dlp.utils.YoutubeDLError as exc:
            if job.cancel.is_set():
                raise cancelled_exc() from exc
            raise VideoError(_clean_error(exc)) from exc

    def apply_limits_threadsafe(self) -> None:
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.apply_limits)


class _QuietLogger:
    """Swallow yt-dlp's console output; keep it at debug level for diagnostics."""

    def debug(self, msg: str) -> None:
        log.debug("%s", msg)

    def info(self, msg: str) -> None:
        log.debug("%s", msg)

    def warning(self, msg: str) -> None:
        log.debug("yt-dlp warning: %s", msg)

    def error(self, msg: str) -> None:
        log.debug("yt-dlp error: %s", msg)
