"""Qt <-> asyncio bridge.

The download core runs on its own asyncio loop in a background thread (``CoreRunner``). The GUI
never touches it directly: it calls :meth:`CoreBridge.run` / :meth:`CoreBridge.call`, and core
events arrive as the Qt signal :attr:`CoreBridge.event` on the GUI thread. Database *reads* are
safe from the GUI thread (the database serialises access).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import logging
from typing import Any, Awaitable, Callable, Coroutine, Optional

from PySide6.QtCore import QObject, Signal

from core.database import Database
from core.engine import EngineEvent
from core.queue_manager import CoreRunner, QueueManager

log = logging.getLogger("fetchx.gui")


class CoreBridge(QObject):
    event = Signal(object)  # EngineEvent, delivered on the GUI thread
    error = Signal(str)  # a background call failed
    _invoke = Signal(object)  # internal: run a callable on the GUI thread

    def __init__(self, runner: CoreRunner, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.runner = runner
        self._invoke.connect(lambda fn: fn())
        runner.manager.subscribe(self._on_core_event)  # called on the core thread

    # -- accessors

    @property
    def db(self) -> Database:
        return self.runner.db

    @property
    def manager(self) -> QueueManager:
        return self.runner.manager

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        return self.runner.loop

    # -- core -> GUI

    def _on_core_event(self, ev: EngineEvent) -> None:
        self.event.emit(ev)  # emitting from another thread queues delivery to the GUI thread

    # -- GUI -> core

    def run(
        self,
        coro: Coroutine[Any, Any, Any],
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
    ) -> "concurrent.futures.Future[Any]":
        """Run ``coro`` on the core loop; callbacks fire on the GUI thread."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def finished(f: "concurrent.futures.Future[Any]") -> None:
            if f.cancelled():
                return
            exc = f.exception()
            if exc is not None:
                log.warning("core call failed: %s", exc)
                handler = on_error or (lambda e: self.error.emit(str(e) or type(e).__name__))
                self._invoke.emit(lambda: handler(exc))
            elif on_done is not None:
                result = f.result()
                self._invoke.emit(lambda: on_done(result))

        fut.add_done_callback(finished)
        return fut

    def call(
        self,
        fn: Callable[..., Any],
        *args: Any,
        on_done: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[BaseException], None]] = None,
        **kwargs: Any,
    ) -> "concurrent.futures.Future[Any]":
        """Run a sync or async function *on the core thread* (the manager's sync helpers such as
        ``update_queue`` schedule asyncio tasks, so they must execute on the loop)."""

        async def wrapper() -> Any:
            result = fn(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result

        return self.run(wrapper(), on_done, on_error)

    def ask_gui(self, fn: Callable[[], Any]) -> Awaitable[Any]:
        """From the core thread: run ``fn`` on the GUI thread and await its result."""
        fut: "concurrent.futures.Future[Any]" = concurrent.futures.Future()

        def work() -> None:
            try:
                fut.set_result(fn())
            except BaseException as exc:  # noqa: BLE001 - forwarded to the awaiting coroutine
                fut.set_exception(exc)

        self._invoke.emit(work)
        return asyncio.wrap_future(fut)
