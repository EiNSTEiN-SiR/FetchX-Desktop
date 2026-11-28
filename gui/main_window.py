"""FetchX main window: toolbar, category sidebar, download table, connection details."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Callable, Optional

from PySide6.QtCore import QByteArray, QModelIndex, QPoint, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QSizePolicy, QSplitter, QTableView, QToolBar, QVBoxLayout, QWidget, QAbstractItemView,
)

from core.database import Database, Status
from core.engine import EngineEvent
from core.ipc_server import AddRequest, IPCServer
from core.utils import extract_urls, format_size, format_speed

from . import icons, theme
from .bridge import CoreBridge
from .download_dialog import AddDialog, AddResult, RefreshAddressDialog
from .models import (
    ACTIVE, COL_DESC, COL_ETA, COL_LAST, COL_NAME, COL_RATE, COL_SIZE, COL_STATUS, ID_ROLE,
    DownloadFilter, DownloadModel, ProgressDelegate,
)
from .settings_dialog import SchedulerDialog, SettingsDialog, SpeedLimiterDialog
from .tray_widget import ClipboardMonitor, FloatingSpeedWidget, TrayIcon
from .widgets import DetailsPanel, NotificationBar, Sidebar

COLUMN_WIDTHS = {COL_NAME: 330, COL_SIZE: 90, COL_STATUS: 170, COL_ETA: 80, COL_RATE: 110, COL_LAST: 100}


def _b64(data: QByteArray) -> str:
    return bytes(data.toBase64()).decode("ascii")


def _unb64(text: str) -> QByteArray:
    return QByteArray.fromBase64(text.encode("ascii"))


class MainWindow(QMainWindow):
    def __init__(self, db: Database, bridge: CoreBridge, ipc: Optional[IPCServer] = None) -> None:
        super().__init__()
        self.db, self.bridge, self.ipc = db, bridge, ipc
        self._quitting = False
        self._pending_clip: list[str] = []
        self._tray_hint_shown = False
        self.setWindowTitle("FetchX")
        self.setWindowIcon(icons.app_icon())
        self.resize(1080, 680)

        self.model = DownloadModel(db, self)
        self.proxy = DownloadFilter(self)
        self.proxy.setSourceModel(self.model)

        self._build_toolbar()
        self._build_central()
        self._build_status_bar()
        self._build_tray()

        self.clipboard = ClipboardMonitor(self)
        self.clipboard.link_found.connect(self._clipboard_link)
        self.clipboard.set_enabled(bool(db.get_setting("clipboard_monitor")))

        bridge.event.connect(self._on_event)
        bridge.error.connect(self._show_error)

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

        self._restore_state()
        self.refresh_queues()
        self.apply_settings(initial=True)

    # ------------------------------------------------------------------ build

    def _action(self, text: str, icon: str, slot: Callable[[], None], shortcut: str = "", tip: str = "") -> QAction:
        act = QAction(text, self)
        act.setData(icon)
        act.triggered.connect(slot)
        if shortcut:
            act.setShortcut(QKeySequence(shortcut))
        act.setToolTip(tip or text)
        return act

    def _build_toolbar(self) -> None:
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(18, 18))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(tb)
        self.toolbar = tb
        self.act_add = self._action("Add URL", "add", self.add_url, "Ctrl+N", "Add a download (Ctrl+N)")
        self.act_resume = self._action("Resume", "resume", self.resume_selected, "", "Resume the selected downloads")
        self.act_stop = self._action("Stop", "stop", self.stop_selected, "", "Stop the selected downloads")
        self.act_stop_all = self._action("Stop All", "stop_all", self.stop_all, "", "Stop every download and queue")
        self.act_delete = self._action("Delete", "delete", self.delete_selected, "Del", "Delete the selected downloads (Del)")
        self.act_options = self._action("Options", "options", self.open_options, "", "Options")
        self.act_sched = self._action("Scheduler", "scheduler", self.open_scheduler, "", "Queues and scheduler")
        self.act_limit = self._action("Speed Limiter", "limiter", self.open_limiter, "", "Speed limits")
        for act in (self.act_add, self.act_resume, self.act_stop, self.act_stop_all, self.act_delete):
            tb.addAction(act)
        tb.addSeparator()
        for act in (self.act_options, self.act_sched, self.act_limit):
            tb.addAction(act)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(200)
        self.search.textChanged.connect(self.proxy.set_text)
        tb.addWidget(self.search)
        self.addAction(self.act_add)
        self.addAction(self.act_delete)  # shortcuts work even when the toolbar button is hidden

    def _build_central(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        v = QVBoxLayout(root)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.banner = NotificationBar()
        self.banner.accepted.connect(self._banner_accept)
        self.banner.dismissed.connect(self._pending_clip.clear)
        v.addWidget(self.banner)

        self.sidebar = Sidebar()
        self.sidebar.filter_changed.connect(self._filter_changed)
        self.sidebar.queue_menu_requested.connect(self._queue_menu)

        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setItemDelegateForColumn(COL_STATUS, ProgressDelegate(self.table))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setSortingEnabled(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._row_menu)
        self.table.doubleClicked.connect(self._row_activated)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._selection_changed())
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        header.setSectionsMovable(True)
        header.setHighlightSections(False)
        for col, width in COLUMN_WIDTHS.items():
            self.table.setColumnWidth(col, width)
        self.table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)

        self.details = DetailsPanel()
        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(self.sidebar)
        top.addWidget(self.table)
        top.setStretchFactor(0, 0)
        top.setStretchFactor(1, 1)
        top.setSizes([190, 890])
        top.setChildrenCollapsible(False)
        main = QSplitter(Qt.Orientation.Vertical)
        main.addWidget(top)
        main.addWidget(self.details)
        main.setStretchFactor(0, 1)
        main.setStretchFactor(1, 0)
        main.setSizes([470, 170])
        main.setChildrenCollapsible(False)
        self.top_split, self.main_split = top, main
        v.addWidget(main, 1)
        self.setCentralWidget(root)

    def _build_status_bar(self) -> None:
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.count_label = QLabel("")
        self.speed_label = QLabel("")
        self.speed_label.setFont(theme.tabular(self.font()))
        sb.addWidget(self.count_label, 1)
        sb.addPermanentWidget(self.speed_label)

    def _build_tray(self) -> None:
        self.tray: Optional[TrayIcon] = None
        from PySide6.QtWidgets import QSystemTrayIcon

        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = TrayIcon(self)
            self.tray.show_requested.connect(self.bring_to_front)
            self.tray.add_requested.connect(self.add_url)
            self.tray.stop_all_requested.connect(self.stop_all)
            self.tray.quit_requested.connect(self.quit_app)
            self.tray.show()
        self.pill = FloatingSpeedWidget()
        self.pill.activated.connect(self.bring_to_front)
        self.pill.hide_requested.connect(self._hide_pill)
        self.pill.moved.connect(lambda p: self.db.set_setting("floating_pos", [p.x(), p.y()]))

    # --------------------------------------------------------------- settings

    def apply_settings(self, initial: bool = False) -> None:
        app = QApplication.instance()
        t = theme.apply_theme(app, self.db.get_setting("theme") or "system")  # type: ignore[arg-type]
        self._refresh_icons(t)
        self.details.bar.update()
        self.table.viewport().update()
        self.clipboard.set_enabled(bool(self.db.get_setting("clipboard_monitor")))
        if self.db.get_setting("floating_widget"):
            pos = self.db.get_setting("floating_pos")
            if pos and not self.pill.isVisible():
                self.pill.move(QPoint(int(pos[0]), int(pos[1])))
            self.pill.show()
        else:
            self.pill.hide()
        if self.tray:
            self.tray.setIcon(icons.app_icon(t.accent))

    def _refresh_icons(self, t: theme.Theme) -> None:
        for act in self.toolbar.actions():
            name = act.data()
            if name:
                act.setIcon(icons.icon(str(name), t.text, t.text_muted))

    def _hide_pill(self) -> None:
        self.db.set_setting("floating_widget", False)
        self.pill.hide()

    # ------------------------------------------------------------------ state

    def _restore_state(self) -> None:
        g = self.db.get_setting
        try:
            if g("gui_geometry"):
                self.restoreGeometry(_unb64(g("gui_geometry")))
            if g("gui_header"):
                self.table.horizontalHeader().restoreState(_unb64(g("gui_header")))
            if g("gui_split_top"):
                self.top_split.restoreState(_unb64(g("gui_split_top")))
            if g("gui_split_main"):
                self.main_split.restoreState(_unb64(g("gui_split_main")))
        except Exception:
            pass  # corrupt saved layout: fall back to defaults

    def _save_state(self) -> None:
        s = self.db.set_setting
        s("gui_geometry", _b64(self.saveGeometry()))
        s("gui_header", _b64(self.table.horizontalHeader().saveState()))
        s("gui_split_top", _b64(self.top_split.saveState()))
        s("gui_split_main", _b64(self.main_split.saveState()))

    # ----------------------------------------------------------------- events

    def _on_event(self, ev: EngineEvent) -> None:
        if ev.kind == "queue_state":
            self._update_counts()
            return
        before = None
        if ev.kind == "status":
            row = self.model.row_for(ev.download_id)
            before = row.status if row else None
        self.model.apply_event(ev)
        row = self.model.row_for(ev.download_id)
        if ev.kind == "status" and row is not None:
            if row.status == Status.COMPLETED and before != Status.COMPLETED:
                self._completed(row.rec.filename, row.total)
            self._update_counts()
        if ev.kind in ("added", "removed"):
            self._update_counts()
        if row is not None and self._selected_ids() == [ev.download_id]:
            self.details.show_row(row)
        elif ev.kind == "removed" and not self._selected_ids():
            self.details.clear()

    def _completed(self, name: str, size: int) -> None:
        if self.tray:
            self.tray.notify("Download complete", f"{name}  ({format_size(size)})" if size > 0 else name)

    def _tick(self) -> None:
        speed, active = self.model.total_speed(), self.model.active_count()
        text = format_speed(speed)
        self.speed_label.setText(text if active else "")
        self.count_label.setText(
            f"{len(self.model.rows())} downloads" + (f"  ·  {active} active" if active else "")
        )
        if self.pill.isVisible():
            self.pill.update_rate(speed, active)
        if self.tray:
            self.tray.set_speed(text if active else "")

    def _update_counts(self) -> None:
        running = {q.id for q in self.db.list_queues() if self.bridge.manager.is_running(q.id)}
        self.sidebar.update_counts(self.model, running)

    def refresh_queues(self) -> None:
        self.sidebar.set_queues(self.db.list_queues())
        self._update_counts()

    def _show_error(self, message: str) -> None:
        self.banner.show_message(f"Error: {message}", action=None)

    # -------------------------------------------------------------- selection

    def _selected_ids(self) -> list[int]:
        rows = self.table.selectionModel().selectedRows()
        return [int(self.proxy.data(i, ID_ROLE)) for i in rows]

    def _selection_changed(self) -> None:
        ids = self._selected_ids()
        row = self.model.row_for(ids[0]) if len(ids) == 1 else None
        if row is not None:
            self.details.show_row(row)
        else:
            self.details.clear("No download selected" if not ids else f"{len(ids)} downloads selected")
        self._update_actions(ids)

    def _update_actions(self, ids: list[int]) -> None:
        rows = [r for r in (self.model.row_for(i) for i in ids) if r]
        self.act_resume.setEnabled(any(r.status in (Status.PAUSED, Status.ERROR, Status.EXPIRED, Status.QUEUED) for r in rows))
        self.act_stop.setEnabled(any(r.status in ACTIVE or r.status == Status.QUEUED for r in rows))
        self.act_delete.setEnabled(bool(rows))

    def _filter_changed(self, kind: str, value: object) -> None:
        self.proxy.set_filter("all" if kind == "queue_any" else kind, value)

    # ---------------------------------------------------------------- actions

    def add_url(self, urls: Optional[list[str]] = None, headers: Optional[dict[str, str]] = None) -> None:
        if not isinstance(urls, list):  # QAction.triggered passes a bool
            urls = None
        if urls is None:
            clip = QGuiApplication.clipboard().text()
            found = [u for u in extract_urls(clip)][:1]
            urls = found or None
        dlg = AddDialog(self.bridge, self, urls=urls, headers=headers)
        if dlg.exec() and dlg.result_data:
            self.submit_add(dlg.result_data)

    def submit_add(self, r: AddResult) -> None:
        def done(ids: list[int]) -> None:
            if r.mode == "queue":
                self.statusBar().showMessage(f"Added {len(ids)} download(s) to the queue. Right-click the queue in the sidebar to start it.", 6000)
            elif ids:
                self.statusBar().showMessage(f"Added {len(ids)} download(s)", 3000)

        self.bridge.run(self._add_many(r), on_done=done)

    async def _add_many(self, r: AddResult) -> list[int]:
        mgr, ids = self.bridge.manager, []
        for url in r.urls:
            ids.append(await mgr.add(
                url, mode=r.mode, queue_id=r.queue_id, save_dir=r.save_dir, filename=r.filename,
                headers=r.headers or None, connections=r.connections, speed_limit=r.speed_limit,
                description=r.description, info=r.info, choice=r.choice,
                title=r.info.title if r.info else "",
            ))
        return ids

    def resume_selected(self) -> None:
        for did in self._selected_ids():
            row = self.model.row_for(did)
            if row and row.status == Status.EXPIRED:
                self.refresh_address(did)
            else:
                self.bridge.run(self.bridge.manager.start_download(did))

    def stop_selected(self) -> None:
        for did in self._selected_ids():
            self.bridge.run(self.bridge.manager.pause(did))

    def stop_all(self) -> None:
        self.bridge.run(self.bridge.manager.stop_all())

    def delete_selected(self) -> None:
        ids = self._selected_ids()
        if not ids:
            return
        box = QMessageBox(self)
        box.setWindowTitle("Delete")
        box.setIcon(QMessageBox.Icon.NoIcon)
        names = [r.rec.filename for r in (self.model.row_for(i) for i in ids) if r]
        box.setText(f"Remove {names[0]} from the list?" if len(ids) == 1 else f"Remove {len(ids)} downloads from the list?")
        check = QCheckBox("Also delete the downloaded file(s) from disk")
        box.setCheckBox(check)
        box.setStandardButtons(QMessageBox.StandardButton.Cancel | QMessageBox.StandardButton.Yes)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        for did in ids:
            self.bridge.run(self.bridge.manager.remove(did, delete_file=check.isChecked()))

    def refresh_address(self, did: int) -> None:
        row = self.model.row_for(did)
        if row is None:
            return
        dlg = RefreshAddressDialog(row.rec.filename, row.rec.url, self)
        if dlg.exec() and dlg.url:
            self.bridge.run(self.bridge.manager.refresh_url(did, dlg.url))

    def open_options(self) -> None:
        dlg = SettingsDialog(self.bridge, self.ipc, self)
        dlg.settings_changed.connect(lambda: self.apply_settings())
        dlg.exec()

    def open_scheduler(self) -> None:
        SchedulerDialog(self.bridge, self).exec()
        self.refresh_queues()

    def open_limiter(self) -> None:
        SpeedLimiterDialog(self.bridge, self._selected_ids(), self).exec()

    def open_file(self, did: int) -> None:
        rec = self.db.get_download(did)
        if rec and os.path.exists(rec.path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(rec.path))

    def open_folder(self, did: int) -> None:
        rec = self.db.get_download(did)
        if rec is None:
            return
        path = rec.path if os.path.exists(rec.path) else rec.part_path if os.path.exists(rec.part_path) else ""
        if sys.platform == "win32" and path:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(rec.save_dir))

    # ----------------------------------------------------------- context menus

    def _row_activated(self, index: QModelIndex) -> None:
        did = int(self.proxy.data(index, ID_ROLE))
        row = self.model.row_for(did)
        if row is None:
            return
        if row.status == Status.COMPLETED:
            self.open_file(did)
        elif row.status in (Status.PAUSED, Status.ERROR, Status.QUEUED):
            self.bridge.run(self.bridge.manager.start_download(did))
        elif row.status == Status.EXPIRED:
            self.refresh_address(did)

    def _row_menu(self, pos: QPoint) -> None:
        ids = self._selected_ids()
        if not ids:
            return
        rows = [r for r in (self.model.row_for(i) for i in ids) if r]
        single = rows[0] if len(rows) == 1 else None
        menu = QMenu(self)
        if single and single.status == Status.COMPLETED:
            menu.addAction("Open", lambda: self.open_file(ids[0]))
        if single:
            menu.addAction("Open Folder", lambda: self.open_folder(ids[0]))
            menu.addSeparator()
        r = menu.addAction("Resume", self.resume_selected)
        r.setEnabled(self.act_resume.isEnabled())
        s = menu.addAction("Stop", self.stop_selected)
        s.setEnabled(self.act_stop.isEnabled())
        if single and single.status in (Status.EXPIRED, Status.ERROR, Status.PAUSED):
            menu.addAction("Refresh Download Address…", lambda: self.refresh_address(ids[0]))
        menu.addSeparator()
        queues = self.db.list_queues()
        move = menu.addMenu("Move to Queue")
        move.addAction("None", lambda: self._move_to_queue(ids, None))
        for q in queues:
            move.addAction(q.name, lambda qid=q.id: self._move_to_queue(ids, qid))
        menu.addAction("Speed Limit…", self.open_limiter)
        if single:
            menu.addAction("Copy Address", lambda: self._copy(single.rec.url))
        menu.addSeparator()
        menu.addAction("Delete…", self.delete_selected)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _copy(self, text: str) -> None:
        self.clipboard.ignore_next(text)
        QGuiApplication.clipboard().setText(text)

    def _move_to_queue(self, ids: list[int], qid: Optional[int]) -> None:
        for did in ids:
            self.bridge.call(self.bridge.manager.move_to_queue, did, qid)
        QTimer.singleShot(200, self._update_counts)

    def _queue_menu(self, qid: int, pos: QPoint) -> None:
        mgr = self.bridge.manager
        menu = QMenu(self)
        if mgr.is_running(qid):
            menu.addAction("Stop Queue", lambda: self.bridge.run(mgr.stop_queue(qid)))
        else:
            menu.addAction("Start Queue", lambda: self.bridge.run(mgr.start_queue(qid)))
        menu.addAction("Properties…", self.open_scheduler)
        menu.exec(pos)

    # -------------------------------------------------------------- clipboard

    def _clipboard_link(self, urls: list[str]) -> None:
        self._pending_clip = urls
        name = urls[0].rsplit("/", 1)[-1].split("?")[0] or urls[0]
        extra = f" and {len(urls) - 1} more" if len(urls) > 1 else ""
        self.banner.show_message(f"Link copied: {name}{extra}")

    def _banner_accept(self) -> None:
        urls, self._pending_clip = self._pending_clip, []
        self.banner.hide()
        if urls:
            self.add_url(urls)

    # --------------------------------------------------------- browser handoff

    def make_add_handler(self) -> Callable[[AddRequest], "object"]:
        """``add_handler`` for :class:`IPCServer`: adds browser downloads, optionally after
        showing the Add dialog (setting ``confirm_browser_downloads``)."""
        mgr = self.bridge.manager

        async def handler(req: AddRequest) -> Optional[int]:
            if not self.db.get_setting("confirm_browser_downloads"):
                return await mgr.add(req.url, mode=req.mode, filename=req.filename, headers=req.headers or None)
            result = await self.bridge.ask_gui(lambda: self._confirm_browser(req))
            if result is None:
                return None
            ids = await self._add_many(result)
            return ids[0] if ids else None

        return handler

    def _confirm_browser(self, req: AddRequest) -> Optional[AddResult]:
        self.bring_to_front()
        dlg = AddDialog(self.bridge, self, urls=[req.url], headers=req.headers)
        if req.filename:
            dlg.name_edit.setText(req.filename)
        return dlg.result_data if dlg.exec() else None

    # ---------------------------------------------------------------- lifecycle

    def bring_to_front(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def quit_app(self) -> None:
        self._quitting = True
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        if not self._quitting and self.tray and self.db.get_setting("minimize_to_tray"):
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.notify("FetchX is still running", "Downloads continue in the background. Use the tray icon to exit.")
            return
        if self.model.active_count() and not self._quitting:
            ok = QMessageBox.question(
                self, "Exit FetchX",
                "Downloads are in progress. They will be paused and can be resumed next time. Exit?",
            )
            if ok != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
        self._save_state()
        self.pill.hide()
        if self.tray:
            self.tray.hide()
        self.timer.stop()
        event.accept()
        QApplication.quit()
