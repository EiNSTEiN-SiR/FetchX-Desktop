"""Test helpers: an in-process HTTP file server with fault injection."""

from __future__ import annotations

import asyncio
import mimetypes
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from aiohttp import web

from core.database import Database
from core.engine import DownloadEngine, EngineConfig

_RANGE = re.compile(r"bytes=(\d+)-(\d*)")


MISSING: list[str] = []  # paths a test server could not find (shown in assertion messages)


class FileServer:
    """Serves ``files`` with Range support and switchable misbehaviour."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.ranges = True  # honour Range / advertise Accept-Ranges
        self.no_length = False  # chunked, unknown length
        self.reject_head = False  # answer HEAD with 405
        self.delay = 0.0  # sleep after each 32 KiB chunk
        self.slow_from_zero = 0.0  # extra delay only for requests starting at byte 0
        self.drop_next: list[int] = []  # drop the next request(s) after N body bytes
        self.valid_token: str | None = None  # require ?token=<valid_token>, else 403
        self.etag = '"v1"'
        self.disposition: dict[str, str] = {}
        self.content_types: dict[str, str] = {}
        self.requests: list[tuple[str, str, str | None]] = []
        self.bytes_sent = 0
        self.base = ""
        self._runner: web.AppRunner | None = None

    def url(self, path: str) -> str:
        return self.base + path

    def range_starts(self) -> list[int]:
        out = []
        for method, _path, rng in self.requests:
            if method == "GET" and rng:
                m = _RANGE.match(rng)
                if m:
                    out.append(int(m.group(1)))
        return out

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        rng_header = request.headers.get("Range")
        self.requests.append((request.method, request.path, rng_header))
        data = self.files.get(request.path)
        if data is None:
            MISSING.append(request.path_qs)
            print(f"FileServer 404: {request.method} {request.path_qs}; known: {sorted(self.files)[:20]}")
            return web.Response(status=404)
        if self.valid_token is not None and request.query.get("token") != self.valid_token:
            return web.Response(status=403)
        if request.method == "HEAD" and self.reject_head:
            return web.Response(status=405)

        headers = {
            "Content-Type": self.content_types.get(request.path)
            or mimetypes.guess_type(request.path)[0]
            or "application/octet-stream",
            "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT",
        }
        if not self.no_length:
            headers["ETag"] = self.etag
        if request.path in self.disposition:
            headers["Content-Disposition"] = self.disposition[request.path]
        if self.ranges and not self.no_length:
            headers["Accept-Ranges"] = "bytes"

        start, end, status = 0, len(data) - 1, 200
        if_range = request.headers.get("If-Range")
        if (
            rng_header
            and self.ranges
            and not self.no_length
            and (if_range is None or if_range == self.etag)
        ):
            m = _RANGE.match(rng_header)
            if m:
                start = int(m.group(1))
                end = min(int(m.group(2)) if m.group(2) else len(data) - 1, len(data) - 1)
                if start >= len(data):
                    return web.Response(status=416)
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        length = end - start + 1
        if not self.no_length:
            headers["Content-Length"] = str(length)

        resp = web.StreamResponse(status=status, headers=headers)
        if self.no_length and request.method == "GET":
            resp.enable_chunked_encoding()
        await resp.prepare(request)
        if request.method == "HEAD":
            return resp

        budget = self.drop_next.pop(0) if self.drop_next else None
        sent, pos = 0, start
        while pos <= end:
            chunk = data[pos : min(pos + 32 * 1024, end + 1)]
            if budget is not None and sent + len(chunk) > budget:
                chunk = chunk[: max(0, budget - sent)]
                if chunk:
                    await resp.write(chunk)
                    self.bytes_sent += len(chunk)
                request.transport.close()  # simulate a network drop
                return resp
            await resp.write(chunk)
            self.bytes_sent += len(chunk)
            sent += len(chunk)
            pos += len(chunk)
            delay = self.delay + (self.slow_from_zero if start == 0 else 0.0)
            if delay:
                await asyncio.sleep(delay)
        await resp.write_eof()
        return resp

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.base = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()


@asynccontextmanager
async def file_server(files: dict[str, bytes]) -> AsyncIterator[FileServer]:
    server = FileServer(files)
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def make_engine(tmp: Path, **cfg) -> tuple[Database, DownloadEngine]:
    db = Database(tmp / "fetchx.db")
    db.set_setting("download_dir", str(tmp / "dl"))
    config = EngineConfig(
        trust_env=False,  # never route 127.0.0.1 through a sandbox proxy
        backoff_base=0.02,
        backoff_max=0.2,
        checkpoint_interval=0.1,
        sample_interval=0.05,
        **cfg,
    )
    return db, DownloadEngine(db, config)


@asynccontextmanager
async def running_engine(tmp: Path, **cfg) -> AsyncIterator[tuple[DownloadEngine, Database]]:
    db, engine = make_engine(tmp, **cfg)
    await engine.start()
    try:
        yield engine, db
    finally:
        await engine.close()
        db.close()


async def wait_for(db: Database, download_id: int, statuses: set[str], timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rec = db.get_download(download_id)
        if rec and rec.status in statuses:
            return rec
        await asyncio.sleep(0.02)
    rec = db.get_download(download_id)
    raise AssertionError(
        f"timed out waiting for {statuses}; last status: {rec.status if rec else None} "
        f"({rec.error if rec else ''}); 404s: {MISSING[-5:]}"
    )


async def wait_progress(engine: DownloadEngine, download_id: int, fraction: float, timeout: float = 30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = engine.snapshot(download_id)
        if snap and snap.total > 0 and snap.downloaded >= snap.total * fraction:
            return snap
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for progress")
