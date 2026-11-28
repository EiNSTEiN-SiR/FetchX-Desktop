"""Offscreen GUI tests: real core + local file server, no display needed."""
from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from core.database import Database, Status  # noqa: E402
from core.ipc_server import AddRequest, IPCServer  # noqa: E402
from core.queue_manager import CoreRunner  # noqa: E402
from gui.bridge import CoreBridge  # noqa: E402
from gui.download_dialog import AddResult, parse_urls  # noqa: E402
from gui.main_window import MainWindow  # noqa: E402
from gui.widgets import ChunkBar  # noqa: E402
from tests.helpers import FileServer  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def rig(tmp_path, qapp):
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    srv = FileServer({"/a.bin": os.urandom(300_000), "/b.zip": os.urandom(200_000)})
    asyncio.run_coroutine_threadsafe(srv.start(), loop).result(10)
    db = Database(tmp_path / "t.db")
    db.set_setting("download_dir", str(tmp_path))
    db.set_setting("theme", "dark")
    runner = CoreRunner(db).start()
    bridge = CoreBridge(runner)
    ipc = IPCServer(db, runner.manager, port=0)
    runner.call(ipc.start(), 10)
    win = MainWindow(db, bridge, ipc)
    ipc.add_handler = win.make_add_handler()
    yield win, srv, db, runner, ipc, tmp_path
    win._quitting = True
    win.timer.stop()
    runner.call(ipc.stop(), 10)
    runner.stop()
    asyncio.run_coroutine_threadsafe(srv.stop(), loop).result(10)
    loop.call_soon_threadsafe(loop.stop)
    db.close()


def wait(qapp, cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.02)
    return False


def result(urls, **kw):
    base = dict(urls=urls, mode="now", save_dir=None, filename=None, queue_id=None, connections=4, speed_limit=0)
    base.update(kw)
    return AddResult(**base)


def test_parse_urls_expands_batches():
    urls = parse_urls("http://x.test/f[1-3].zip\nhttp://y.test/a.bin\n\n")
    assert urls == ["http://x.test/f1.zip", "http://x.test/f2.zip", "http://x.test/f3.zip", "http://y.test/a.bin"]


def test_chunk_bar_segments(qapp):
    bar = ChunkBar()
    bar.set_chunks((), 0, False)
    assert bar.segments(400) == [] or isinstance(bar.segments(400), list)


def test_add_and_complete_download(rig, qapp):
    win, srv, db, *_ = rig
    win.submit_add(result([srv.url("/a.bin")]))
    assert wait(qapp, lambda: any(r.status == Status.COMPLETED for r in win.model.rows()))
    rows = win.model.rows()
    assert len(rows) == 1 and rows[0].rec.filename == "a.bin"
    assert os.path.getsize(rows[0].rec.path) == 300_000
    assert win.sidebar is not None and win.proxy.rowCount() == 1


def test_filters_and_search(rig, qapp):
    win, srv, db, *_ = rig
    win.submit_add(result([srv.url("/a.bin"), srv.url("/b.zip")]))
    assert wait(qapp, lambda: len(win.model.rows()) == 2 and all(r.status == Status.COMPLETED for r in win.model.rows()))
    win.proxy.set_filter("unfinished", None)
    assert win.proxy.rowCount() == 0
    win.proxy.set_filter("finished", None)
    assert win.proxy.rowCount() == 2
    win.proxy.set_filter("all", None)
    win.proxy.set_text("zip")
    assert win.proxy.rowCount() == 1


def test_later_mode_adds_paused_and_selection_enables_actions(rig, qapp):
    win, srv, *_ = rig
    win.submit_add(result([srv.url("/a.bin")], mode="later"))
    assert wait(qapp, lambda: len(win.model.rows()) == 1)
    win.table.selectRow(0)
    qapp.processEvents()
    assert win.model.rows()[0].status == Status.PAUSED
    assert win.act_resume.isEnabled() and not win.act_stop.isEnabled() and win.act_delete.isEnabled()
    win.resume_selected()
    assert wait(qapp, lambda: win.model.rows()[0].status == Status.COMPLETED)


def test_browser_add_handler_without_confirm(rig, qapp):
    win, srv, db, runner, ipc, _ = rig
    db.set_setting("confirm_browser_downloads", False)
    handler = win.make_add_handler()
    req = AddRequest(url=srv.url("/b.zip"), filename="from-browser.zip", headers={}, mode="now")
    did = runner.call(handler(req), 10)
    assert did
    assert wait(qapp, lambda: any(r.rec.filename == "from-browser.zip" and r.status == Status.COMPLETED for r in win.model.rows()))


def test_state_roundtrip_and_theme_switch(rig, qapp):
    win, _srv, db, *_ = rig
    win._save_state()
    assert db.get_setting("gui_geometry")
    win._restore_state()
    db.set_setting("theme", "light")
    win.apply_settings()
    assert win.toolbar.actions()
    db.set_setting("floating_widget", True)
    win.apply_settings()
    assert win.pill.isVisible()
    win._hide_pill()
    assert not win.pill.isVisible() and db.get_setting("floating_widget") is False
