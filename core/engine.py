"""FetchX download engine.

Multi-connection HTTP downloader built on ``asyncio`` + ``aiohttp``.

Highlights
----------
* HEAD probe (with ranged-GET fallback) for size / range support / filename.
* The file is split into up to 32 byte ranges that download concurrently into
  one pre-allocated ``.part`` file (random-access writes -> no merge step).
* **Dynamic segmentation**: when a connection finishes, it steals half of the
  largest remaining range from the slowest-looking connection.
* **Crash-safe resume**: chunk offsets are checkpointed to SQLite after the
  data file has been fsynced, so persisted offsets never exceed durable data.
* Exponential backoff with jitter, ``Retry-After`` support, ETag / total-size
  consistency checks, and an expired-link flow (``refresh_url`` / callback).
* Token-bucket throttling, global and per download.

All public ``DownloadEngine`` coroutines must run on the engine's event loop. GUI code
running on another thread should go through :class:`EngineRunner`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import os
import queue as thread_queue
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Coroutine, Optional, TypeVar
from urllib.parse import urlsplit

import aiohttp
from multidict import CIMultiDict

from .database import UNKNOWN_SIZE, Database, DownloadRecord, Status
from .utils import (
    TokenBucket,
    categorize,
    guess_filename,
    plan_segments,
    sanitize_filename,
    unique_name,
    validate_partition,
)

log = logging.getLogger("fetchx.engine")

KiB = 1024
MiB = 1024 * KiB
MAX_CONNECTIONS = 32
READ_SIZE = 128 * KiB
WRITER_MAX_INFLIGHT = 16 * MiB
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 FetchX/1.0"
)
RETRYABLE_HTTP = {408, 425, 429}
EXPIRED_HTTP = {401, 403, 404, 410}

T = TypeVar("T")


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class FetchError(Exception):
    """Base class for engine errors."""


class HttpError(FetchError):
    def __init__(self, status: int, reason: str = "", retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status} {reason}".strip())
        self.status = status
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status in RETRYABLE_HTTP or self.status >= 500


class LinkExpired(HttpError):
    """The server rejected the URL (401/403/404/410) - the link needs refreshing."""


class RestartRequired(FetchError):
    """Partial data can no longer be trusted (file changed / Range ignored)."""

    def __init__(self, reason: str, *, range_problem: bool = False) -> None:
        super().__init__(reason)
        self.range_problem = range_problem


class DiskError(FetchError):
    pass


class TransferError(FetchError):
    pass


# --------------------------------------------------------------------------- #
# Configuration, results, events
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class EngineConfig:
    """Runtime tunables. User-facing values (download folder, connection count,
    speed limit) live in the database settings; ``None``/empty means "ask the DB"."""

    connections: Optional[int] = None  # 1..32; None -> setting "max_connections"
    max_active: Optional[int] = None  # None -> setting "max_active_downloads"
    max_retries: int = 10  # consecutive failed attempts per connection
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    min_chunk_size: int = 256 * KiB  # never split the initial layout below this
    min_split_size: int = 1 * MiB  # steal only if >= 2x this remains in a range
    connect_timeout: float = 20.0
    read_timeout: float = 45.0
    checkpoint_interval: float = 1.0
    sample_interval: float = 0.5  # speed sampling / progress event cadence
    user_agent: str = DEFAULT_USER_AGENT
    proxy: Optional[str] = None
    verify_ssl: bool = True
    trust_env: bool = True  # honour HTTP(S)_PROXY / system proxy settings


@dataclass(slots=True)
class ProbeResult:
    url: str
    final_url: str
    size: int  # UNKNOWN_SIZE if the server did not say
    accept_ranges: bool
    filename: str
    etag: str = ""
    last_modified: str = ""
    content_type: str = ""


@dataclass(slots=True)
class RefreshResult:
    url: str
    headers: Optional[dict[str, str]] = None  # None = keep the old headers


@dataclass(slots=True)
class Snapshot:
    id: int
    status: Status
    filename: str
    downloaded: int
    total: int
    speed: float  # bytes/s over the last few seconds
    eta: Optional[float]  # seconds, None if unknown
    chunks: tuple[tuple[int, int, int], ...]  # (start, end, pos) - for the chunk visualizer
    connections: int
    note: str = ""  # transient info, e.g. "Retrying (3/10)"
    error: str = ""


@dataclass(slots=True)
class EngineEvent:
    kind: str  # added | status | progress | updated | removed
    download_id: int
    snapshot: Optional[Snapshot] = None


RefreshCallback = Callable[[DownloadRecord], Awaitable[Optional[RefreshResult]]]
Listener = Callable[[EngineEvent], None]


# --------------------------------------------------------------------------- #
# Disk writer (dedicated thread; os.pwrite does not exist on Windows)
# --------------------------------------------------------------------------- #


class _FileWriter:
    """Serialises random-access writes on one background thread.

    ``wait_space`` gives backpressure, ``put`` is a synchronous enqueue (so the
    caller can update chunk offsets atomically with it) and ``flush`` is a
    barrier: when it returns every byte queued before the call is fsynced.
    """

    def __init__(self, path: str, size: int, loop: asyncio.AbstractEventLoop) -> None:
        self.path = path
        self._loop = loop
        self._q: thread_queue.SimpleQueue = thread_queue.SimpleQueue()
        self._inflight = 0
        self._space = asyncio.Event()
        self._space.set()
        self._error: Optional[DiskError] = None
        try:
            mode = "r+b" if os.path.exists(path) else "w+b"
            self._file = open(path, mode, buffering=0)
            if size > 0 and os.fstat(self._file.fileno()).st_size != size:
                self._file.truncate(size)
        except OSError as exc:
            raise DiskError(f"Cannot open {path}: {exc}") from exc
        self._thread = threading.Thread(target=self._run, name="fetchx-writer", daemon=True)
        self._thread.start()

    # -- loop-thread API

    async def wait_space(self) -> None:
        while self._inflight >= WRITER_MAX_INFLIGHT:
            if self._error:
                break
            self._space.clear()
            await self._space.wait()
        if self._error:
            raise self._error

    def put(self, offset: int, data: bytes) -> None:
        if self._error:
            raise self._error
        self._inflight += len(data)
        self._q.put((offset, data))

    async def flush(self) -> None:
        if self._error:
            raise self._error
        fut: asyncio.Future[None] = self._loop.create_future()
        self._q.put(("barrier", fut))
        await fut

    async def close(self) -> None:
        self._q.put(None)
        await self._loop.run_in_executor(None, self._thread.join)

    # -- writer thread

    def _release(self, nbytes: int) -> None:
        self._inflight -= nbytes
        if self._inflight < WRITER_MAX_INFLIGHT:
            self._space.set()

    def _resolve(self, fut: "asyncio.Future[None]", exc: Optional[BaseException]) -> None:
        if fut.done():
            return
        fut.set_exception(exc) if exc else fut.set_result(None)

    def _run(self) -> None:
        f = self._file
        try:
            while True:
                item = self._q.get()
                if item is None:
                    break
                head, payload = item
                if head == "barrier":
                    exc: Optional[BaseException] = self._error
                    if exc is None:
                        try:
                            os.fsync(f.fileno())
                        except OSError as e:
                            exc = self._error = DiskError(f"Disk error: {e}")
                    self._call(self._resolve, payload, exc)
                    continue
                nbytes = len(payload)
                if self._error is None:
                    try:
                        f.seek(head)
                        view = memoryview(payload)
                        while view:
                            written = f.write(view)
                            view = view[written:]
                    except OSError as e:
                        self._error = DiskError(f"Disk error: {e}")
                self._call(self._release, nbytes)
        finally:
            with contextlib.suppress(OSError):
                f.close()

    def _call(self, fn: Callable, *args) -> None:
        try:
            self._loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:  # loop already closed during shutdown
            pass


# --------------------------------------------------------------------------- #
# Runtime task state
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Chunk:
    idx: int
    start: int
    end: int  # inclusive; -1 = size unknown (stream until EOF)
    pos: int
    busy: bool = False
    finished: bool = False  # set on EOF for unknown-size streams

    @property
    def done(self) -> bool:
        return self.finished or (self.end >= 0 and self.pos > self.end)

    @property
    def remaining(self) -> int:
        return 0 if self.done else (self.end + 1 - self.pos if self.end >= 0 else 1 << 62)


@dataclass(slots=True)
class _Task:
    rec: DownloadRecord
    limiter: TokenBucket
    runner: Optional["asyncio.Task[None]"] = None
    chunks: list[_Chunk] = field(default_factory=list)
    unassigned: deque[_Chunk] = field(default_factory=deque)
    writer: Optional[_FileWriter] = None
    received: int = 0  # bytes received by this task this session (monotonic)
    samples: deque[tuple[float, int]] = field(default_factory=deque)
    speed: float = 0.0
    note: str = ""
    last_error: str = ""
    next_idx: int = 0
    restarts: int = 0
    refreshes: int = 0
    live_workers: int = 0

    def downloaded(self) -> int:
        return sum(max(0, min(c.pos, c.end + 1 if c.end >= 0 else c.pos) - c.start) for c in self.chunks)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        return max(0.0, min(float(value), 600.0))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# The engine
# --------------------------------------------------------------------------- #


class DownloadEngine:
    def __init__(
        self,
        db: Database,
        config: Optional[EngineConfig] = None,
        *,
        refresh_callback: Optional[RefreshCallback] = None,
    ) -> None:
        self.db = db
        self.config = config or EngineConfig()
        self.refresh_callback = refresh_callback
        # Optional (rec, probed_filename) -> (save_dir, category) used to re-route a file once
        # the real name is known (the URL often has no extension). Return None to keep as is.
        self.path_resolver: Optional[Callable[[DownloadRecord, str], Optional[tuple[str, str]]]] = None
        self.global_limiter = TokenBucket(int(db.get_setting("global_speed_limit") or 0))
        self._session: Optional[aiohttp.ClientSession] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: dict[int, _Task] = {}
        self._pending: list[int] = []
        self._listeners: list[Listener] = []
        self._closing = False

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Create the HTTP session and mark downloads left over from a crash as paused."""
        self._loop = asyncio.get_running_loop()
        cfg = self.config
        connector = aiohttp.TCPConnector(
            limit=0, limit_per_host=0, ttl_dns_cache=300, ssl=None if cfg.verify_ssl else False
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(
                total=None, connect=cfg.connect_timeout, sock_read=cfg.read_timeout
            ),
            auto_decompress=False,  # we want the exact bytes the server sent
            cookie_jar=aiohttp.DummyCookieJar(),  # cookies only come from the record
            trust_env=cfg.trust_env,
        )
        self.db.recover_interrupted()

    async def close(self) -> None:
        """Pause everything, flush state to disk and release resources."""
        self._closing = True
        await self.stop_all()
        if self._session:
            await self._session.close()
            self._session = None

    # -- effective settings (config overrides, otherwise the DB settings)

    def _default_connections(self) -> int:
        return self.config.connections or int(self.db.get_setting("max_connections") or 8)

    def _conns(self, rec: DownloadRecord) -> int:
        return max(1, min(MAX_CONNECTIONS, rec.connections or self._default_connections()))

    def _max_active(self) -> int:
        return max(1, self.config.max_active or int(self.db.get_setting("max_active_downloads") or 4))

    def _download_dir(self) -> str:
        return self.db.get_setting("download_dir") or os.path.join(os.path.expanduser("~"), "Downloads")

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

    # -------------------------------------------------------------- public API

    async def probe(self, url: str, headers: Optional[dict[str, str]] = None) -> ProbeResult:
        """Inspect a URL without downloading it (used by the Add URL dialog)."""
        return await self._probe(url, headers or {})

    async def add(
        self,
        url: str,
        *,
        save_dir: Optional[str] = None,
        filename: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        connections: int = 0,
        speed_limit: int = 0,
        queue_id: Optional[int] = None,
        category: str = "",
        description: str = "",
        kind: str = "http",
        extra: Optional[dict] = None,
        probe: Optional[ProbeResult] = None,
        start: bool = True,
    ) -> int:
        url = url.strip()
        if urlsplit(url).scheme.lower() not in ("http", "https"):
            raise ValueError(f"Unsupported URL: {url!r}")
        directory = os.path.abspath(save_dir or self._download_dir())
        os.makedirs(directory, exist_ok=True)
        locked = filename is not None
        name = sanitize_filename(filename) if filename else (
            probe.filename if probe else guess_filename(url)
        )
        name = self._unique_filename(directory, name, 0)
        fields: dict = dict(
            category=category or categorize(name),
            description=description,
            headers=dict(headers or {}),
            connections=connections,
            speed_limit=speed_limit,
            queue_id=queue_id,
            kind=kind,
            extra=dict(extra or {}),
            filename_locked=locked or probe is not None,
            status=Status.PAUSED,
        )
        if probe:
            fields.update(
                total_size=probe.size,
                accepts_ranges=bool(probe.accept_ranges and probe.size > 0),
                etag=probe.etag,
                last_modified=probe.last_modified,
                content_type=probe.content_type,
            )
        download_id = self.db.add_download(url, name, directory, **fields)
        rec = self.db.get_download(download_id)
        assert rec is not None
        self._emit("added", download_id, self._snapshot_for(rec))
        if start:
            await self.start_download(download_id)
        return download_id

    async def start_download(self, download_id: int) -> None:
        rec = self.db.get_download(download_id)
        if rec is None or rec.status == Status.COMPLETED:
            return
        if download_id in self._tasks or download_id in self._pending:
            return
        self._set_record_status(rec, Status.QUEUED)
        self._pending.append(download_id)
        self._dispatch()

    async def start_all(self) -> None:
        for rec in self.db.list_downloads(
            statuses=[Status.PAUSED, Status.QUEUED, Status.ERROR, Status.EXPIRED]
        ):
            await self.start_download(rec.id)

    async def pause(self, download_id: int) -> None:
        if download_id in self._pending:
            self._pending.remove(download_id)
            rec = self.db.get_download(download_id)
            if rec:
                self._set_record_status(rec, Status.PAUSED)
        task = self._tasks.get(download_id)
        if task and task.runner:
            task.runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task.runner

    async def stop_all(self) -> None:
        for download_id in list(self._pending):
            await self.pause(download_id)
        await asyncio.gather(*(self.pause(i) for i in list(self._tasks)))

    async def remove(self, download_id: int, *, delete_file: bool = False) -> None:
        await self.pause(download_id)
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        self.db.delete_download(download_id)
        for path in (rec.part_path, rec.path if delete_file and rec.status == Status.COMPLETED else None):
            if path:
                with contextlib.suppress(OSError):
                    os.remove(path)
        self._emit("removed", download_id)

    async def refresh_url(
        self,
        download_id: int,
        new_url: str,
        headers: Optional[dict[str, str]] = None,
        *,
        resume: bool = True,
        allow_size_change: bool = False,
    ) -> None:
        """"Refresh Download Address": point an existing download at a new link.

        Progress is kept when the new link serves a file of the same size.
        """
        await self.pause(download_id)
        rec = self.db.get_download(download_id)
        if rec is None:
            raise KeyError(download_id)
        new_headers = dict(headers) if headers is not None else rec.headers
        probe = await self._probe(new_url, new_headers)
        has_progress = rec.downloaded > 0 or bool(self.db.load_chunks(download_id))
        size_changed = (
            rec.total_size != UNKNOWN_SIZE and probe.size != UNKNOWN_SIZE and probe.size != rec.total_size
        )
        if has_progress and size_changed and not allow_size_change:
            raise FetchError(
                f"The new link serves a file of a different size ({probe.size} vs {rec.total_size} bytes)."
            )
        changes: dict = {"url": new_url, "headers": new_headers, "error": "", "status": Status.PAUSED}
        if size_changed or (has_progress and probe.size == UNKNOWN_SIZE):
            self.db.clear_chunks(download_id)
            with contextlib.suppress(OSError):
                os.remove(rec.part_path)
            changes.update(downloaded=0, total_size=probe.size, accepts_ranges=probe.accept_ranges)
        if probe.etag:
            changes["etag"] = probe.etag
        self.db.update_download(download_id, **changes)
        self._emit("updated", download_id, self.snapshot(download_id))
        if resume:
            await self.start_download(download_id)

    # speed limiting -------------------------------------------------------

    def set_global_limit(self, bytes_per_second: int) -> None:
        rate = max(0, int(bytes_per_second))
        self.db.set_setting("global_speed_limit", rate)
        self.global_limiter.set_rate(rate)

    def set_download_limit(self, download_id: int, bytes_per_second: int) -> None:
        rate = max(0, int(bytes_per_second))
        self.db.update_download(download_id, speed_limit=rate)
        task = self._tasks.get(download_id)
        if task:
            task.limiter.set_rate(rate)

    def set_connections(self, download_id: int, connections: int) -> None:
        """Takes effect the next time the download starts."""
        self.db.update_download(download_id, connections=max(0, min(MAX_CONNECTIONS, connections)))

    # introspection ---------------------------------------------------------

    @property
    def total_speed(self) -> float:
        return sum(t.speed for t in self._tasks.values())

    @property
    def active_ids(self) -> list[int]:
        return list(self._tasks)

    def snapshot(self, download_id: int) -> Optional[Snapshot]:
        task = self._tasks.get(download_id)
        rec = task.rec if task else self.db.get_download(download_id)
        return self._snapshot_for(rec, task) if rec else None

    def _snapshot_for(self, rec: DownloadRecord, task: Optional[_Task] = None) -> Snapshot:
        task = task or self._tasks.get(rec.id)
        if task:
            chunks = tuple((c.start, c.end, c.pos) for c in sorted(task.chunks, key=lambda c: c.start))
            downloaded = task.downloaded()
            speed = task.speed
            note = task.note
            conns = task.live_workers
        else:
            chunks = tuple((c.start, c.end, c.pos) for c in self.db.load_chunks(rec.id))
            downloaded = rec.downloaded
            speed = 0.0
            note = ""
            conns = 0
        total = rec.total_size
        eta = None
        if speed > 1 and total > 0:
            eta = max(0.0, (total - downloaded) / speed)
        return Snapshot(
            rec.id, rec.status, rec.filename, downloaded, total, speed, eta, chunks, conns, note, rec.error
        )

    # ------------------------------------------------------------- scheduling

    def _dispatch(self) -> None:
        if self._closing:
            return
        while self._pending and len(self._tasks) < self._max_active():
            download_id = self._pending.pop(0)
            rec = self.db.get_download(download_id)
            if rec is None:
                continue
            task = _Task(rec, TokenBucket(rec.speed_limit))
            self._tasks[download_id] = task
            task.runner = asyncio.create_task(self._run(task), name=f"fetchx-dl-{download_id}")
            task.runner.add_done_callback(lambda _f, t=task: self._on_task_done(t))

    def _on_task_done(self, task: _Task) -> None:
        self._tasks.pop(task.rec.id, None)
        self._dispatch()

    def _set_record_status(self, rec: DownloadRecord, status: Status, error: str = "") -> None:
        rec.status = status
        rec.error = error
        changes: dict = {"status": status, "error": error}
        if status == Status.CONNECTING:
            rec.last_try = time.time()
            changes["last_try"] = rec.last_try
        self.db.update_download(rec.id, **changes)
        self._emit("status", rec.id, self._snapshot_for(rec))

    # ------------------------------------------------------------- HTTP helpers

    def _headers(self, extra: dict[str, str], **more: str) -> CIMultiDict:
        headers: CIMultiDict[str] = CIMultiDict(
            {"User-Agent": self.config.user_agent, "Accept": "*/*", "Accept-Encoding": "identity"}
        )
        headers.update(extra)
        headers.update(more)
        headers["Accept-Encoding"] = "identity"  # ranges + byte-exactness require it
        return headers

    @staticmethod
    def _http_error(resp: aiohttp.ClientResponse) -> HttpError:
        retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
        cls = LinkExpired if resp.status in EXPIRED_HTTP else HttpError
        return cls(resp.status, resp.reason or "", retry_after)

    async def _probe(self, url: str, headers: dict[str, str]) -> ProbeResult:
        assert self._session is not None, "DownloadEngine.start() was not awaited"
        session, proxy = self._session, self.config.proxy
        timeout = aiohttp.ClientTimeout(total=30)
        base = self._headers(headers)

        # 1) HEAD
        try:
            async with session.head(
                url, headers=base, allow_redirects=True, proxy=proxy, timeout=timeout
            ) as resp:
                if resp.status < 400:
                    size = resp.content_length if resp.content_length is not None else UNKNOWN_SIZE
                    ranges = resp.headers.get("Accept-Ranges", "").lower()
                    name = _name_from(resp, url)
                    ctype = resp.headers.get("Content-Type", "")
                    if size >= 0 and ranges == "bytes":
                        return ProbeResult(
                            url, str(resp.url), size, True, name,
                            _strong_etag(resp.headers.get("ETag", "")),
                            resp.headers.get("Last-Modified", ""), ctype,
                        )
                    if ranges == "none" and size >= 0:
                        return ProbeResult(
                            url, str(resp.url), size, False, name,
                            _strong_etag(resp.headers.get("ETag", "")),
                            resp.headers.get("Last-Modified", ""), ctype,
                        )
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass  # many servers reject HEAD; fall through to a ranged GET

        # 2) GET bytes=0-0 : reveals range support, and the real size via Content-Range
        async with session.get(
            url, headers=self._headers(headers, Range="bytes=0-0"),
            allow_redirects=True, proxy=proxy, timeout=timeout,
        ) as resp:
            if resp.status == 206:
                total = _content_range_total(resp.headers.get("Content-Range", ""))
                return ProbeResult(
                    url, str(resp.url), total if total is not None else UNKNOWN_SIZE,
                    total is not None, _name_from(resp, url),
                    _strong_etag(resp.headers.get("ETag", "")),
                    resp.headers.get("Last-Modified", ""), resp.headers.get("Content-Type", ""),
                )
            if resp.status == 200:
                size = resp.content_length if resp.content_length is not None else UNKNOWN_SIZE
                resp.close()  # do not read the body
                return ProbeResult(
                    url, str(resp.url), size, False,
                    _name_from(resp, url),
                    _strong_etag(resp.headers.get("ETag", "")),
                    resp.headers.get("Last-Modified", ""), resp.headers.get("Content-Type", ""),
                )
            raise self._http_error(resp)

    @staticmethod
    def _apply_probe(rec: DownloadRecord, probe: ProbeResult) -> None:
        rec.total_size = probe.size
        rec.accepts_ranges = bool(probe.accept_ranges and probe.size > 0)
        rec.etag = probe.etag
        rec.last_modified = probe.last_modified
        rec.content_type = probe.content_type

    def _unique_filename(self, directory: str, name: str, exclude_id: int) -> str:
        return unique_name(directory, name, taken=self.db.names_in_use(directory, exclude_id))

    # ----------------------------------------------------------- download task

    async def _run(self, task: _Task) -> None:
        rec = task.rec
        try:
            while True:
                try:
                    self._set_record_status(rec, Status.CONNECTING)
                    await self._prepare(task)
                    if task.chunks:
                        self._set_record_status(rec, Status.DOWNLOADING)
                        await self._transfer(task)
                    await self._finish(task)
                    return
                except RestartRequired as exc:
                    log.info("download %s restarting: %s", rec.id, exc)
                    await self._park(task)
                    task.restarts += 1
                    await self._reset_progress(task, force_single=exc.range_problem or task.restarts >= 3)
                except LinkExpired as exc:
                    await self._park(task)
                    if await self._try_refresh(task):
                        continue
                    status = Status.EXPIRED if rec.probed else Status.ERROR
                    self._set_record_status(rec, status, f"{exc} - link expired or rejected")
                    return
        except asyncio.CancelledError:
            await self._park(task)
            self._set_record_status(rec, Status.PAUSED)
            raise
        except DiskError as exc:
            await self._park(task)
            self._set_record_status(rec, Status.ERROR, str(exc))
        except (FetchError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            await self._park(task)
            self._set_record_status(rec, Status.ERROR, task.last_error or str(exc) or type(exc).__name__)
        except Exception as exc:  # a bug - keep the app alive and show the error
            log.exception("unexpected failure in download %s", rec.id)
            await self._park(task)
            self._set_record_status(rec, Status.ERROR, f"Internal error: {exc}")

    async def _try_refresh(self, task: _Task) -> bool:
        if self.refresh_callback is None or task.refreshes >= 3:
            return False
        task.refreshes += 1
        try:
            result = await self.refresh_callback(task.rec)
        except Exception:
            log.exception("refresh callback failed")
            return False
        if result is None:
            return False
        rec = task.rec
        rec.url = result.url
        if result.headers is not None:
            rec.headers = dict(result.headers)
        self.db.update_download(rec.id, url=rec.url, headers=rec.headers)
        return True

    async def _park(self, task: _Task) -> None:
        """Release the file handle; ``.part`` file and DB offsets stay for resume."""
        writer, task.writer = task.writer, None
        if writer:
            with contextlib.suppress(Exception):
                await writer.close()
        task.live_workers = 0
        task.speed = 0.0

    async def _reset_progress(self, task: _Task, *, force_single: bool) -> None:
        rec = task.rec
        self.db.clear_chunks(rec.id)
        with contextlib.suppress(OSError):
            os.remove(rec.part_path)
        task.chunks.clear()
        task.unassigned.clear()
        rec.downloaded = 0
        changes: dict = {"downloaded": 0}
        rec.accepts_ranges = False if force_single else None  # None -> re-probe, the file changed
        changes["accepts_ranges"] = rec.accepts_ranges
        self.db.update_download(rec.id, **changes)

    # -- preparation

    async def _prepare(self, task: _Task) -> None:
        rec = task.rec
        if not rec.probed:
            probe = await self._probe_with_retries(task)
            self._apply_probe(rec, probe)
            if not rec.filename_locked:
                routed = self.path_resolver(rec, probe.filename) if self.path_resolver else None
                if routed:
                    rec.save_dir, rec.category = routed
                    os.makedirs(rec.save_dir, exist_ok=True)
                rec.filename = self._unique_filename(rec.save_dir, probe.filename, rec.id)
                rec.category = rec.category or categorize(rec.filename)
            self.db.update_download(
                rec.id, save_dir=rec.save_dir,
                total_size=rec.total_size, accepts_ranges=rec.accepts_ranges, etag=rec.etag,
                last_modified=rec.last_modified, content_type=rec.content_type,
                filename=rec.filename, category=rec.category,
            )
        os.makedirs(rec.save_dir, exist_ok=True)
        loop = asyncio.get_running_loop()
        size = rec.total_size
        resumable = bool(rec.accepts_ranges) and size > 0

        saved = self.db.load_chunks(rec.id) if resumable else []
        chunks = self._validated_chunks(saved, size) if saved else None
        if chunks is not None and not _part_file_ok(rec.part_path, size):
            log.warning("download %s: .part file missing or wrong size, restarting", rec.id)
            chunks = None
        if chunks is None:
            chunks = self._initial_chunks(rec, size, resumable)
            self.db.clear_chunks(rec.id)
            with contextlib.suppress(OSError):
                os.remove(rec.part_path)

        task.chunks = chunks
        task.next_idx = max((c.idx for c in chunks), default=-1) + 1
        task.unassigned = deque(c for c in chunks if not c.done)
        for c in chunks:
            c.busy = False
        task.writer = _FileWriter(rec.part_path, size if size > 0 else 0, loop)
        rec.downloaded = task.downloaded()

    async def _probe_with_retries(self, task: _Task) -> ProbeResult:
        last: BaseException = FetchError("probe failed")
        for attempt in range(4):
            try:
                return await self._probe(task.rec.url, task.rec.headers)
            except HttpError as exc:
                if not exc.retryable:
                    raise
                last = exc
                delay = exc.retry_after or 0
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last = exc
                delay = 0
            await asyncio.sleep(max(delay, self._backoff(attempt + 1)))
        task.last_error = f"Cannot connect: {last}" if str(last) else "Cannot connect"
        raise TransferError(task.last_error)

    def _initial_chunks(self, rec: DownloadRecord, size: int, resumable: bool) -> list[_Chunk]:
        if size == 0:
            return []
        if size < 0 or not resumable:
            return [_Chunk(0, 0, size - 1 if size > 0 else -1, 0)]
        ranges = plan_segments(size, self._conns(rec), self.config.min_chunk_size)
        return [_Chunk(i, start, end, start) for i, (start, end) in enumerate(ranges)]

    @staticmethod
    def _validated_chunks(saved, size: int) -> Optional[list[_Chunk]]:
        """Return chunks if the saved layout exactly tiles [0, size); else None."""
        if not validate_partition([(c.start, c.end, c.pos) for c in saved], size):
            return None
        return [_Chunk(c.idx, c.start, c.end, c.pos) for c in sorted(saved, key=lambda c: c.start)]

    # -- transfer

    async def _transfer(self, task: _Task) -> None:
        rec = task.rec
        resumable = bool(rec.accepts_ranges) and rec.total_size > 0
        workers_wanted = self._conns(rec) if resumable else 1
        workers = [asyncio.create_task(self._worker(task)) for _ in range(workers_wanted)]
        checkpointer = asyncio.create_task(self._checkpoint_loop(task))
        reporter = asyncio.create_task(self._progress_loop(task))
        try:
            while True:
                for t in (*workers, checkpointer):
                    if t.done() and not t.cancelled() and t.exception():
                        raise t.exception()  # type: ignore[misc]
                waiting = {t for t in (*workers, checkpointer) if not t.done()}
                if not any(not w.done() for w in workers):
                    break
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            everything = [*workers, checkpointer, reporter]
            for t in everything:
                t.cancel()
            await asyncio.gather(*everything, return_exceptions=True)
            with contextlib.suppress(Exception):
                await self._checkpoint(task)
            task.speed = 0.0
        if any(not c.done for c in task.chunks):
            task.last_error = task.last_error or "Connection lost"
            raise TransferError(task.last_error)

    def _next_chunk(self, task: _Task) -> Optional[_Chunk]:
        if task.unassigned:
            return task.unassigned.popleft()
        return self._steal(task)

    def _steal(self, task: _Task) -> Optional[_Chunk]:
        """Split the busiest range in two; the thief takes the upper half."""
        rec = task.rec
        if not (rec.accepts_ranges and rec.total_size > 0):
            return None
        victim = max(
            (c for c in task.chunks if c.busy and c.end >= 0 and not c.done),
            key=lambda c: c.remaining,
            default=None,
        )
        if victim is None or victim.remaining < 2 * self.config.min_split_size:
            return None
        take = victim.remaining // 2
        split_at = victim.end - take + 1
        thief = _Chunk(task.next_idx, split_at, victim.end, split_at)
        task.next_idx += 1
        victim.end = split_at - 1  # the victim notices on its next read
        task.chunks.append(thief)
        return thief

    def _backoff(self, failures: int, retry_after: Optional[float] = None) -> float:
        cfg = self.config
        delay = min(cfg.backoff_max, cfg.backoff_base * (2 ** max(0, failures - 1)))
        delay *= random.uniform(0.75, 1.25)
        return max(delay, retry_after or 0.0)

    async def _worker(self, task: _Task) -> None:
        cfg = self.config
        task.live_workers += 1
        try:
            while True:
                chunk = self._next_chunk(task)
                if chunk is None:
                    return
                chunk.busy = True
                failures = 0
                try:
                    while not chunk.done:
                        before = chunk.pos
                        try:
                            await self._fetch(task, chunk)
                            if not chunk.done:  # clean EOF but range incomplete
                                raise TransferError("Connection closed early")
                        except asyncio.CancelledError:
                            raise
                        except (LinkExpired, RestartRequired, DiskError):
                            raise
                        except HttpError as exc:
                            if not exc.retryable:
                                task.last_error = str(exc)
                                raise
                            failures, retry_after = self._note_failure(task, chunk, before, failures, exc)
                            if failures > cfg.max_retries:
                                return self._give_up(task, chunk)
                            await asyncio.sleep(self._backoff(failures, exc.retry_after))
                        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, TransferError) as exc:
                            failures, _ = self._note_failure(task, chunk, before, failures, exc)
                            if failures > cfg.max_retries:
                                return self._give_up(task, chunk)
                            await asyncio.sleep(self._backoff(failures))
                        else:
                            failures = 0
                        task.note = ""
                finally:
                    chunk.busy = False
        finally:
            task.live_workers -= 1

    def _note_failure(
        self, task: _Task, chunk: _Chunk, pos_before: int, failures: int, exc: BaseException
    ) -> tuple[int, None]:
        progressed = chunk.pos > pos_before
        failures = 1 if progressed else failures + 1
        task.last_error = str(exc) or type(exc).__name__
        task.note = f"Retrying ({min(failures, self.config.max_retries)}/{self.config.max_retries}): {task.last_error}"
        log.debug("download %s chunk %s failed: %s", task.rec.id, chunk.idx, task.last_error)
        return failures, None

    @staticmethod
    def _give_up(task: _Task, chunk: _Chunk) -> None:
        """Retire this connection; another one (or a later attempt) picks the range up."""
        chunk.busy = False
        task.unassigned.append(chunk)

    async def _fetch(self, task: _Task, chunk: _Chunk) -> None:
        """One HTTP request streaming ``chunk`` into the writer."""
        assert self._session is not None
        rec, cfg = task.rec, self.config
        resumable = bool(rec.accepts_ranges) and rec.total_size > 0
        extra: dict[str, str] = {}
        if resumable:
            extra["Range"] = f"bytes={chunk.pos}-{chunk.end}"
        elif chunk.pos > chunk.start:
            # server cannot resume: start this stream over
            chunk.pos = chunk.start
            chunk.finished = False
        async with self._session.get(
            rec.url, headers=self._headers(rec.headers, **extra),
            allow_redirects=True, proxy=cfg.proxy,
        ) as resp:
            if resumable:
                if resp.status == 206:
                    start, total = _parse_content_range(resp.headers.get("Content-Range", ""))
                    if start != chunk.pos:
                        raise RestartRequired("Server returned the wrong range", range_problem=True)
                    if total is not None and total != rec.total_size:
                        raise RestartRequired("File size changed on server")
                elif resp.status in (200, 416):
                    raise RestartRequired(
                        "Server ignored the Range header" if resp.status == 200 else "Range not satisfiable",
                        range_problem=resp.status == 200,
                    )
                else:
                    raise self._http_error(resp)
            elif resp.status != 200:
                raise self._http_error(resp)
            etag = _strong_etag(resp.headers.get("ETag", ""))
            if rec.etag and etag and etag != rec.etag:
                raise RestartRequired("File changed on server (ETag mismatch)")

            writer = task.writer
            assert writer is not None
            bounded = chunk.end >= 0
            async for data in resp.content.iter_chunked(READ_SIZE):
                delay = max(
                    self.global_limiter.reserve(len(data)), task.limiter.reserve(len(data))
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                await writer.wait_space()
                # ---- synchronous section: nothing may be awaited from here on
                if bounded:
                    room = chunk.end + 1 - chunk.pos  # re-read: a steal may have shrunk us
                    if room <= 0:
                        return
                    if len(data) > room:
                        data = data[:room]
                writer.put(chunk.pos, data)
                chunk.pos += len(data)
                task.received += len(data)
                if bounded and chunk.pos > chunk.end:
                    return
            if not bounded:
                chunk.finished = True  # EOF of an unknown-length stream

    # -- checkpointing / progress

    async def _checkpoint(self, task: _Task) -> None:
        writer = task.writer
        if writer is None:
            return
        snapshot = [(c.idx, c.start, c.end, c.pos) for c in task.chunks]  # taken synchronously
        downloaded = task.downloaded()
        await writer.flush()  # everything queued before the snapshot is now durable
        self.db.save_progress(task.rec.id, downloaded, snapshot)
        task.rec.downloaded = downloaded

    async def _checkpoint_loop(self, task: _Task) -> None:
        while True:
            await asyncio.sleep(self.config.checkpoint_interval)
            await self._checkpoint(task)

    async def _progress_loop(self, task: _Task) -> None:
        task.samples.clear()
        task.samples.append((time.monotonic(), task.received))
        while True:
            await asyncio.sleep(self.config.sample_interval)
            now = time.monotonic()
            task.samples.append((now, task.received))
            while len(task.samples) > 2 and now - task.samples[0][0] > max(4.0, 4 * self.config.sample_interval):
                task.samples.popleft()
            t0, b0 = task.samples[0]
            task.speed = (task.received - b0) / (now - t0) if now > t0 else 0.0
            task.rec.downloaded = task.downloaded()
            self._emit("progress", task.rec.id, self._snapshot_for(task.rec, task))

    # -- completion

    async def _finish(self, task: _Task) -> None:
        rec = task.rec
        size = rec.total_size
        written = task.downloaded()
        if size > 0 and (written != size or any(not c.done for c in task.chunks)):
            raise TransferError(f"Incomplete download ({written} of {size} bytes)")
        await self._park(task)  # closes (and thereby flushes) the part file
        if size < 0:
            size = written
            rec.total_size = size
        if not os.path.exists(rec.part_path):
            with open(rec.part_path, "wb"):
                pass  # zero-byte file
        if os.path.getsize(rec.part_path) != size:
            raise TransferError("Downloaded file has an unexpected size")
        final = rec.path
        if os.path.exists(final):
            rec.filename = self._unique_filename(rec.save_dir, rec.filename, rec.id)
            final = rec.path
        await self._replace_with_retries(rec.part_path, final)
        rec.downloaded = size
        rec.finished_at = time.time()
        self.db.clear_chunks(rec.id)
        self.db.update_download(
            rec.id, downloaded=size, total_size=size, filename=rec.filename, finished_at=rec.finished_at
        )
        self._set_record_status(rec, Status.COMPLETED)

    @staticmethod
    async def _replace_with_retries(src: str, dst: str) -> None:
        """Antivirus / indexers on Windows briefly lock fresh files."""
        for attempt in range(8):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                await asyncio.sleep(0.25 * (attempt + 1))


# --------------------------------------------------------------------------- #
# Small parsers
# --------------------------------------------------------------------------- #

_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.I)
_CONTENT_RANGE_TOTAL = re.compile(r"bytes\s+[^/]*/(\d+)", re.I)


