"""Queues, scheduler, post-queue actions and auto-categorisation.

:class:`QueueManager` is the single object the GUI and the browser-extension IPC server
talk to. It owns nothing that downloads - it drives a :class:`DownloadEngine` (plain HTTP)
and an optional :class:`VideoGrabber` (yt-dlp) and gives them one control surface.

Queue semantics
---------------
* A download belongs to a queue through ``queue_id``. Starting a queue promotes its
  paused/queued items to the *waiting* state (``Status.QUEUED``) and hands at most
  ``max_concurrent`` of them to the backends at a time, refilling slots as items finish,
  fail or are paused. Errors do not block the queue.
* A queue with ``start_time`` / ``stop_time`` / ``days`` is started and stopped by the
  scheduler (checked every ``tick_interval`` seconds). Manual runs ignore ``stop_time``.
* When a run drains, the queue's ``post_action`` (exit / sleep / shutdown) fires. The GUI
  can pass ``action_handler`` to show a cancellable countdown instead of acting at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Awaitable, Callable, Coroutine, Iterable, Optional, TypeVar, Union

from .database import (
    DEFAULT_QUEUE_ID,
    Database,
    DownloadRecord,
    QueueRecord,
    Status,
)
from .engine import DownloadEngine, EngineConfig, EngineEvent, Listener, Snapshot
from .utils import categorize, expand_batch, extract_urls, guess_filename
from .video_grabber import FormatChoice, GrabberConfig, VideoGrabber, VideoInfo, should_handle

log = logging.getLogger("fetchx.queue")
T = TypeVar("T")

WAITING_OR_ACTIVE = frozenset({Status.QUEUED, Status.CONNECTING, Status.DOWNLOADING})
POST_ACTIONS = ("none", "exit", "sleep", "shutdown")


# --------------------------------------------------------------------------- #
# Auto-categoriser
# --------------------------------------------------------------------------- #


class Categorizer:
    """Maps a filename to a category and the folder it should be saved in.

    ``Video``/``Music``/``Compressed``/``Programs``/``Documents`` get their own subfolder
    of the download directory; unknown types stay in the root. Each category's folder can
    be overridden in settings (``category_dirs``), and the whole feature switched off with
    ``category_folders``.
    """

    def __init__(self, db: Database) -> None:
        self.db = db

    def base_dir(self) -> str:
        return os.path.abspath(
            self.db.get_setting("download_dir") or os.path.join(os.path.expanduser("~"), "Downloads")
        )

    @staticmethod
    def category_for(filename: str) -> str:
        return categorize(filename)

    def folder_for(self, category: str, base_dir: Optional[str] = None) -> str:
        base = os.path.abspath(base_dir) if base_dir else self.base_dir()
        overrides = self.db.get_setting("category_dirs") or {}
        if overrides.get(category):
            return os.path.abspath(overrides[category])
        if self.db.get_setting("category_folders") and category != "Other":
            return os.path.join(base, category)
        return base

    def route(self, filename: str, base_dir: Optional[str] = None, category: str = "") -> tuple[str, str]:
        """``(save_dir, category)`` for a file called ``filename``."""
        category = category or self.category_for(filename)
        return self.folder_for(category, base_dir), category


# --------------------------------------------------------------------------- #
# Schedule arithmetic (pure, unit-tested)
# --------------------------------------------------------------------------- #


def parse_hhmm(value: str) -> Optional[dtime]:
    try:
        hh, mm = value.strip().split(":")
        return dtime(int(hh), int(mm))
    except (ValueError, AttributeError):
        return None


def schedule_window(queue: QueueRecord, now: datetime) -> tuple[bool, Optional[date]]:
    """Is ``now`` inside the queue's active window? Returns ``(inside, window_key)`` where the
    key is the date the window opened (so an overnight window is one window, and the
    scheduler can start it at most once)."""
    start, stop = parse_hhmm(queue.start_time), parse_hhmm(queue.stop_time)
    if start is None:
        return False, None
    today, t = now.date(), now.time().replace(second=0, microsecond=0)

    def day_ok(d: date) -> bool:
        return bool(queue.days & (1 << d.weekday()))

    if stop is None:  # "start at HH:MM" - opens once and stays open for the rest of the day
        return (t >= start and day_ok(today)), today
    if start <= stop:
        return (start <= t < stop and day_ok(today)), today
    # overnight window, e.g. 23:00 -> 06:00
    if t >= start:
        return day_ok(today), today
    if t < stop:
        yesterday = today - timedelta(days=1)
        return day_ok(yesterday), yesterday
    return False, None


# --------------------------------------------------------------------------- #
# System actions
# --------------------------------------------------------------------------- #

CommandRunner = Callable[[list[str]], None]


def _run_command(argv: list[str]) -> None:
    subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def system_command(action: str) -> Optional[list[str]]:
    """The OS command for ``sleep`` / ``shutdown`` (``None`` for anything else)."""
    if os.name == "nt":
        return {
            "shutdown": ["shutdown", "/s", "/t", "30", "/c", "FetchX: downloads finished"],
            "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
        }.get(action)
    return {"shutdown": ["systemctl", "poweroff"], "sleep": ["systemctl", "suspend"]}.get(action)


def cancel_pending_shutdown(runner: CommandRunner = _run_command) -> None:
    """Abort the 30 s Windows shutdown timer started by the ``shutdown`` action."""
    if os.name == "nt":
        runner(["shutdown", "/a"])


# --------------------------------------------------------------------------- #
# Runtime state
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class _Run:
    auto: bool  # started by the scheduler (and therefore stopped by it)
    handed: set[int] = field(default_factory=set)  # ids given to a backend
    started_any: bool = False


@dataclass(slots=True)
class QueueState:
    id: int
    running: bool
    auto_started: bool
    active: int  # downloads handed to a backend
    waiting: int  # downloads waiting for a free slot


PostActionHandler = Callable[[str, QueueRecord], Union[None, Awaitable[None]]]


class QueueManager:
    def __init__(
        self,
        db: Database,
        engine: DownloadEngine,
        grabber: Optional[VideoGrabber] = None,
        *,
        clock: Callable[[], datetime] = datetime.now,
        tick_interval: float = 15.0,
        action_handler: Optional[PostActionHandler] = None,
        on_exit: Optional[Callable[[], Union[None, Awaitable[None]]]] = None,
        command_runner: CommandRunner = _run_command,
    ) -> None:
        self.db = db
        self.engine = engine
        self.grabber = grabber
        self.categorizer = Categorizer(db)
        self.clock = clock
        self.tick_interval = tick_interval
        self.action_handler = action_handler
        self.on_exit = on_exit
        self.command_runner = command_runner
        self._runs: dict[int, _Run] = {}
        self._auto_window: dict[int, date] = {}  # queue id -> window already auto-started
        self._listeners: list[Listener] = []
        self._unsubscribe: list[Callable[[], None]] = []
        self._scheduler: Optional["asyncio.Task[None]"] = None
        self._tasks: set["asyncio.Task[Any]"] = set()

    # ------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Wire up events and begin scheduling. Engine/grabber must already be started."""
        self.engine.path_resolver = self._resolve_path
        self._unsubscribe.append(self.engine.subscribe(self._on_backend_event))
        if self.grabber:
            self._unsubscribe.append(self.grabber.subscribe(self._on_backend_event))
        self._scheduler = asyncio.create_task(self._scheduler_loop(), name="fetchx-scheduler")

    async def close(self) -> None:
        if self._scheduler:
            self._scheduler.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler
        for unsub in self._unsubscribe:
            unsub()
        self._unsubscribe.clear()
        self._runs.clear()
        for task in list(self._tasks):
            task.cancel()
        await self.stop_all()

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """One merged event stream: engine + grabber events, plus ``queue_state`` events
        (``download_id`` carries the queue id)."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener) if listener in self._listeners else None

    def _emit(self, event: EngineEvent) -> None:
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                log.exception("queue listener failed")

    def _spawn(self, coro: Coroutine[Any, Any, T]) -> "asyncio.Task[T]":
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: "asyncio.Task[Any]") -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            log.error("background task failed", exc_info=task.exception())

    # ---------------------------------------------------------------- backends

    def _backend(self, kind: str) -> Union[DownloadEngine, VideoGrabber]:
        if kind == "video":
            if self.grabber is None:
                raise RuntimeError("video downloads are not available (no VideoGrabber configured)")
            return self.grabber
        return self.engine

    def _backend_for(self, download_id: int) -> Union[DownloadEngine, VideoGrabber]:
        rec = self.db.get_download(download_id)
        return self._backend(rec.kind if rec else "http")

    def _resolve_path(self, rec: DownloadRecord, filename: str) -> Optional[tuple[str, str]]:
        """Engine hook: re-route once the real filename is known (only for folders we chose)."""
        if not rec.extra.get("auto_dir"):
            return None
        return self.categorizer.route(filename, rec.extra.get("base_dir") or None)

    # ---------------------------------------------------------------- adding

    async def add(
        self,
        url: str,
        *,
        mode: str = "now",
        queue_id: Optional[int] = None,
        save_dir: Optional[str] = None,
        filename: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        connections: int = 0,
        speed_limit: int = 0,
        description: str = "",
        force_http: bool = False,
        choice: Optional[FormatChoice] = None,
        info: Optional[VideoInfo] = None,
        title: str = "",
    ) -> int:
        """Add a download.

        ``mode``: ``"now"`` start immediately, ``"queue"`` wait in ``queue_id`` (default: the
        main queue) until that queue runs, ``"later"`` add paused.
        Video pages and ``.m3u8``/``.mpd`` URLs go to the grabber unless ``force_http``.
        """
        if mode not in ("now", "queue", "later"):
            raise ValueError(f"unknown mode {mode!r}")
        if mode == "queue" and queue_id is None:
            queue_id = DEFAULT_QUEUE_ID
        is_video = bool(choice or info) or (
            self.grabber is not None and not force_http and should_handle(url)
        )
        auto_dir = save_dir is None
        base = os.path.abspath(save_dir) if save_dir else self.categorizer.base_dir()

        if is_video:
            category = "Music" if choice and choice.kind == "audio" else "Video"
            directory = save_dir or self.categorizer.folder_for(category, base)
            download_id = await self._backend("video").add(  # type: ignore[union-attr]
                url, choice=choice, info=info, title=title, save_dir=directory, filename=filename,
                headers=headers, speed_limit=speed_limit, queue_id=queue_id, category=category,
                extra={"auto_dir": auto_dir, "base_dir": base}, start=False,
            )
        else:
            guess = filename or guess_filename(url)
            directory, category = (
                self.categorizer.route(guess, base) if auto_dir else (base, categorize(guess))
            )
            download_id = await self.engine.add(
                url, save_dir=directory, filename=filename, headers=headers, connections=connections,
                speed_limit=speed_limit, queue_id=queue_id, category=category, description=description,
                extra={"auto_dir": auto_dir, "base_dir": base}, start=False,
            )
        if mode == "now":
            await self.start_download(download_id)
        elif mode == "queue":
            self._mark_waiting(download_id)
            self._tick(queue_id)  # type: ignore[arg-type]
        return download_id

    async def add_many(self, urls: Iterable[str], **kwargs: Any) -> list[int]:
        return [await self.add(u, **kwargs) for u in urls]

    async def add_batch(self, pattern: str, **kwargs: Any) -> list[int]:
        """``https://x/file[01-50].zip`` -> fifty downloads."""
        return await self.add_many(expand_batch(pattern), **kwargs)

    async def import_url_file(self, path: str, **kwargs: Any) -> list[int]:
        """Add every URL found in a text file (one per line, or anywhere in the text)."""
        text = await asyncio.to_thread(lambda: open(path, "r", encoding="utf-8", errors="replace").read())
        urls: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            expanded = expand_batch(line) if "[" in line else [line]
            for candidate in expanded:
                urls.extend(extract_urls(candidate))
        return await self.add_many(dict.fromkeys(urls), **kwargs)

    # -------------------------------------------------------------- per download

    async def start_download(self, download_id: int) -> None:
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        run = self._runs.get(rec.queue_id) if rec.queue_id is not None else None
        if run is not None:
            run.handed.add(download_id)  # a manual start counts against the queue's slots
        await self._backend(rec.kind).start_download(download_id)

    async def pause(self, download_id: int) -> None:
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        await self._backend(rec.kind).pause(download_id)
        rec = self.db.get_download(download_id)
        if rec and rec.status == Status.QUEUED and not any(download_id in r.handed for r in self._runs.values()):
            self._set_status(rec, Status.PAUSED)  # was only waiting for its queue

    async def remove(self, download_id: int, *, delete_file: bool = False) -> None:
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        for run in self._runs.values():
            run.handed.discard(download_id)
        await self._backend(rec.kind).remove(download_id, delete_file=delete_file)

    async def refresh_url(self, download_id: int, new_url: str, headers: Optional[dict[str, str]] = None) -> None:
        """"Refresh Download Address" for either kind of download."""
        rec = self.db.get_download(download_id)
        if rec is None:
            return
        if rec.kind == "video":
            await self.pause(download_id)
            self.db.update_download(
                download_id, url=new_url, status=Status.PAUSED, error="",
                **({"headers": headers} if headers is not None else {}),
            )
            await self.start_download(download_id)
        else:
            await self.engine.refresh_url(download_id, new_url, headers)

    def snapshot(self, download_id: int) -> Optional[Snapshot]:
        return self._backend_for(download_id).snapshot(download_id)

    def set_download_limit(self, download_id: int, bytes_per_second: int) -> None:
        self._backend_for(download_id).set_download_limit(download_id, bytes_per_second)

    def set_global_limit(self, bytes_per_second: int) -> None:
        self.engine.set_global_limit(bytes_per_second)
        if self.grabber:
            self.grabber.set_global_limit(bytes_per_second)

    async def start_all(self) -> None:
        await self.engine.start_all()
        if self.grabber:
            await self.grabber.start_all()

    async def stop_all(self) -> None:
        """Stop every run and pause every download (no post-queue action)."""
        waiting = [r for r in self.db.list_downloads(statuses=[Status.QUEUED])]
        for qid in list(self._runs):
            self._runs.pop(qid, None)
            self._emit_queue_state(qid)
        await self.engine.stop_all()
        if self.grabber:
            await self.grabber.stop_all()
        for rec in waiting:
            current = self.db.get_download(rec.id)
            if current and current.status == Status.QUEUED:
                self._set_status(current, Status.PAUSED)

    @property
    def total_speed(self) -> float:
        return self.engine.total_speed + (self.grabber.total_speed if self.grabber else 0.0)

    # ------------------------------------------------------------------ queues

    def create_queue(self, name: str, **fields: Any) -> int:
        return self.db.create_queue(name, **fields)

    def update_queue(self, queue_id: int, **fields: Any) -> None:
        if "post_action" in fields and fields["post_action"] not in POST_ACTIONS:
            raise ValueError(f"post_action must be one of {POST_ACTIONS}")
        self.db.update_queue(queue_id, **fields)
        self._tick(queue_id)  # a raised max_concurrent frees slots immediately

    async def delete_queue(self, queue_id: int) -> None:
        await self.stop_queue(queue_id)
        self.db.delete_queue(queue_id)  # downloads survive with queue_id = NULL

    def list_queues(self) -> list[QueueRecord]:
        return self.db.list_queues()

    def move_to_queue(self, download_id: int, queue_id: Optional[int]) -> None:
        for run in self._runs.values():
            run.handed.discard(download_id)
        self.db.update_download(download_id, queue_id=queue_id)

    def queue_state(self, queue_id: int) -> QueueState:
        run = self._runs.get(queue_id)
        waiting = sum(1 for r in self.db.list_downloads(queue_id=queue_id, statuses=[Status.QUEUED]) if not (run and r.id in run.handed))
        return QueueState(queue_id, run is not None, bool(run and run.auto), len(run.handed) if run else 0, waiting)

    def is_running(self, queue_id: int) -> bool:
        return queue_id in self._runs

    async def start_queue(self, queue_id: int, *, auto: bool = False) -> None:
        if queue_id in self._runs or self.db.get_queue(queue_id) is None:
            return
        for rec in self.db.list_downloads(queue_id=queue_id, statuses=[Status.PAUSED, Status.QUEUED]):
            self._mark_waiting(rec.id)
        self._runs[queue_id] = _Run(auto=auto)
        self._emit_queue_state(queue_id)
        self._tick(queue_id)

    async def stop_queue(self, queue_id: int) -> None:
        """Pause the queue's running items and return waiting ones to paused. No post action."""
        run = self._runs.pop(queue_id, None)
        if run is None:
            return
        self._emit_queue_state(queue_id)
        for download_id in list(run.handed):
            with contextlib.suppress(Exception):
                await self.pause(download_id)
        for rec in self.db.list_downloads(queue_id=queue_id, statuses=[Status.QUEUED]):
            self._set_status(rec, Status.PAUSED)

    def _mark_waiting(self, download_id: int) -> None:
        rec = self.db.get_download(download_id)
        if rec and rec.status in (Status.PAUSED, Status.QUEUED):
            self._set_status(rec, Status.QUEUED)

    def _set_status(self, rec: DownloadRecord, status: Status) -> None:
        self.db.update_download(rec.id, status=status)
        rec.status = status
        snap = self.snapshot(rec.id)
        self._emit(EngineEvent("status", rec.id, snap))

    def _emit_queue_state(self, queue_id: int) -> None:
        self._emit(EngineEvent("queue_state", queue_id, None))

    # ------------------------------------------------------------ run/fill logic

    def _on_backend_event(self, event: EngineEvent) -> None:
        self._emit(event)  # forward to GUI listeners first
        if event.kind in ("status", "added", "updated") and self._runs:
            rec = self.db.get_download(event.download_id)
            if rec and rec.queue_id in self._runs:
                self._tick(rec.queue_id)

    def _tick(self, queue_id: Optional[int]) -> None:
        """Fill free slots of a running queue, or finish the run when it has drained."""
        run = self._runs.get(queue_id) if queue_id is not None else None
        queue = self.db.get_queue(queue_id) if run is not None and queue_id is not None else None
        if run is None or queue is None:
            return
        for download_id in list(run.handed):
            rec = self.db.get_download(download_id)
            if rec is None or rec.status not in WAITING_OR_ACTIVE:
                run.handed.discard(download_id)
        waiting = [
            r for r in self.db.list_downloads(queue_id=queue_id, statuses=[Status.QUEUED])
            if r.id not in run.handed
        ]
        for rec in waiting[: max(0, queue.max_concurrent - len(run.handed))]:
            run.handed.add(rec.id)
            run.started_any = True
            self._spawn(self._backend(rec.kind).start_download(rec.id))
        if not run.handed and not waiting:
            self._runs.pop(queue_id, None)
            self._emit_queue_state(queue_id)
            if run.started_any:
                self._spawn(self._queue_finished(queue))

    async def _queue_finished(self, queue: QueueRecord) -> None:
        queue = self.db.get_queue(queue.id) or queue
        self._emit(EngineEvent("queue_finished", queue.id, None))
        action = queue.post_action
        if action == "none":
            return
        log.info("queue %r finished, post action: %s", queue.name, action)
        if self.action_handler is not None:
            result = self.action_handler(action, queue)
            if inspect.isawaitable(result):
                await result
            return
        await self.perform_action(action)

    async def perform_action(self, action: str) -> None:
        """Carry out a post-queue action immediately."""
        if action == "exit":
            if self.on_exit:
                result = self.on_exit()
                if inspect.isawaitable(result):
                    await result
            return
        argv = system_command(action)
        if argv:
            await asyncio.to_thread(self.command_runner, argv)

    # ---------------------------------------------------------------- scheduler

    async def _scheduler_loop(self) -> None:
        while True:
            try:
                await self.run_schedule(self.clock())
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(self.tick_interval)

    async def run_schedule(self, now: datetime) -> None:
        """Start queues whose window has opened, stop scheduler-started ones whose window closed."""
        for queue in self.db.list_queues():
            if not queue.enabled:
                continue
            inside, key = schedule_window(queue, now)
            run = self._runs.get(queue.id)
            if inside and run is None and key is not None and self._auto_window.get(queue.id) != key:
                self._auto_window[queue.id] = key  # once per window: a manual stop sticks
                log.info("scheduler starting queue %r", queue.name)
                await self.start_queue(queue.id, auto=True)
            elif run is not None and run.auto and parse_hhmm(queue.stop_time) is not None and not inside:
                log.info("scheduler stopping queue %r", queue.name)
                await self.stop_queue(queue.id)


