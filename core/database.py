"""SQLite persistence layer for FetchX.

Stores download records, per-chunk byte offsets (for crash-safe resume),
queues and application settings.

Design notes
------------
* One connection, guarded by an RLock, opened with ``check_same_thread=False``
  so the GUI thread (reads) and the engine thread (writes) can share it.
* WAL journal + ``synchronous=NORMAL``: commits are atomic and the database
  cannot be corrupted by a crash. The engine fsyncs the data file *before* it
  commits offsets, so persisted offsets never run ahead of data on disk.
* Schema changes go through ``MIGRATIONS`` and ``PRAGMA user_version``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence

DEFAULT_QUEUE_ID = 1
UNKNOWN_SIZE = -1


class Status(StrEnum):
    QUEUED = "queued"
    CONNECTING = "connecting"
    DOWNLOADING = "downloading"
    PAUSED = "paused"
    COMPLETED = "completed"
    ERROR = "error"
    EXPIRED = "expired"  # link rejected (401/403/404/410): needs "Refresh Download Address"


ACTIVE_STATUSES = frozenset({Status.CONNECTING, Status.DOWNLOADING})
UNFINISHED_STATUSES = frozenset(set(Status) - {Status.COMPLETED})

DEFAULT_SETTINGS: dict[str, Any] = {
    "download_dir": "",  # empty -> ~/Downloads
    "max_connections": 8,  # 8 / 16 / 32
    "max_active_downloads": 4,
    "global_speed_limit": 0,  # bytes/s, 0 = unlimited
    "theme": "system",  # system | dark | light
    "category_folders": True,  # route files into Video/Music/... subfolders
    "category_dirs": {},  # per-category folder overrides {"Video": "D:\\Videos"}
    "ffmpeg_location": "",  # empty -> PATH / next to the executable
    "ipc_port": 9632,
    "ipc_token": "",  # generated on first run; paste it into the browser extension
    "ipc_allowed_extensions": [],  # empty = any browser extension that presents the token
    "intercept_downloads": True,  # browser extension hands downloads to FetchX
    "intercept_min_size": 0,  # bytes; smaller downloads stay in the browser
    "intercept_exclude_domains": [],
    "intercept_extensions": [],  # empty = intercept every file type
    "video_overlay": True,  # "Download with FetchX" button over videos
    "confirm_browser_downloads": False,  # ask in a dialog before taking over a browser download
    "start_minimized": False,
    "last_save_dir": "",
    "clipboard_monitor": True,
    "minimize_to_tray": True,
    "floating_widget": False,
}
_MISSING = object()


def default_data_dir() -> Path:
    """Per-user application data directory (``%APPDATA%\\FetchX`` on Windows)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    path = Path(base) / "FetchX"
    path.mkdir(parents=True, exist_ok=True)
    return path


def default_db_path() -> Path:
    return default_data_dir() / "fetchx.db"


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class DownloadRecord:
    id: int
    url: str
    filename: str
    save_dir: str
    category: str = ""
    description: str = ""
    headers: dict[str, str] = field(default_factory=dict)  # Referer, Cookie, UA, Authorization...
    total_size: int = UNKNOWN_SIZE
    downloaded: int = 0
    status: Status = Status.PAUSED
    error: str = ""
    accepts_ranges: Optional[bool] = None  # None = not probed yet
    filename_locked: bool = False  # True: the user chose the name, probing must not rename it
    etag: str = ""
    last_modified: str = ""
    content_type: str = ""
    connections: int = 0  # 0 = use the default
    speed_limit: int = 0  # bytes/second, 0 = unlimited
    queue_id: Optional[int] = None
    kind: str = "http"  # "http" | "video"
    extra: dict[str, Any] = field(default_factory=dict)
    created_at: float = 0.0
    last_try: Optional[float] = None
    finished_at: Optional[float] = None

    @property
    def probed(self) -> bool:
        return self.accepts_ranges is not None

    @property
    def path(self) -> str:
        return os.path.join(self.save_dir, self.filename)

    @property
    def part_path(self) -> str:
        return self.path + ".fetchx"