def _parse_content_range(value: str) -> tuple[int, Optional[int]]:
    m = _CONTENT_RANGE.match(value.strip())
    if not m:
        return -1, None
    return int(m.group(1)), (None if m.group(3) == "*" else int(m.group(3)))


def _content_range_total(value: str) -> Optional[int]:
    m = _CONTENT_RANGE_TOTAL.match(value.strip())
    return int(m.group(1)) if m else None


def _name_from(resp: aiohttp.ClientResponse, url: str) -> str:
    return guess_filename(
        url, str(resp.url), resp.headers.get("Content-Disposition"), resp.headers.get("Content-Type")
    )


def _strong_etag(value: str) -> str:
    """Weak validators (W/"...") may differ between CDN nodes - ignore them."""
    value = value.strip()
    return "" if value.startswith("W/") else value


def _part_file_ok(path: str, size: int) -> bool:
    try:
        return os.path.getsize(path) == size
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Thread-friendly host for GUI use
# --------------------------------------------------------------------------- #


class EngineRunner:
    """Runs an :class:`Engine` on its own asyncio loop in a background thread.

    The Qt GUI lives on the main thread, so it talks to the engine through
    :meth:`submit` / :meth:`call` and receives events via ``engine.subscribe``
    (callbacks fire on the engine thread - forward them with Qt signals).
    """

    def __init__(self, db: Database, config: Optional[EngineConfig] = None,
                 refresh_callback: Optional[RefreshCallback] = None) -> None:
        self.db = db
        self._config = config
        self._refresh_callback = refresh_callback
        self.engine: DownloadEngine
        self.loop: asyncio.AbstractEventLoop
        self._ready = threading.Event()
        self._startup_error: Optional[BaseException] = None
        self._thread = threading.Thread(target=self._main, name="fetchx-engine", daemon=True)

    def start(self) -> "EngineRunner":
        self._thread.start()
        self._ready.wait()
        if self._startup_error:
            raise self._startup_error
        return self

    def _main(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.engine = DownloadEngine(self.db, self._config, refresh_callback=self._refresh_callback)
            self.loop.run_until_complete(self.engine.start())
        except BaseException as exc:  # surface to start()
            self._startup_error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    def submit(self, coro: Coroutine[None, None, T]) -> "concurrent.futures.Future[T]":
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def call(self, coro: Coroutine[None, None, T], timeout: Optional[float] = None) -> T:
        return self.submit(coro).result(timeout)

    def stop(self, timeout: float = 30.0) -> None:
        if not self._thread.is_alive():
            return
        with contextlib.suppress(Exception):
            self.call(self.engine.close(), timeout)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout)


Engine = DownloadEngine  # short alias