# --------------------------------------------------------------------------- #
# Convenience: build and run the whole backend
# --------------------------------------------------------------------------- #


class FetchXCore:
    """Engine + grabber + queue manager wired together."""

    def __init__(self, db: Database, manager: QueueManager, engine: DownloadEngine, grabber: VideoGrabber) -> None:
        self.db, self.manager, self.engine, self.grabber = db, manager, engine, grabber

    @classmethod
    async def create(
        cls,
        db: Database,
        *,
        engine_config: Optional[EngineConfig] = None,
        grabber_config: Optional[GrabberConfig] = None,
        **manager_kwargs: Any,
    ) -> "FetchXCore":
        engine = DownloadEngine(db, engine_config)
        grabber = VideoGrabber(db, grabber_config)
        await engine.start()
        await grabber.start()
        manager = QueueManager(db, engine, grabber, **manager_kwargs)
        await manager.start()
        return cls(db, manager, engine, grabber)

    async def close(self) -> None:
        await self.manager.close()
        await self.engine.close()
        await self.grabber.close()


class CoreRunner:
    """Runs a :class:`FetchXCore` on a background thread for the Qt GUI (see ``EngineRunner``)."""

    def __init__(self, db: Database, **create_kwargs: Any) -> None:
        self.db = db
        self._kwargs = create_kwargs
        self.core: FetchXCore
        self.loop: asyncio.AbstractEventLoop
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None
        self._thread = threading.Thread(target=self._main, name="fetchx-core", daemon=True)

    def start(self) -> "CoreRunner":
        self._thread.start()
        self._ready.wait()
        if self._error:
            raise self._error
        return self

    def _main(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.core = self.loop.run_until_complete(FetchXCore.create(self.db, **self._kwargs))
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            self.loop.run_forever()
        finally:
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    @property
    def manager(self) -> QueueManager:
        return self.core.manager

    def call(self, coro: Coroutine[Any, Any, T], timeout: Optional[float] = None) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self, timeout: float = 30.0) -> None:
        if not self._thread.is_alive():
            return
        with contextlib.suppress(Exception):
            self.call(self.core.close(), timeout)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout)
