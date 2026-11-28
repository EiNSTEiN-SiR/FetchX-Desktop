"""Local HTTP + WebSocket API for the FetchX browser extension (``127.0.0.1:9632``).

A localhost server is reachable by *every web page the user visits*, so it is locked down:

* binds to loopback only, and rejects any ``Host`` header that is not loopback + our port
  (defeats DNS-rebinding);
* any request carrying an ``Origin`` must come from a browser *extension*
  (``chrome-extension://`` / ``moz-extension://``, optionally limited to configured IDs);
  ``http(s)`` origins - i.e. web pages - are always refused, including WebSocket upgrades;
* every endpoint except ``/ping`` and ``/pair`` needs the shared secret (``ipc_token`` setting)
  as ``Authorization: Bearer <token>``; the WebSocket authenticates with its first message;
* the extension obtains the token by pasting it from Settings, or through ``/pair`` while the
  user has explicitly opened a short pairing window in the app;
* JSON bodies are size-limited, only http(s) URLs are accepted and only a whitelist of request
  headers (Referer, Cookie, User-Agent, ...) is forwarded to downloads.

Endpoints (JSON)::

    GET  /ping                      {ok, app, version}                         no auth
    POST /pair                      {token}                                    only while pairing is open
    GET  /config                    interception settings for the extension
    GET  /status                    {speed, active, queued}
    POST /add                       {url, filename?, referer?, cookies?, user_agent?, mode?}
    POST /video/probe               {url, headers?} -> title, thumbnail, duration, choices[]
    POST /video/add                 {url, choice?, title?, headers?}
    GET  /downloads                 [{id, filename, status, ...}]
    GET  /downloads/{id}
    POST /downloads/{id}/pause | /resume | /remove
    GET  /ws                        WebSocket: send {"type":"auth","token":...}, then receive
                                    {"type":"event","kind":...,"id":...,"snapshot":{...}}
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hmac
import json
import logging
import secrets
import time
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

from .database import Database, DownloadRecord, Status
from .engine import EngineEvent, Snapshot
from .queue_manager import QueueManager
from .video_grabber import VideoError, VideoInfo

log = logging.getLogger("fetchx.ipc")

APP_NAME = "FetchX"
DEFAULT_PORT = 9632
MAX_BODY = 1024 * 1024
PUBLIC_PATHS = {"/ping", "/pair"}
FORWARDED_HEADERS = {"referer", "cookie", "user-agent", "authorization", "accept-language", "origin"}
EXTENSION_SCHEMES = ("chrome-extension://", "moz-extension://")
DUPLICATE_WINDOW = 3.0  # seconds: browsers sometimes fire the same download twice
PROBE_TTL = 600.0
WS_PROGRESS_INTERVAL = 0.5


class IPCError(Exception):
    """The server could not start (usually: the port is taken by another FetchX)."""


@dataclasses.dataclass(slots=True)
class AddRequest:
    """A download the browser wants FetchX to take over."""

    url: str
    headers: dict[str, str]
    filename: Optional[str] = None
    mode: str = "now"
    size: int = -1
    mime: str = ""
    page_url: str = ""
    title: str = ""
    source: str = "extension"


AddHandler = Callable[[AddRequest], Awaitable[Optional[int]]]


# --------------------------------------------------------------------------- #
# JSON helpers
# --------------------------------------------------------------------------- #


def snapshot_to_dict(snap: Optional[Snapshot]) -> Optional[dict[str, Any]]:
    if snap is None:
        return None
    return {
        "id": snap.id, "status": str(snap.status), "filename": snap.filename,
        "downloaded": snap.downloaded, "total": snap.total, "speed": snap.speed,
        "eta": snap.eta, "chunks": [list(c) for c in snap.chunks],
        "connections": snap.connections, "note": snap.note, "error": snap.error,
    }


def record_to_dict(rec: DownloadRecord) -> dict[str, Any]:
    return {
        "id": rec.id, "url": rec.url, "filename": rec.filename, "save_dir": rec.save_dir,
        "category": rec.category, "status": str(rec.status), "kind": rec.kind,
        "total": rec.total_size, "downloaded": rec.downloaded, "error": rec.error,
        "queue_id": rec.queue_id, "created_at": rec.created_at,
    }


def video_info_to_dict(info: VideoInfo) -> dict[str, Any]:
    return {
        "title": info.title, "extractor": info.extractor, "duration": info.duration,
        "uploader": info.uploader, "thumbnail": info.thumbnail, "is_live": info.is_live,
        "ffmpeg": info.ffmpeg,
        "choices": [
            {"key": c.key, "label": c.label, "kind": c.kind, "height": c.height, "fps": c.fps,
             "codec": c.codec, "container": c.container, "size": c.size}
            for c in info.choices
        ],
    }


def clean_headers(payload: dict[str, Any]) -> dict[str, str]:
    """Whitelist what the browser may forward; refuse anything with line breaks."""
    out: dict[str, str] = {}

    def put(name: str, value: Any) -> None:
        if isinstance(value, str) and value and len(value) <= 8192 and "\r" not in value and "\n" not in value:
            out[name] = value

    put("Referer", payload.get("referer"))
    put("Cookie", payload.get("cookies"))
    put("User-Agent", payload.get("user_agent"))
    extra = payload.get("headers")
    if isinstance(extra, dict):
        for k, v in extra.items():
            if isinstance(k, str) and k.lower() in FORWARDED_HEADERS:
                put("-".join(p.capitalize() for p in k.split("-")), v)
    return out


def valid_http_url(url: Any) -> bool:
    if not isinstance(url, str) or not url or len(url) > 8192:
        return False
    parts = urlsplit(url.strip())
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


class _BadRequest(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- #
# Server
# --------------------------------------------------------------------------- #


class IPCServer:
    def __init__(
        self,
        db: Database,
        manager: QueueManager,
        *,
        host: str = "127.0.0.1",
        port: Optional[int] = None,
        add_handler: Optional[AddHandler] = None,
        version: str = "1.0.0",
    ) -> None:
        self.db = db
        self.manager = manager
        self.host = host
        self._requested_port = db.get_setting("ipc_port") if port is None else port
        self.port = int(self._requested_port or DEFAULT_PORT)
        self.add_handler = add_handler or self._default_add
        self.version = version
        self._runner: Optional[web.AppRunner] = None
        self._pairing_until = 0.0
        self._recent: dict[str, tuple[float, Optional[int]]] = {}
        self._probes: dict[str, tuple[float, VideoInfo]] = {}
        self._clients: set["_WsClient"] = set()
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._bad_auth = 0
        if not db.get_setting("ipc_token"):
            db.set_setting("ipc_token", secrets.token_urlsafe(32))

    # ------------------------------------------------------------- lifecycle

    @property
    def token(self) -> str:
        return str(self.db.get_setting("ipc_token") or "")

    def regenerate_token(self) -> str:
        """Invalidate every paired extension."""
        self.db.set_setting("ipc_token", secrets.token_urlsafe(32))
        return self.token

    def open_pairing(self, seconds: float = 60.0) -> None:
        """Let an extension fetch the token through ``POST /pair`` for a short time."""
        self._pairing_until = time.monotonic() + seconds

    def close_pairing(self) -> None:
        self._pairing_until = 0.0

    @property
    def pairing_open(self) -> bool:
        return time.monotonic() < self._pairing_until

    async def start(self) -> None:
        app = web.Application(middlewares=[self._security], client_max_size=MAX_BODY)
        r = app.router
        r.add_get("/ping", self._ping)
        r.add_post("/pair", self._pair)
        r.add_get("/config", self._config)
        r.add_get("/status", self._status)
        r.add_post("/add", self._add)
        r.add_post("/video/probe", self._video_probe)
        r.add_post("/video/add", self._video_add)
        r.add_get("/downloads", self._list)
        r.add_get("/downloads/{id:\\d+}", self._get)
        r.add_post("/downloads/{id:\\d+}/{action:pause|resume|remove}", self._control)
        r.add_get("/ws", self._ws)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        try:
            await site.start()
        except OSError as exc:
            await self._runner.cleanup()
            self._runner = None
            raise IPCError(f"Cannot listen on {self.host}:{self.port} ({exc.strerror or exc}). Is FetchX already running?") from exc
        if self.port == 0:  # ephemeral port (tests)
            self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self._unsubscribe = self.manager.subscribe(self._on_event)

    async def stop(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for client in list(self._clients):
            await client.close()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------- security

    def _allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"[::1]:{self.port}"}

    def _origin_ok(self, origin: str) -> bool:
        if not origin.startswith(EXTENSION_SCHEMES):
            return False  # web pages (http/https/null/file) never talk to this server
        allowed = self.db.get_setting("ipc_allowed_extensions") or []
        if not allowed:
            return True
        ident = origin.split("://", 1)[1].rstrip("/")
        return ident in allowed

    def _token_ok(self, supplied: str) -> bool:
        expected = self.token
        return bool(expected) and hmac.compare_digest(supplied.encode(), expected.encode())

    @web.middleware
    async def _security(self, request: web.Request, handler: Callable[..., Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        if request.headers.get("Host", "").lower() not in self._allowed_hosts():
            return _error(403, "bad host")
        origin = request.headers.get("Origin")
        if origin is not None and not self._origin_ok(origin):
            return _error(403, "origin not allowed")
        if request.method == "OPTIONS":
            return _with_cors(web.Response(status=204), origin)
        if request.path not in PUBLIC_PATHS and request.path != "/ws":
            header = request.headers.get("Authorization", "")
            supplied = header[7:] if header.lower().startswith("bearer ") else ""
            if not self._token_ok(supplied):
                await self._penalise()
                return _with_cors(_error(401, "missing or invalid token"), origin)
        try:
            response = await handler(request)
        except _BadRequest as exc:
            response = _error(exc.status, str(exc))
        except web.HTTPException as exc:  # router 404/405 etc. - keep the JSON contract
            response = _error(exc.status, exc.reason or "error")
        except Exception:
            log.exception("IPC handler failed")
            response = _error(500, "internal error")
        return _with_cors(response, origin)

    async def _penalise(self) -> None:
        """Slow down token guessing."""
        self._bad_auth += 1
        await asyncio.sleep(min(2.0, 0.05 * self._bad_auth))

    # ------------------------------------------------------------- handlers

    async def _ping(self, request: web.Request) -> web.Response:
        return _ok(app=APP_NAME, version=self.version, pairing=self.pairing_open)

    async def _pair(self, request: web.Request) -> web.Response:
        if request.headers.get("Origin") is None:
            raise _BadRequest("pairing is only available to browser extensions", 403)
        if not self.pairing_open:
            raise _BadRequest("pairing is closed - open it from FetchX settings first", 403)
        self.close_pairing()  # one token hand-out per window
        return _ok(token=self.token)

    async def _config(self, request: web.Request) -> web.Response:
        g = self.db.get_setting
        return _ok(
            intercept=bool(g("intercept_downloads")), min_size=int(g("intercept_min_size") or 0),
            exclude_domains=list(g("intercept_exclude_domains") or []),
            extensions=[e.lower().lstrip(".") for e in (g("intercept_extensions") or [])],
            video_overlay=bool(g("video_overlay")),
        )

    async def _status(self, request: web.Request) -> web.Response:
        rows = self.db.list_downloads()
        return _ok(
            speed=self.manager.total_speed,
            active=sum(1 for r in rows if r.status in (Status.CONNECTING, Status.DOWNLOADING)),
            queued=sum(1 for r in rows if r.status == Status.QUEUED),
        )

    async def _json(self, request: web.Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise _BadRequest("body must be JSON")
        if not isinstance(data, dict):
            raise _BadRequest("body must be a JSON object")
        return data

    async def _add(self, request: web.Request) -> web.Response:
        data = await self._json(request)
        url = data.get("url")
        if not valid_http_url(url):
            raise _BadRequest("a valid http(s) url is required")
        url = url.strip()
        mode = data.get("mode", "now")
        if mode not in ("now", "queue", "later"):
            raise _BadRequest("mode must be now, queue or later")
        filename = data.get("filename")
        req = AddRequest(
            url=url, headers=clean_headers(data), mode=mode,
            filename=filename if isinstance(filename, str) and filename.strip() else None,
            size=int(data["size"]) if isinstance(data.get("size"), (int, float)) else -1,
            mime=str(data.get("mime") or "")[:200], page_url=str(data.get("page_url") or "")[:2048],
            title=str(data.get("title") or "")[:300],
        )
        now = time.monotonic()
        self._recent = {u: v for u, v in self._recent.items() if now - v[0] < DUPLICATE_WINDOW}
        if url in self._recent:
            return _ok(id=self._recent[url][1], duplicate=True)
        try:
            download_id = await self.add_handler(req)
        except ValueError as exc:
            raise _BadRequest(str(exc))
        self._recent[url] = (now, download_id)
        return _ok(id=download_id, cancelled=download_id is None)

    async def _default_add(self, req: AddRequest) -> Optional[int]:
        return await self.manager.add(
            req.url, mode=req.mode, filename=req.filename, headers=req.headers or None,
        )

    async def _probe(self, url: str, headers: dict[str, str]) -> VideoInfo:
        grabber = self.manager.grabber
        if grabber is None:
            raise _BadRequest("video downloads are not available", 501)
        now = time.monotonic()
        self._probes = {u: v for u, v in self._probes.items() if now - v[0] < PROBE_TTL}
        cached = self._probes.get(url)
        if cached:
            return cached[1]
        try:
            info = await grabber.probe(url, headers or None)
        except VideoError as exc:
            raise _BadRequest(str(exc), 422)
        if len(self._probes) >= 32:
            self._probes.pop(next(iter(self._probes)))
        self._probes[url] = (now, info)
        return info

    async def _video_probe(self, request: web.Request) -> web.Response:
        data = await self._json(request)
        if not valid_http_url(data.get("url")):
            raise _BadRequest("a valid http(s) url is required")
        info = await self._probe(data["url"].strip(), clean_headers(data))
        return _ok(info=video_info_to_dict(info))

    async def _video_add(self, request: web.Request) -> web.Response:
        data = await self._json(request)
        if not valid_http_url(data.get("url")):
            raise _BadRequest("a valid http(s) url is required")
        url, headers = data["url"].strip(), clean_headers(data)
        info = await self._probe(url, headers)
        key = data.get("choice") or "best"
        choice = next((c for c in info.choices if c.key == key), None)
        if choice is None:
            raise _BadRequest(f"unknown choice {key!r}")
        download_id = await self.manager.add(
            url, info=info, choice=choice, headers=headers or None,
            title=str(data.get("title") or info.title)[:300],
            mode=data.get("mode", "now") if data.get("mode") in ("now", "queue", "later") else "now",
        )
        return _ok(id=download_id)

    async def _list(self, request: web.Request) -> web.Response:
        return _ok(downloads=[record_to_dict(r) for r in self.db.list_downloads()])

    async def _get(self, request: web.Request) -> web.Response:
        did = int(request.match_info["id"])
        rec = self.db.get_download(did)
        if rec is None:
            raise _BadRequest("no such download", 404)
        return _ok(download=record_to_dict(rec), snapshot=snapshot_to_dict(self.manager.snapshot(did)))

    async def _control(self, request: web.Request) -> web.Response:
        did, action = int(request.match_info["id"]), request.match_info["action"]
        if self.db.get_download(did) is None:
            raise _BadRequest("no such download", 404)
        if action == "pause":
            await self.manager.pause(did)
        elif action == "resume":
            await self.manager.start_download(did)
        else:
            await self.manager.remove(did)
        return _ok()

    # ------------------------------------------------------------ websocket

    async def _ws(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=64 * 1024)
        await ws.prepare(request)
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=5.0)
            auth = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
        except (asyncio.TimeoutError, json.JSONDecodeError, TypeError):
            auth = {}
        if auth.get("type") != "auth" or not self._token_ok(str(auth.get("token") or "")):
            await self._penalise()
            await ws.close(code=4401, message=b"unauthorized")
            return ws
        client = _WsClient(ws)
        self._clients.add(client)
        await ws.send_json({"type": "ready", "app": APP_NAME, "version": self.version})
        sender = asyncio.create_task(client.pump())
        try:
            async for incoming in ws:
                if incoming.type == WSMsgType.TEXT:
                    with contextlib.suppress(json.JSONDecodeError):
                        if json.loads(incoming.data).get("type") == "ping":
                            await ws.send_json({"type": "pong"})
        finally:
            self._clients.discard(client)
            sender.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender
        return ws

    def _on_event(self, event: EngineEvent) -> None:
        if not self._clients:
            return
        payload = {
            "type": "event", "kind": event.kind, "id": event.download_id,
            "snapshot": snapshot_to_dict(event.snapshot),
        }
        for client in self._clients:
            client.offer(payload, throttle=event.kind == "progress")


class _WsClient:
    """Per-connection outbox: bounded, with progress events throttled per download."""

    def __init__(self, ws: web.WebSocketResponse) -> None:
        self.ws = ws
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._last_progress: dict[int, float] = {}

    def offer(self, payload: dict[str, Any], *, throttle: bool) -> None:
        if throttle:
            now, did = time.monotonic(), payload["id"]
            if now - self._last_progress.get(did, 0.0) < WS_PROGRESS_INTERVAL:
                return
            self._last_progress[did] = now
        if self._queue.full():  # slow consumer: drop the oldest message rather than grow
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
        self._queue.put_nowait(payload)

    async def pump(self) -> None:
        while True:
            payload = await self._queue.get()
            if self.ws.closed:
                return
            await self.ws.send_json(payload)

    async def close(self) -> None:
        await self.ws.close()


def _ok(**fields: Any) -> web.Response:
    return web.json_response({"ok": True, **fields})


def _error(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def _with_cors(response: web.StreamResponse, origin: Optional[str]) -> web.StreamResponse:
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Vary"] = "Origin"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Private-Network"] = "true"
    return response
