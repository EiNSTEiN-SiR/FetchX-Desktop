"""FetchX entry point."""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import sys

from PySide6.QtWidgets import QApplication, QMessageBox

from core.database import Database, default_data_dir
from core.ipc_server import IPCError, IPCServer
from core.queue_manager import CoreRunner
from gui import icons, theme
from gui.bridge import CoreBridge
from gui.main_window import MainWindow

APP_NAME = "FetchX"


def setup_logging(verbose: bool) -> None:
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            default_data_dir() / "fetchx.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
    ]
    if verbose:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=APP_NAME, description="FetchX download manager")
    parser.add_argument("--db", help="database path (default: per-user data directory)")
    parser.add_argument("--minimized", action="store_true", help="start hidden in the tray")
    parser.add_argument("-v", "--verbose", action="store_true")
    args, qt_args = parser.parse_known_args(argv if argv is not None else sys.argv[1:])
    setup_logging(args.verbose)

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("Emtrix")
    app.setWindowIcon(icons.app_icon())
    app.setQuitOnLastWindowClosed(False)  # the window hides to the tray; MainWindow quits explicitly

    db = Database(args.db)
    theme.apply_theme(app, db.get_setting("theme") or "system")
    runner = CoreRunner(db).start()
    bridge = CoreBridge(runner)
    ipc = IPCServer(db, runner.manager)
    try:
        runner.call(ipc.start(), 10)
    except IPCError as exc:
        QMessageBox.warning(None, APP_NAME, f"{exc}\n\nFetchX may already be running (check the tray).")
        runner.stop()
        db.close()
        return 1

    window = MainWindow(db, bridge, ipc)
    ipc.add_handler = window.make_add_handler()
    if not (args.minimized or db.get_setting("start_minimized")):
        window.show()
    elif window.tray is None:
        window.show()  # nowhere to hide to

    code = app.exec()
    try:
        runner.call(ipc.stop(), 10)
    except Exception:
        logging.getLogger("fetchx").exception("IPC shutdown failed")
    runner.stop()
    db.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
