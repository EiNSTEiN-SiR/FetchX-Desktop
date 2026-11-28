# FetchX

Open-source download manager for Windows by **Emtrix**: multi-connection downloads,
crash-safe resume, video/stream grabbing and a Chrome/Edge extension. A lightweight
alternative to Internet Download Manager.

> Status: all six phases are implemented: database, engine, video grabber, queues/scheduler,
> browser IPC server, desktop GUI, Chrome/Edge extension and the Windows build workflow.
> Tested on Linux (offscreen Qt, headless Chromium). The Windows build is exercised only by CI.

## Repository layout

```
FetchX/
├── core/
│   ├── database.py        SQLite: downloads, chunk offsets, queues, settings   [done]
│   ├── engine.py          chunked downloader, work stealing, limiter, resume   [done]
│   ├── utils.py           filenames, categories, segmentation, TokenBucket     [done]
│   ├── video_grabber.py   yt-dlp + FFmpeg: probe, format picker rows, muxing   [done]
│   ├── queue_manager.py   queues, scheduler, post-queue actions, categoriser   [done]
│   └── ipc_server.py      127.0.0.1:9632 HTTP/WebSocket for the extension      [done]
├── gui/                   PySide6 main window, dialogs, tray, themes           [phase 4]
├── browser_extension/     Manifest V3 (manifest.json, background.js, content.js) [phase 5]
├── .github/workflows/build.yml   PyInstaller build of FetchX.exe               [phase 6]
├── tests/
├── requirements.txt / requirements-dev.txt / pytest.ini
```

## Setup

Requires Python 3.12+ and (for video features) FFmpeg on `PATH` (`winget install Gyan.FFmpeg`).

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
```

## Engine in 30 seconds

```python
from core.database import Database
from core.engine import DownloadEngine

db = Database()                                   # %APPDATA%\FetchX\fetchx.db
engine = DownloadEngine(db)
await engine.start()                              # inside a running event loop
dl = await engine.add("https://example.com/big.iso", connections=16)
engine.subscribe(lambda e: print(e.kind, e.snapshot and e.snapshot.speed))
await engine.pause(dl); await engine.start_download(dl)
await engine.refresh_url(dl, "https://example.com/new-link")   # expired link
```

From a Qt GUI, run it on a background thread with `EngineRunner(db).start()` and call
`runner.call(runner.engine.add(...))`.

### How it works

* **Probe**: `HEAD`, falling back to `GET Range: bytes=0-0` when HEAD is refused.
* **Segmentation**: up to 32 byte ranges write into one pre-allocated `<name>.fetchx`
  file at their own offsets, so there is no merge step; the file is renamed on completion.
  When a connection finishes it takes half of the largest remaining range.
* **Crash safety**: every second the data file is fsynced, then chunk offsets are committed
  to SQLite in one transaction, so stored offsets never exceed durable data. After a crash
  interrupted downloads come back paused.
* **Failures**: exponential backoff with jitter, `Retry-After`, 401/403/404/410 mark the link
  expired (`refresh_url` or a `refresh_callback`), ETag or size changes restart cleanly,
  servers without Range fall back to one stream.
* **Limiting**: token bucket, global (`set_global_limit`) and per download (`set_download_limit`).

## Phase 2 in 30 seconds

```python
from core.queue_manager import FetchXCore

