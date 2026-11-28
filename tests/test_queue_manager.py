from __future__ import annotations

import asyncio
import os
import random
from datetime import datetime

import pytest

from core import queue_manager as qm
from core.database import DEFAULT_QUEUE_ID, Database, Status
from core.engine import EngineEvent
from core.queue_manager import Categorizer, QueueManager, schedule_window, system_command
from core.utils import expand_batch, extract_urls, looks_downloadable
from tests.helpers import file_server, running_engine, wait_for

DATA = random.Random(7).randbytes(300_000)


def run(coro, timeout=60):
    return asyncio.run(asyncio.wait_for(coro, timeout))


# ------------------------------------------------------------ pure helpers --


def test_batch_expansion():
    assert expand_batch("http://x/f[01-03].zip") == ["http://x/f01.zip", "http://x/f02.zip", "http://x/f03.zip"]
    assert expand_batch("http://x/f[8-10].z") == ["http://x/f8.z", "http://x/f9.z", "http://x/f10.z"]
    assert expand_batch("http://x/f[10-8].z") == ["http://x/f10.z", "http://x/f9.z", "http://x/f8.z"]
    assert expand_batch("http://x/f[1-10:4].z") == ["http://x/f1.z", "http://x/f5.z", "http://x/f9.z"]
    assert expand_batch("http://x/[a-c].txt") == ["http://x/a.txt", "http://x/b.txt", "http://x/c.txt"]
    assert expand_batch("http://x/pic.[jpg,png]") == ["http://x/pic.jpg", "http://x/pic.png"]
    assert len(expand_batch("http://x/[a-b]/f[1-3].z")) == 6
    assert expand_batch("http://[::1]:8080/f[1-2]") == ["http://[::1]:8080/f1", "http://[::1]:8080/f2"]
    assert expand_batch("http://x/plain[abc].z") == ["http://x/plain[abc].z"]  # not a token: untouched
    assert expand_batch("http://x/plain.z") == ["http://x/plain.z"]
    with pytest.raises(ValueError):
        expand_batch("http://x/[1-5000][1-5000]")


def test_extract_urls_and_clipboard_heuristic():
    text = "grab (https://a.com/x.zip), then https://a.com/x.zip! and http://b.org/y.mp4?q=1."
    assert extract_urls(text) == ["https://a.com/x.zip", "http://b.org/y.mp4?q=1"]
    assert extract_urls("no links here") == []
    assert looks_downloadable("https://a.com/setup.exe")
    assert looks_downloadable("https://a.com/v/master.m3u8")
    assert not looks_downloadable("https://a.com/index.html")
    assert not looks_downloadable("https://a.com/")
    assert not looks_downloadable("file:///c:/x.zip")


def test_categorizer_routes_and_overrides(tmp_path):
    db = Database(tmp_path / "c.db")
    db.set_setting("download_dir", str(tmp_path / "dl"))
    c = Categorizer(db)
    base = str(tmp_path / "dl")
    assert c.route("movie.MKV") == (os.path.join(base, "Video"), "Video")
    assert c.route("song.flac")[0].endswith("Music")
    assert c.route("a.tar.gz")[0].endswith("Compressed")
    assert c.route("setup.exe")[0].endswith("Programs")
    assert c.route("thesis.pdf")[0].endswith("Documents")
    assert c.route("mystery.xyz") == (base, "Other")  # unknown types stay in the root
    assert c.route("movie.mkv", base_dir=str(tmp_path / "elsewhere"))[0] == str(tmp_path / "elsewhere" / "Video")
    db.set_setting("category_dirs", {"Video": str(tmp_path / "V")})
    assert c.route("movie.mkv")[0] == str(tmp_path / "V")
    db.set_setting("category_folders", False)
    assert c.route("song.flac")[0] == base
    db.close()


def _q(**kw):
    from core.database import QueueRecord
    return QueueRecord(id=1, name="q", **kw)


