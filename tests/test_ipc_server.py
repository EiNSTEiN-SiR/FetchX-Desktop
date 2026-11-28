from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest

from core.database import DEFAULT_QUEUE_ID, Status
from core.ipc_server import AddRequest, IPCError, IPCServer, clean_headers, valid_http_url
from core.video_grabber import GrabberConfig, VideoGrabber
from tests.helpers import file_server, wait_for
from tests.test_queue_manager import Rig
from tests.test_video_grabber import media, needs_ffmpeg  # noqa: F401  (fixture re-use)

EXT = "chrome-extension://abcdefghijklmnop"


def run(coro, timeout=60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


class Api:
    def __init__(self, rig: Rig, **server_kw):
        self.rig = rig
        self.server = IPCServer(rig.db, rig.mgr, port=0, **server_kw)
        self.http: aiohttp.ClientSession

    async def __aenter__(self):
        await self.server.start()
        self.http = aiohttp.ClientSession(trust_env=False)
        return self

    async def __aexit__(self, *exc):
        await self.http.close()
        await self.server.stop()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server.port}"

    def headers(self, token=True, origin=EXT, **extra):
        h = dict(extra)
        if origin:
            h["Origin"] = origin
        if token:
            h["Authorization"] = f"Bearer {self.server.token}"
        return h

    async def call(self, method, path, body=None, **hk):
        async with self.http.request(method, self.base + path, json=body, headers=self.headers(**hk)) as r:
            return r.status, await r.json(content_type=None), dict(r.headers)


async def make(tmp_path, **kw):
    rig = Rig(tmp_path)
    return rig, Api(rig, **kw)


def test_pure_helpers():
    assert valid_http_url("https://a.com/x") and not valid_http_url("javascript:alert(1)")
    assert not valid_http_url("file:///etc/passwd") and not valid_http_url("") and not valid_http_url(None)
    h = clean_headers({
        "referer": "https://a.com", "cookies": "a=b", "user_agent": "UA",
        "headers": {"x-evil": "1", "Authorization": "Bearer z", "accept-language": "en", "origin": "bad\r\nX: 1"},
    })
    assert h == {"Referer": "https://a.com", "Cookie": "a=b", "User-Agent": "UA",
                 "Authorization": "Bearer z", "Accept-Language": "en"}  # unknown + CRLF values dropped