core = await FetchXCore.create(db)               # engine + video grabber + queue manager
m = core.manager
await m.add("https://example.com/setup.exe")                       # starts now, saved under Programs/
await m.add_batch("https://example.com/img[001-050].jpg", mode="queue")
info = await core.grabber.probe("https://site/watch?v=...")        # -> info.choices for the picker
await m.add(info.url, info=info, choice=info.choices[1])
m.update_queue(1, max_concurrent=2, start_time="01:00", stop_time="06:00", post_action="shutdown")
await m.start_queue(1)
```

* Video pages and `.m3u8`/`.mpd` URLs go to yt-dlp; everything else to the engine.
  Separate video and audio streams are muxed with FFmpeg (found via the `ffmpeg_location`
  setting, next to `FetchX.exe`, or `PATH`). Without FFmpeg only single-file formats are offered.
* Files are routed into `Video/ Music/ Compressed/ Programs/ Documents/` under the download
  folder, re-routed once the server reveals the real filename. Per-category folders and the
  whole feature are configurable in settings.
* Queues run up to `max_concurrent` items, refill slots as items finish, fail or are paused,
  and can be scheduled (days, start/stop time, overnight windows). `post_action` is one of
  `none | exit | sleep | shutdown`; pass `action_handler` to show a cancellable countdown.
* Batch patterns: `[01-50]`, `[1-20:5]`, `[a-e]`, `[jpg,png]`; `import_url_file()` reads `.txt` lists.

## Browser IPC (phase 3)

```python
server = IPCServer(db, core.manager)      # port from setting `ipc_port` (default 9632)
await server.start()                      # raises IPCError if another FetchX owns the port
server.token                              # shown in Settings; the extension sends it as a Bearer token
server.open_pairing(60)                   # or let the extension fetch it via POST /pair for 60 s
```

The server is reachable by every web page the user opens, so it only answers loopback `Host`
headers, refuses any `http(s)` `Origin` (only `chrome-extension://` / `moz-extension://`,
optionally limited to `ipc_allowed_extensions`), and requires the token on everything except
`/ping` and `/pair`. Endpoints: `/add`, `/video/probe`, `/video/add`, `/downloads[/id[/pause|resume|remove]]`,
`/config`, `/status`, and a `/ws` event stream (first message `{"type":"auth","token":...}`).
Pass `add_handler=` to show a confirmation dialog before a browser download is accepted.

## License

MIT (add a `LICENSE` file before publishing).

## Phase 4: desktop GUI

Run with `python main.py` (`--minimized` starts in the tray, `--db PATH` uses another database).

* `gui/main_window.py`: toolbar, category/queue sidebar, sortable table with inline progress,
  per-connection chunk bar and details panel, context menu (open, move to queue, speed limit,
  refresh download address), clipboard banner, tray, optional floating speed pill.
* `gui/download_dialog.py`: Add URL with probing, video format picker, batch patterns
  (`file[01-50].zip`), `.txt` import. `gui/settings_dialog.py`: Options, Scheduler, Speed Limiter.
* The core runs on its own asyncio thread; the GUI talks to it only through `gui/bridge.py`.
* Dark and light themes live in `gui/theme.py`; layout and column widths are remembered.
* Tests (`tests/test_gui.py`) run offscreen: `QT_QPA_PLATFORM=offscreen pytest`.

## Phase 5: browser extension (Chrome / Edge, Manifest V3)

1. Open `chrome://extensions` (or `edge://extensions`), enable Developer mode, choose
   "Load unpacked" and select `browser_extension/`.
2. In FetchX open Options, Browser, click "Allow pairing". In the extension's Options page press
   **Pair** within a minute (or paste the token by hand).

* Downloads are taken over in `chrome.downloads.onDeterminingFilename`; if FetchX is not running
  the browser downloads the file itself. Cookies, Referer and User-Agent are forwarded.
* What is intercepted (file types, minimum size, excluded sites) is configured in FetchX.
* HLS/DASH manifests are detected per tab (badge count, popup list). A "Download with FetchX"
  button appears on hover over a video; the context menu has link, media and page entries.
* The server only accepts extension origins plus a bearer token; web pages cannot reach it.
* Tests: `tests/test_extension.py` (manifest checks and `node --test browser_extension/rules.test.mjs`).

## Phase 6: build and release

`.github/workflows/build.yml` runs the tests on Windows, builds `FetchX.exe` with PyInstaller
(one-folder, FFmpeg bundled next to it), smoke-tests that it answers on `127.0.0.1:9632`, and uploads
`FetchX-windows-x64.zip` and `FetchX-browser-extension.zip`. Pushing a `v*` tag publishes a release.
FFmpeg (GPL build from gyan.dev) is redistributed unmodified with its license file.