def test_schedule_window_same_day_and_days_mask():
    q = _q(start_time="01:00", stop_time="06:00")
    assert schedule_window(q, datetime(2026, 11, 27, 3, 0)) == (True, datetime(2026, 11, 27).date())
    assert schedule_window(q, datetime(2026, 11, 27, 0, 59))[0] is False
    assert schedule_window(q, datetime(2026, 11, 27, 6, 0))[0] is False
    weekdays = _q(start_time="01:00", stop_time="06:00", days=0b0011111)  # Mon-Fri
    assert schedule_window(weekdays, datetime(2026, 11, 27, 3, 0))[0] is True  # Friday
    assert schedule_window(weekdays, datetime(2026, 11, 28, 3, 0))[0] is False  # Saturday


def test_schedule_window_overnight_and_start_only():
    q = _q(start_time="23:00", stop_time="06:00", days=0b0010000)  # Friday nights only
    inside, key = schedule_window(q, datetime(2026, 11, 27, 23, 30))  # Friday 23:30
    assert inside and key == datetime(2026, 11, 27).date()
    inside, key = schedule_window(q, datetime(2026, 11, 28, 2, 0))  # Saturday 02:00 belongs to Friday's window
    assert inside and key == datetime(2026, 11, 27).date()
    assert schedule_window(q, datetime(2026, 11, 28, 23, 30))[0] is False  # Saturday night: not enabled
    only_start = _q(start_time="08:30")
    assert schedule_window(only_start, datetime(2026, 11, 27, 8, 29))[0] is False
    assert schedule_window(only_start, datetime(2026, 11, 27, 20, 0))[0] is True
    assert schedule_window(_q(), datetime(2026, 11, 27, 12, 0))[0] is False
    assert schedule_window(_q(start_time="garbage"), datetime(2026, 11, 27, 12, 0))[0] is False


def test_system_commands():
    assert system_command("shutdown") and system_command("sleep")
    assert system_command("exit") is None and system_command("none") is None


# --------------------------------------------------- manager with fake backends --