def test_ping_is_public_but_everything_else_needs_the_token(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            s, body, _ = await api.call("GET", "/ping", token=False)
            assert s == 200 and body["app"] == "FetchX"
            for path in ("/config", "/status", "/downloads"):
                assert (await api.call("GET", path, token=False))[0] == 401
                assert (await api.call("GET", path, token=True))[0] == 200
            s, _, _ = await api.call("GET", "/status", token=False, Authorization="Bearer wrong")
            assert s == 401
            assert len(api.server.token) >= 40
    run(go())


def test_web_pages_and_rebinding_hosts_are_refused(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            for origin in ("https://evil.example", "http://localhost:3000", "null", "file://"):
                s, _, _ = await api.call("GET", "/ping", origin=origin)
                assert s == 403, origin  # even /ping and even with the right token
                s, _, _ = await api.call("POST", "/add", {"url": "http://x/a.zip"}, origin=origin)
                assert s == 403
            s, _, _ = await api.call("GET", "/ping", Host="evil.example:%d" % api.server.port)  # DNS rebinding
            assert s == 403
            s, _, _ = await api.call("GET", "/ping", origin=None)  # curl-style local tool: fine for /ping
            assert s == 200
    run(go())


def test_allowed_extension_ids_and_cors_headers(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            rig.db.set_setting("ipc_allowed_extensions", ["abcdefghijklmnop"])
            s, _, h = await api.call("GET", "/config")
            assert s == 200 and h["Access-Control-Allow-Origin"] == EXT and h["Access-Control-Allow-Private-Network"] == "true"
            assert (await api.call("GET", "/config", origin="chrome-extension://someoneelse"))[0] == 403
            async with api.http.options(api.base + "/add", headers={"Origin": EXT}) as r:
                assert r.status == 204 and "Authorization" in r.headers["Access-Control-Allow-Headers"]
    run(go())


def test_pairing_window(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            s, body, _ = await api.call("POST", "/pair", token=False)
            assert s == 403  # closed by default
            api.server.open_pairing(30)
            assert (await api.call("POST", "/pair", token=False, origin=None))[0] == 403  # extensions only
            s, body, _ = await api.call("POST", "/pair", token=False)
            assert s == 200 and body["token"] == api.server.token
            assert (await api.call("POST", "/pair", token=False))[0] == 403  # one hand-out per window
            old = api.server.token
            new = api.server.regenerate_token()
            assert new != old and (await api.call("GET", "/status", token=True))[0] == 200
            s, _, _ = await api.call("GET", "/status", token=False, Authorization=f"Bearer {old}")
            assert s == 401
    run(go())


def test_add_validation_headers_and_duplicates(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            assert (await api.call("POST", "/add", {"url": "javascript:alert(1)"}))[0] == 400
            assert (await api.call("POST", "/add", {"url": "ftp://x/a.zip"}))[0] == 400
            assert (await api.call("POST", "/add", {"url": "http://x/a.zip", "mode": "weird"}))[0] == 400
            async with api.http.post(api.base + "/add", data="not json", headers=api.headers()) as r:
                assert r.status == 400
            s, body, _ = await api.call("POST", "/add", {
                "url": "http://h/a.zip", "referer": "https://site/page", "cookies": "sid=1",
                "user_agent": "Mozilla", "headers": {"X-Bad": "1"}, "filename": "mine.zip",
            })
            assert s == 200 and body["ok"] and body["id"]
            rec = rig.db.get_download(body["id"])
            assert rec.filename == "mine.zip" and rec.headers == {"Referer": "https://site/page", "Cookie": "sid=1", "User-Agent": "Mozilla"}
            assert rec.status == Status.DOWNLOADING and rec.save_dir.endswith("Compressed")
            s, again, _ = await api.call("POST", "/add", {"url": "http://h/a.zip"})
            assert again["duplicate"] is True and again["id"] == body["id"]
            assert len(rig.db.list_downloads()) == 1
    run(go())


def test_custom_add_handler_can_cancel_or_redirect(tmp_path):
    async def go():
        seen: list[AddRequest] = []

        async def handler(req: AddRequest):
            seen.append(req)
            return None if "cancel" in req.url else await rig.mgr.add(req.url, mode="later")

        rig = Rig(tmp_path)
        api = Api(rig, add_handler=handler)
        async with rig, api:
            s, body, _ = await api.call("POST", "/add", {"url": "http://h/cancel.zip", "size": 10, "mime": "application/zip"})
            assert body["id"] is None and body["cancelled"] is True
            assert seen[0].size == 10 and seen[0].mime == "application/zip"
            s, body, _ = await api.call("POST", "/add", {"url": "http://h/keep.zip"})
            assert rig.db.get_download(body["id"]).status == Status.PAUSED
    run(go())


def test_downloads_endpoints_and_controls(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            did = await rig.mgr.add("http://h/a.mp4", mode="now")
            s, body, _ = await api.call("GET", "/downloads")
            assert [d["id"] for d in body["downloads"]] == [did] and body["downloads"][0]["status"] == "downloading"
            assert (await api.call("GET", f"/downloads/{did}"))[1]["download"]["filename"] == "a.mp4"
            assert (await api.call("GET", "/downloads/999"))[0] == 404
            assert (await api.call("POST", f"/downloads/{did}/pause"))[0] == 200
            assert rig.status(did) == Status.PAUSED
            await api.call("POST", f"/downloads/{did}/resume")
            assert rig.status(did) == Status.DOWNLOADING
            s, body, _ = await api.call("GET", "/status")
            assert body["active"] == 1
            await api.call("POST", f"/downloads/{did}/remove")
            assert rig.db.get_download(did) is None
            assert (await api.call("POST", f"/downloads/{did}/explode"))[0] in (404, 405)
    run(go())


def test_config_reflects_settings(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            rig.db.set_setting("intercept_min_size", 1_000_000)
            rig.db.set_setting("intercept_exclude_domains", ["bank.example"])
            rig.db.set_setting("intercept_extensions", [".ZIP", "exe"])
            _, body, _ = await api.call("GET", "/config")
            assert body["intercept"] is True and body["min_size"] == 1_000_000
            assert body["exclude_domains"] == ["bank.example"] and body["extensions"] == ["zip", "exe"]
    run(go())


def test_video_endpoints_unavailable_without_grabber(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            assert (await api.call("POST", "/video/probe", {"url": "http://h/v.m3u8"}))[0] == 501
    run(go())


def test_websocket_auth_and_event_stream(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            url = api.base.replace("http", "ws") + "/ws"
            # wrong token -> closed
            async with api.http.ws_connect(url, headers={"Origin": EXT}) as ws:
                await ws.send_json({"type": "auth", "token": "nope"})
                msg = await ws.receive(timeout=5)
                assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 4401
            # web-page origin is refused at the upgrade
            with pytest.raises(aiohttp.WSServerHandshakeError):
                async with api.http.ws_connect(url, headers={"Origin": "https://evil.example"}):
                    pass
            async with api.http.ws_connect(url, headers={"Origin": EXT}) as ws:
                await ws.send_json({"type": "auth", "token": api.server.token})
                assert (await ws.receive_json(timeout=5))["type"] == "ready"
                await ws.send_json({"type": "ping"})
                assert (await ws.receive_json(timeout=5))["type"] == "pong"
                did = await rig.mgr.add("http://h/a.zip", mode="now")
                seen = []
                rig.backend.finish(did)
                while True:
                    msg = await ws.receive_json(timeout=5)
                    seen.append((msg["kind"], msg["id"]))
                    if msg["kind"] == "status" and msg.get("snapshot") is None and ("status", did) in seen[1:]:
                        break
                    if len(seen) >= 3:
                        break
                assert all(i == did for _, i in seen) and {k for k, _ in seen} == {"status"}
    run(go())


def test_port_in_use_raises_clear_error(tmp_path):
    async def go():
        rig, api = await make(tmp_path)
        async with rig, api:
            second = IPCServer(rig.db, rig.mgr, port=api.server.port)
            with pytest.raises(IPCError, match="already running"):
                await second.start()
    run(go())


@needs_ffmpeg
def test_video_probe_and_add_over_ipc(tmp_path, media):  # noqa: F811
    async def go():
        async with file_server(media) as srv:
            rig = Rig(tmp_path)
            grabber = VideoGrabber(rig.db, GrabberConfig(trust_env=False, sample_interval=0.05, db_interval=0.1))
            await grabber.start()
            rig.mgr.grabber = grabber
            api = Api(rig)
            async with rig, api:
                s, body, _ = await api.call("POST", "/video/probe", {"url": srv.url("/dash/manifest.mpd")})
                assert s == 200 and body["info"]["choices"][0]["key"] == "best"
                assert (await api.call("POST", "/video/probe", {"url": srv.url("/nothing.mp4")}))[0] == 422
                assert (await api.call("POST", "/video/add", {"url": srv.url("/dash/manifest.mpd"), "choice": "zzz"}))[0] == 400
                s, body, _ = await api.call("POST", "/video/add", {"url": srv.url("/dash/manifest.mpd"), "choice": "audio-mp3", "title": "My song"})
                assert s == 200
                rec = await wait_for(rig.db, body["id"], {"completed", "error"}, timeout=60)
                assert rec.status == Status.COMPLETED and rec.filename.endswith(".mp3") and rec.kind == "video"
            await grabber.close()
    run(go())
