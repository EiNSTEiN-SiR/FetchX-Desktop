from __future__ import annotations

import asyncio
import os
import random

from core.database import Status
from core.engine import RefreshResult

from tests.helpers import file_server, running_engine, wait_for, wait_progress

DATA = random.Random(1234).randbytes(6 * 1024 * 1024)
DONE = {"completed"}


def run(coro, timeout=90):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def content(rec) -> bytes:
    with open(rec.path, "rb") as f:
        return f.read()


def test_multi_connection_download(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.disposition["/f.bin"] = 'attachment; filename="sample file.bin"'
            async with running_engine(tmp_path, connections=8) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                rec = await wait_for(db, did, DONE)
                assert rec.filename == "sample file.bin" and rec.category == "Other"
                assert content(rec) == DATA
                assert not os.path.exists(rec.part_path)
                assert db.load_chunks(did) == []
                assert len(set(srv.range_starts())) >= 6  # really used parallel ranges
    run(go())


def test_work_stealing_splits_slow_range(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.slow_from_zero = 0.05  # the range starting at 0 crawls
            async with running_engine(tmp_path, connections=4, min_split_size=128 * 1024) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                most = 0
                while db.get_download(did).status != Status.COMPLETED:
                    snap = eng.snapshot(did)
                    most = max(most, len(snap.chunks))
                    await asyncio.sleep(0.02)
                assert most > 4, f"stealing should have created extra ranges, saw {most}"
                assert content(db.get_download(did)) == DATA
    run(go())


def test_pause_resume_and_restart_resume(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.delay = 0.01
            async with running_engine(tmp_path, connections=4) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                await wait_progress(eng, did, 0.25)
                await eng.pause(did)
                rec = db.get_download(did)
                assert rec.status == Status.PAUSED
                assert 0 < rec.downloaded < len(DATA)
                chunks = db.load_chunks(did)
                assert sum(c.pos - c.start for c in chunks) == rec.downloaded
                sent_before = srv.bytes_sent
            # a brand-new engine on the same database == application restart
            srv.delay = 0
            async with running_engine(tmp_path, connections=4) as (eng, db):
                await eng.start_download(did)
                rec = await wait_for(db, did, DONE)
                assert content(rec) == DATA
                assert srv.bytes_sent - sent_before < len(DATA)  # resumed, did not start over
    run(go())


def test_dropped_connections_are_retried(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.drop_next = [100_000, 200_000, 50_000, 300_000]
            async with running_engine(tmp_path, connections=4) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                rec = await wait_for(db, did, DONE)
                assert content(rec) == DATA
                assert not srv.drop_next
    run(go())


def test_server_without_range_support(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.ranges = False
            async with running_engine(tmp_path, connections=8) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                rec = await wait_for(db, did, DONE)
                assert rec.accepts_ranges is False
                assert content(rec) == DATA
                assert set(srv.range_starts()) <= {0}  # only the probe asks for a range
    run(go())


def test_head_rejected_falls_back_to_ranged_get(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.reject_head = True
            async with running_engine(tmp_path) as (eng, db):
                probe = await eng.probe(srv.url("/f.bin"))
                assert probe.size == len(DATA) and probe.accept_ranges
                did = await eng.add(srv.url("/f.bin"), probe=probe)
                assert content(await wait_for(db, did, DONE)) == DATA
    run(go())


def test_unknown_length_stream(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA[: 1024 * 1024]}) as srv:
            srv.no_length = True
            async with running_engine(tmp_path) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                rec = await wait_for(db, did, DONE)
                assert rec.total_size == 1024 * 1024
                assert content(rec) == DATA[: 1024 * 1024]
    run(go())


def test_expired_link_then_refresh_address(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.valid_token = "A"
            srv.delay = 0.01
            srv.drop_next = [600_000] * 4  # connections drop mid-way, forcing a re-request with the stale link
            async with running_engine(tmp_path, connections=4) as (eng, db):
                did = await eng.add(srv.url("/f.bin?token=A"))
                await wait_progress(eng, did, 0.2)
                srv.valid_token = "B"  # the old link now answers 403
                rec = await wait_for(db, did, {"expired"})
                assert rec.downloaded > 0
                srv.delay = 0
                await eng.refresh_url(did, srv.url("/f.bin?token=B"))
                rec = await wait_for(db, did, DONE)
                assert content(rec) == DATA
    run(go())


def test_expired_link_refresh_callback(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.valid_token = "A"
            srv.delay = 0.01
            srv.drop_next = [600_000] * 4  # connections drop mid-way, forcing a re-request with the stale link
            async with running_engine(tmp_path, connections=4) as (eng, db):
                async def refresher(rec):
                    return RefreshResult(srv.url("/f.bin?token=B"))
                eng.refresh_callback = refresher
                did = await eng.add(srv.url("/f.bin?token=A"))
                await wait_progress(eng, did, 0.2)
                srv.valid_token = "B"
                srv.delay = 0
                rec = await wait_for(db, did, DONE)
                assert content(rec) == DATA
    run(go())


def test_forbidden_on_new_download_is_plain_error(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.valid_token = "A"
            async with running_engine(tmp_path) as (eng, db):
                did = await eng.add(srv.url("/f.bin?token=WRONG"))
                rec = await wait_for(db, did, {"error"})
                assert "403" in rec.error
    run(go())


def test_etag_change_restarts_cleanly(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.delay = 0.01
            async with running_engine(tmp_path, connections=4) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                await wait_progress(eng, did, 0.2)
                srv.etag = '"v2"'  # file replaced on the server mid-download
                rec = await wait_for(db, did, DONE | {"error"})
                srv.delay = 0
                assert rec.status == Status.COMPLETED, rec.error
                assert content(rec) == DATA
    run(go())


def test_duplicate_filenames_are_uniquified(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            async with running_engine(tmp_path) as (eng, db):
                a = await eng.add(srv.url("/f.bin"), start=False)
                b = await eng.add(srv.url("/f.bin"), start=False)
                assert db.get_download(a).filename != db.get_download(b).filename
    run(go())


def test_global_speed_limit(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            async with running_engine(tmp_path) as (eng, db):
                eng.set_global_limit(3 * 1024 * 1024)  # 6 MiB at 3 MiB/s -> ~2 s
                t0 = asyncio.get_running_loop().time()
                did = await eng.add(srv.url("/f.bin"))
                await wait_for(db, did, DONE)
                assert asyncio.get_running_loop().time() - t0 > 1.3
    run(go())


def test_remove_deletes_partial_file(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.delay = 0.01
            async with running_engine(tmp_path) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                await wait_progress(eng, did, 0.1)
                rec = db.get_download(did)
                await eng.remove(did)
                assert db.get_download(did) is None
                assert not os.path.exists(rec.part_path)
    run(go())


def test_stale_part_file_forces_clean_restart(tmp_path):
    async def go():
        async with file_server({"/f.bin": DATA}) as srv:
            srv.delay = 0.01
            async with running_engine(tmp_path, connections=4) as (eng, db):
                did = await eng.add(srv.url("/f.bin"))
                await wait_progress(eng, did, 0.2)
                await eng.pause(did)
                os.remove(db.get_download(did).part_path)  # user deleted the temp file
                srv.delay = 0
                await eng.start_download(did)
                assert content(await wait_for(db, did, DONE)) == DATA
    run(go())


def test_engine_runner_thread_facade(tmp_path):
    from core.database import Database
    from core.engine import EngineConfig, EngineRunner

    async def go():
        async with file_server({"/f.bin": DATA[:500_000]}) as srv:
            db = Database(tmp_path / "r.db")
            db.set_setting("download_dir", str(tmp_path / "dl"))
            runner = EngineRunner(db, EngineConfig(trust_env=False)).start()
            try:
                events = []
                runner.engine.subscribe(events.append)
                did = await asyncio.to_thread(lambda: runner.call(runner.engine.add(srv.url("/f.bin"))))
                await wait_for(db, did, DONE)
                assert any(e.kind == "status" for e in events)
            finally:
                await asyncio.to_thread(runner.stop)
                db.close()
    run(go())