@dataclass(slots=True)
class ChunkRecord:
    idx: int
    start: int
    end: int  # inclusive; -1 when the size is unknown
    pos: int  # next byte to download

    @property
    def done(self) -> bool:
        return self.end >= 0 and self.pos > self.end


@dataclass(slots=True)
class QueueRecord:
    id: int
    name: str
    max_concurrent: int = 2
    enabled: bool = True
    start_time: str = ""  # "HH:MM" local time, empty = no scheduled start
    stop_time: str = ""
    days: int = 127  # bit 0 = Monday ... bit 6 = Sunday
    post_action: str = "none"  # none | exit | sleep | shutdown
    position: int = 0


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

MIGRATIONS: list[str] = [
    """
    CREATE TABLE queues (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        name           TEXT    NOT NULL UNIQUE,
        max_concurrent INTEGER NOT NULL DEFAULT 2,
        enabled        INTEGER NOT NULL DEFAULT 1,
        start_time     TEXT    NOT NULL DEFAULT '',
        stop_time      TEXT    NOT NULL DEFAULT '',
        days           INTEGER NOT NULL DEFAULT 127,
        post_action    TEXT    NOT NULL DEFAULT 'none',
        position       INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE downloads (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        url             TEXT    NOT NULL,
        filename        TEXT    NOT NULL,
        save_dir        TEXT    NOT NULL,
        category        TEXT    NOT NULL DEFAULT '',
        description     TEXT    NOT NULL DEFAULT '',
        headers         TEXT    NOT NULL DEFAULT '{}',
        total_size      INTEGER NOT NULL DEFAULT -1,
        downloaded      INTEGER NOT NULL DEFAULT 0,
        status          TEXT    NOT NULL DEFAULT 'paused',
        error           TEXT    NOT NULL DEFAULT '',
        accepts_ranges  INTEGER,
        filename_locked INTEGER NOT NULL DEFAULT 0,
        etag            TEXT    NOT NULL DEFAULT '',
        last_modified   TEXT    NOT NULL DEFAULT '',
        content_type    TEXT    NOT NULL DEFAULT '',
        connections     INTEGER NOT NULL DEFAULT 0,
        speed_limit     INTEGER NOT NULL DEFAULT 0,
        queue_id        INTEGER REFERENCES queues(id) ON DELETE SET NULL,
        kind            TEXT    NOT NULL DEFAULT 'http',
        extra           TEXT    NOT NULL DEFAULT '{}',
        created_at      REAL    NOT NULL,
        last_try        REAL,
        finished_at     REAL
    );
    CREATE INDEX idx_downloads_status ON downloads(status);
    CREATE INDEX idx_downloads_queue  ON downloads(queue_id);

    CREATE TABLE chunks (
        download_id INTEGER NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
        idx         INTEGER NOT NULL,
        start       INTEGER NOT NULL,
        "end"       INTEGER NOT NULL,
        pos         INTEGER NOT NULL,
        PRIMARY KEY (download_id, idx)
    ) WITHOUT ROWID;

    CREATE TABLE settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    INSERT INTO queues (id, name, max_concurrent, position) VALUES (1, 'Main queue', 4, 0);
    """,
]

_DOWNLOAD_FIELDS = (
    "url filename save_dir category description headers total_size downloaded status error "
    "accepts_ranges filename_locked etag last_modified content_type connections speed_limit "
    "queue_id kind extra created_at last_try finished_at"
).split()
_QUEUE_FIELDS = "name max_concurrent enabled start_time stop_time days post_action position".split()
_JSON_COLUMNS = {"headers", "extra"}
_BOOL_COLUMNS = {"filename_locked", "enabled"}