class FakeBackend:
    """Stands in for DownloadEngine/VideoGrabber: nothing downloads until the test says so."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.listeners = []
        self.started: list[int] = []
        self.path_resolver = None
        self.total_speed = 0.0
        self.limit = None

    def subscribe(self, fn):
        self.listeners.append(fn)
        return lambda: self.listeners.remove(fn)

    def _emit(self, kind, i):
        for fn in list(self.listeners):
            fn(EngineEvent(kind, i, None))

    def _set(self, i, status, error=""):
        self.db.update_download(i, status=status, error=error)
        self._emit("status", i)

    async def add(self, url, *, save_dir, filename=None, category="", queue_id=None, extra=None, **kw):
        name = filename or url.rsplit("/", 1)[-1] or "file"
        i = self.db.add_download(url, name, save_dir, category=category, queue_id=queue_id, extra=extra or {}, **{k: v for k, v in kw.items() if k in ("headers", "speed_limit", "connections", "description")})
        return i

    async def start_download(self, i):
        self.started.append(i)
        self._set(i, Status.DOWNLOADING)

    async def pause(self, i):
        if self.db.get_download(i).status in (Status.DOWNLOADING, Status.CONNECTING):
            self._set(i, Status.PAUSED)

    async def remove(self, i, delete_file=False):
        self.db.delete_download(i)

    async def stop_all(self):
        for r in self.db.list_downloads(statuses=[Status.DOWNLOADING]):
            self._set(r.id, Status.PAUSED)

    async def start_all(self):
        pass

    def snapshot(self, i):
        return None

    def set_global_limit(self, bps):
        self.limit = bps

    def set_download_limit(self, i, bps):
        self.db.update_download(i, speed_limit=bps)

    # test controls
    def finish(self, i):
        self._set(i, Status.COMPLETED)

    def fail(self, i):
        self._set(i, Status.ERROR, "boom")


class Rig:
    def __init__(self, tmp_path, **mgr_kw):
        self.db = Database(tmp_path / "q.db")
        self.db.set_setting("download_dir", str(tmp_path / "dl"))
        self.backend = FakeBackend(self.db)
        self.mgr = QueueManager(self.db, self.backend, None, **mgr_kw)
        self.events: list[EngineEvent] = []

    async def __aenter__(self):
        self.mgr.subscribe(self.events.append)
        await self.mgr.start()
        return self

    async def __aexit__(self, *exc):
        await self.mgr.close()
        self.db.close()

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)

    def status(self, i):
        return self.db.get_download(i).status

    async def items(self, n, queue_id=DEFAULT_QUEUE_ID):
        ids = [await self.mgr.add(f"http://h/f{k}.bin", mode="queue", queue_id=queue_id) for k in range(n)]
        await self.settle()
        return ids


def test_queue_respects_max_concurrent_and_refills(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, max_concurrent=2)
            ids = await r.items(5)
            assert all(r.status(i) == Status.QUEUED for i in ids)  # waiting for the queue to run
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            assert [r.status(i) for i in ids] == [Status.DOWNLOADING] * 2 + [Status.QUEUED] * 3
            r.backend.finish(ids[0])
            await r.settle()
            assert r.status(ids[2]) == Status.DOWNLOADING and r.status(ids[3]) == Status.QUEUED
            r.mgr.update_queue(DEFAULT_QUEUE_ID, max_concurrent=3)  # raising the limit takes effect at once
            await r.settle()
            assert r.status(ids[3]) == Status.DOWNLOADING
            assert r.mgr.queue_state(DEFAULT_QUEUE_ID).active == 3
    run(go())


def test_errors_and_user_pauses_free_slots_without_restarting(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, max_concurrent=1)
            a, b, c = await r.items(3)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            r.backend.fail(a)  # a failing item must not block the queue
            await r.settle()
            assert r.status(a) == Status.ERROR and r.status(b) == Status.DOWNLOADING
            await r.mgr.pause(b)  # user pauses: slot is released, item is not auto-restarted
            await r.settle()
            assert r.status(b) == Status.PAUSED and r.status(c) == Status.DOWNLOADING
            assert r.backend.started.count(b) == 1
    run(go())


def test_queue_finish_fires_event_and_post_action_once(tmp_path):
    async def go():
        exits = []
        async with Rig(tmp_path, on_exit=lambda: exits.append(1)) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, post_action="exit", max_concurrent=2)
            ids = await r.items(3)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            for i in ids[:2]:
                r.backend.finish(i)
            await r.settle()
            assert exits == [] and r.mgr.is_running(DEFAULT_QUEUE_ID)
            r.backend.fail(ids[2])
            await r.settle()
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)
            assert exits == [1]
            assert [e.kind for e in r.events].count("queue_finished") == 1
    run(go())


def test_empty_queue_run_triggers_no_post_action(tmp_path):
    async def go():
        calls = []
        async with Rig(tmp_path, action_handler=lambda a, q: calls.append(a)) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, post_action="shutdown")
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            assert calls == [] and not r.mgr.is_running(DEFAULT_QUEUE_ID)
    run(go())


def test_shutdown_and_sleep_use_system_command_and_handler_can_intercept(tmp_path):
    async def go():
        ran = []
        async with Rig(tmp_path, command_runner=ran.append) as r:
            await r.mgr.perform_action("shutdown")
            await r.mgr.perform_action("sleep")
            await r.mgr.perform_action("none")
            assert [a == system_command(n) for a, n in zip(ran, ["shutdown", "sleep"])] == [True, True] and len(ran) == 2
        seen = []

        async def handler(action, queue):
            seen.append((action, queue.name))

        sub = tmp_path / "x"
        sub.mkdir()
        async with Rig(sub, action_handler=handler, command_runner=ran.append) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, post_action="shutdown")
            (a,) = await r.items(1)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            r.backend.finish(a)
            await r.settle()
            assert seen == [("shutdown", "Main queue")] and len(ran) == 2  # handler replaced the direct action
    run(go())


def test_stop_queue_pauses_everything_and_start_resumes_it(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, max_concurrent=2)
            ids = await r.items(4)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            await r.mgr.stop_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            assert [r.status(i) for i in ids] == [Status.PAUSED] * 4
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            assert [r.status(i) for i in ids] == [Status.DOWNLOADING] * 2 + [Status.QUEUED] * 2
    run(go())


def test_independent_queues_and_delete_queue(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            night = r.mgr.create_queue("Night", max_concurrent=1)
            main = await r.items(2)
            other = await r.items(2, queue_id=night)
            await r.mgr.start_queue(night)
            await r.settle()
            assert [r.status(i) for i in other] == [Status.DOWNLOADING, Status.QUEUED]
            assert [r.status(i) for i in main] == [Status.QUEUED, Status.QUEUED]  # untouched
            await r.mgr.delete_queue(night)
            assert r.db.get_download(other[0]).queue_id is None  # downloads survive
            with pytest.raises(ValueError):
                r.mgr.update_queue(DEFAULT_QUEUE_ID, post_action="explode")
    run(go())


def test_scheduler_starts_stops_once_per_window(tmp_path):
    async def go():
        async with Rig(tmp_path, tick_interval=3600) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, start_time="01:00", stop_time="06:00", max_concurrent=1)
            ids = await r.items(2)
            day = lambda h, m=0, d=27: datetime(2026, 11, d, h, m)
            await r.mgr.run_schedule(day(0, 30))
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)  # window not open yet
            await r.mgr.run_schedule(day(1, 0))
            await r.settle()
            assert r.mgr.is_running(DEFAULT_QUEUE_ID) and r.mgr.queue_state(DEFAULT_QUEUE_ID).auto_started
            assert r.status(ids[0]) == Status.DOWNLOADING
            await r.mgr.run_schedule(day(6, 0))  # stop time: scheduler-started runs are stopped
            await r.settle()
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID) and r.status(ids[0]) == Status.PAUSED
            await r.mgr.run_schedule(day(7, 0))
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)
            # a manual stop inside the window sticks (no restart on the next tick)...
            await r.mgr.run_schedule(day(1, 0, d=28))
            await r.settle()
            assert r.mgr.is_running(DEFAULT_QUEUE_ID)
            await r.mgr.stop_queue(DEFAULT_QUEUE_ID)
            await r.mgr.run_schedule(day(2, 0, d=28))
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)
    run(go())


def test_manual_run_ignores_stop_time_and_disabled_queue_is_not_scheduled(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            r.mgr.update_queue(DEFAULT_QUEUE_ID, start_time="01:00", stop_time="06:00")
            await r.items(1)
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)  # manual
            await r.mgr.run_schedule(datetime(2026, 11, 27, 12, 0))  # outside window
            assert r.mgr.is_running(DEFAULT_QUEUE_ID)
            await r.mgr.stop_queue(DEFAULT_QUEUE_ID)
            r.mgr.update_queue(DEFAULT_QUEUE_ID, enabled=False)
            await r.mgr.run_schedule(datetime(2026, 11, 27, 2, 0))
            assert not r.mgr.is_running(DEFAULT_QUEUE_ID)
    run(go())


def test_add_modes_batch_and_url_file(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            now = await r.mgr.add("http://h/a.mp4", mode="now")
            later = await r.mgr.add("http://h/b.zip", mode="later")
            queued = await r.mgr.add("http://h/c.pdf", mode="queue")
            assert (r.status(now), r.status(later), r.status(queued)) == (Status.DOWNLOADING, Status.PAUSED, Status.QUEUED)
            assert r.db.get_download(queued).queue_id == DEFAULT_QUEUE_ID
            base = str(tmp_path / "dl")
            assert r.db.get_download(now).save_dir == os.path.join(base, "Video")
            assert r.db.get_download(later).category == "Compressed"
            explicit = await r.mgr.add("http://h/d.mp4", mode="later", save_dir=str(tmp_path / "mine"))
            rec = r.db.get_download(explicit)
            assert rec.save_dir == str(tmp_path / "mine") and not rec.extra["auto_dir"]  # user's folder wins
            batch = await r.mgr.add_batch("http://h/p[01-12].jpg", mode="later")
            assert len(batch) == 12 and r.db.get_download(batch[0]).filename == "p01.jpg"
            lst = tmp_path / "urls.txt"
            lst.write_text("# my list\nhttp://h/x1.zip\n\nhttp://h/x2.zip http://h/x3.zip\nhttp://h/y[1-2].rar\nnot a url\nhttp://h/x1.zip\n")
            ids = await r.mgr.import_url_file(str(lst), mode="later")
            assert sorted(r.db.get_download(i).filename for i in ids) == ["x1.zip", "x2.zip", "x3.zip", "y1.rar", "y2.rar"]
            with pytest.raises(ValueError):
                await r.mgr.add("http://h/z.bin", mode="sometime")
            r.mgr.set_global_limit(123)
            assert r.backend.limit == 123
    run(go())


def test_pause_of_waiting_item_and_stop_all(tmp_path):
    async def go():
        async with Rig(tmp_path) as r:
            ids = await r.items(3)
            await r.mgr.pause(ids[0])  # only waiting for its queue
            assert r.status(ids[0]) == Status.PAUSED
            await r.mgr.start_queue(DEFAULT_QUEUE_ID)
            await r.settle()
            await r.mgr.stop_all()
            await r.settle()
            assert {r.status(i) for i in ids} == {Status.PAUSED} and not r.mgr.is_running(DEFAULT_QUEUE_ID)
    run(go())


# ------------------------------------------------------- with the real engine --


def test_real_engine_queue_runs_sequentially_and_routes_by_server_filename(tmp_path):
    async def go():
        files = {f"/dl{k}": DATA for k in range(3)}
        async with file_server(files) as srv:
            for k in range(3):
                srv.disposition[f"/dl{k}"] = f'attachment; filename="clip{k}.mkv"'
                srv.delay = 0.003
            async with running_engine(tmp_path, connections=2) as (eng, db):
                mgr = QueueManager(db, eng, None)
                await mgr.start()
                try:
                    mgr.update_queue(DEFAULT_QUEUE_ID, max_concurrent=1)
                    ids = [await mgr.add(srv.url(f"/dl{k}"), mode="queue") for k in range(3)]
                    peak = 0
                    await mgr.start_queue(DEFAULT_QUEUE_ID)
                    while any(db.get_download(i).status != Status.COMPLETED for i in ids):
                        active = sum(1 for i in ids if db.get_download(i).status in (Status.CONNECTING, Status.DOWNLOADING))
                        peak = max(peak, active)
                        await asyncio.sleep(0.01)
                    assert peak == 1
                    for k, i in enumerate(ids):
                        rec = db.get_download(i)
                        # URL had no extension: the category folder was chosen after the probe
                        assert rec.filename == f"clip{k}.mkv" and rec.save_dir.endswith("Video") and rec.category == "Video"
                        assert open(rec.path, "rb").read() == DATA
                    assert not mgr.is_running(DEFAULT_QUEUE_ID)
                finally:
                    await mgr.close()
    run(go())


def test_core_runner_thread_facade(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            db = Database(tmp_path / "c.db")
            db.set_setting("download_dir", str(tmp_path / "dl"))
            from core.engine import EngineConfig
            from core.video_grabber import GrabberConfig
            runner = qm.CoreRunner(db, engine_config=EngineConfig(trust_env=False), grabber_config=GrabberConfig(trust_env=False)).start()
            try:
                i = await asyncio.to_thread(lambda: runner.call(runner.manager.add(srv.url("/f.bin"))))
                await wait_for(db, i, {"completed"})
                assert db.get_download(i).save_dir.endswith("Other") is False  # .bin is not categorised
            finally:
                await asyncio.to_thread(runner.stop)
                db.close()
    run(go())