class Database:
    """Thread-safe wrapper around a single SQLite connection."""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = str(path) if path is not None else str(default_db_path())
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    # ------------------------------------------------------------------ infra

    def _migrate(self) -> None:
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for target, script in enumerate(MIGRATIONS[version:], start=version + 1):
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in (s.strip() for s in script.split(";")):
                        if stmt:
                            self._conn.execute(stmt)
                    self._conn.execute(f"PRAGMA user_version={target}")
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Atomic block. Re-entrant: nested use joins the outer transaction."""
        with self._lock:
            outer = self._tx_depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield self._conn
            except BaseException:
                self._tx_depth -= 1
                if outer:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth -= 1
                if outer:
                    self._conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()

    # -------------------------------------------------------------- downloads

    def add_download(self, url: str, filename: str, save_dir: str, **fields: Any) -> int:
        fields.setdefault("created_at", time.time())
        unknown = set(fields) - set(_DOWNLOAD_FIELDS)
        if unknown:
            raise ValueError(f"unknown download field(s): {', '.join(sorted(unknown))}")
        row = {"url": url, "filename": filename, "save_dir": save_dir, **fields}
        cols = list(row)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO downloads ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [_encode(c, row[c]) for c in cols],
            )
            return int(cur.lastrowid)

    def update_download(self, download_id: int, **changes: Any) -> None:
        if not changes:
            return
        unknown = set(changes) - set(_DOWNLOAD_FIELDS)
        if unknown:
            raise ValueError(f"unknown download field(s): {', '.join(sorted(unknown))}")
        assignments = ", ".join(f"{c}=?" for c in changes)
        with self._lock:
            self._conn.execute(
                f"UPDATE downloads SET {assignments} WHERE id=?",
                (*[_encode(c, v) for c, v in changes.items()], download_id),
            )

    def get_download(self, download_id: int) -> Optional[DownloadRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM downloads WHERE id=?", (download_id,)).fetchone()
        return _to_download(row) if row else None

    def list_downloads(
        self,
        *,
        statuses: Iterable[str] | None = None,
        category: str | None = None,
        queue_id: int | None = None,
        search: str | None = None,
        kind: str | None = None,
    ) -> list[DownloadRecord]:
        where: list[str] = []
        args: list[Any] = []
        if statuses is not None:
            statuses = [str(s) for s in statuses]
            if not statuses:
                return []
            where.append(f"status IN ({', '.join('?' * len(statuses))})")
            args.extend(statuses)
        if category:
            where.append("category=?")
            args.append(category)
        if queue_id is not None:
            where.append("queue_id=?")
            args.append(queue_id)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if search:
            like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(filename LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\')")
            args.extend([like, like])
        sql = "SELECT * FROM downloads"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY id", args).fetchall()
        return [_to_download(r) for r in rows]

    def delete_download(self, download_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM downloads WHERE id=?", (download_id,))

    def clear_history(self) -> int:
        """Remove finished downloads from the list (files on disk are untouched)."""
        with self._lock:
            return self._conn.execute(
                "DELETE FROM downloads WHERE status=?", (str(Status.COMPLETED),)
            ).rowcount

    def filename_in_use(self, save_dir: str, filename: str, exclude_id: int = 0) -> bool:
        """True if another unfinished download already targets this path."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM downloads WHERE id<>? AND status<>? "
                "AND lower(save_dir)=lower(?) AND lower(filename)=lower(?) LIMIT 1",
                (exclude_id, str(Status.COMPLETED), save_dir, filename),
            ).fetchone()
        return row is not None

    def names_in_use(self, save_dir: str, exclude_id: int = 0) -> list[str]:
        """Filenames of unfinished downloads that will land in ``save_dir``."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT filename FROM downloads WHERE id<>? AND status<>? AND lower(save_dir)=lower(?)",
                (exclude_id, str(Status.COMPLETED), save_dir),
            ).fetchall()
        return [r["filename"] for r in rows]

    def recover_interrupted(self) -> list[int]:
        """After a crash/kill, downloads still marked active become paused."""
        stale = [str(Status.QUEUED), str(Status.CONNECTING), str(Status.DOWNLOADING)]
        marks = ", ".join("?" * len(stale))
        with self.transaction() as conn:
            ids = [r["id"] for r in conn.execute(f"SELECT id FROM downloads WHERE status IN ({marks})", stale)]
            conn.execute(
                f"UPDATE downloads SET status=? WHERE status IN ({marks})", [str(Status.PAUSED), *stale]
            )
        return ids

    # ----------------------------------------------------------------- chunks

    def save_progress(
        self, download_id: int, downloaded: int, chunks: Sequence[tuple[int, int, int, int]]
    ) -> None:
        """Atomically replace the chunk table and the aggregate counter.

        ``chunks`` is a sequence of ``(idx, start, end, pos)``. Both are written
        in one transaction so they can never disagree after a crash.
        """
        with self.transaction() as conn:
            conn.execute("DELETE FROM chunks WHERE download_id=?", (download_id,))
            conn.executemany(
                'INSERT INTO chunks (download_id, idx, start, "end", pos) VALUES (?,?,?,?,?)',
                [(download_id, *c) for c in chunks],
            )
            conn.execute("UPDATE downloads SET downloaded=? WHERE id=?", (downloaded, download_id))

    def load_chunks(self, download_id: int) -> list[ChunkRecord]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT idx, start, "end", pos FROM chunks WHERE download_id=? ORDER BY start',
                (download_id,),
            ).fetchall()
        return [ChunkRecord(r["idx"], r["start"], r["end"], r["pos"]) for r in rows]

    def clear_chunks(self, download_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM chunks WHERE download_id=?", (download_id,))

    # ----------------------------------------------------------------- queues

    def create_queue(self, name: str, **fields: Any) -> int:
        unknown = set(fields) - set(_QUEUE_FIELDS)
        if unknown:
            raise ValueError(f"unknown queue field(s): {', '.join(sorted(unknown))}")
        row = {"name": name, **fields}
        cols = list(row)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO queues ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                [_encode(c, row[c]) for c in cols],
            )
            return int(cur.lastrowid)

    def update_queue(self, queue_id: int, **changes: Any) -> None:
        unknown = set(changes) - set(_QUEUE_FIELDS)
        if unknown:
            raise ValueError(f"unknown queue field(s): {', '.join(sorted(unknown))}")
        if not changes:
            return
        with self._lock:
            self._conn.execute(
                f"UPDATE queues SET {', '.join(f'{c}=?' for c in changes)} WHERE id=?",
                (*[_encode(c, v) for c, v in changes.items()], queue_id),
            )

    def list_queues(self) -> list[QueueRecord]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM queues ORDER BY position, id").fetchall()
        return [_to_queue(r) for r in rows]

    def get_queue(self, queue_id: int) -> Optional[QueueRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM queues WHERE id=?", (queue_id,)).fetchone()
        return _to_queue(row) if row else None

    def delete_queue(self, queue_id: int) -> None:
        if queue_id == DEFAULT_QUEUE_ID:
            raise ValueError("the main queue cannot be deleted")
        with self._lock:
            self._conn.execute("DELETE FROM queues WHERE id=?", (queue_id,))

    # --------------------------------------------------------------- settings

    def get_setting(self, key: str, default: Any = _MISSING) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is not None:
            try:
                return json.loads(row["value"])
            except json.JSONDecodeError:
                pass
        if default is not _MISSING:
            return default
        return DEFAULT_SETTINGS.get(key)

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )

    def all_settings(self) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except json.JSONDecodeError:
                continue
        return out


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _encode(column: str, value: Any) -> Any:
    if column in _JSON_COLUMNS:
        return json.dumps(value or {}, separators=(",", ":"), sort_keys=True)
    if column in _BOOL_COLUMNS:
        return int(bool(value))
    if column == "accepts_ranges":
        return None if value is None else int(bool(value))
    if isinstance(value, StrEnum):
        return str(value)
    return value


def _to_download(row: sqlite3.Row) -> DownloadRecord:
    data: dict[str, Any] = {}
    for col in _DOWNLOAD_FIELDS:
        value = row[col]
        if col in _JSON_COLUMNS:
            try:
                value = json.loads(value) if value else {}
            except json.JSONDecodeError:
                value = {}
        elif col in _BOOL_COLUMNS:
            value = bool(value)
        elif col == "accepts_ranges":
            value = None if value is None else bool(value)
        elif col == "status":
            try:
                value = Status(value)
            except ValueError:
                value = Status.ERROR
        data[col] = value
    return DownloadRecord(id=row["id"], **data)


def _to_queue(row: sqlite3.Row) -> QueueRecord:
    return QueueRecord(
        id=row["id"], name=row["name"], max_concurrent=row["max_concurrent"],
        enabled=bool(row["enabled"]), start_time=row["start_time"], stop_time=row["stop_time"],
        days=row["days"], post_action=row["post_action"], position=row["position"],
    )
