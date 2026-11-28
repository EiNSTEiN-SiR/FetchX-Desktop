from __future__ import annotations

import asyncio
import time

import pytest

from core.database import Database, DEFAULT_QUEUE_ID, Status
from core.utils import (
    TokenBucket,
    categorize,
    filename_from_content_disposition,
    format_eta,
    format_size,
    guess_filename,
    plan_segments,
    sanitize_filename,
    unique_name,
    validate_partition,
)


# ------------------------------------------------------------------ utils --


def test_sanitize_filename():
    assert sanitize_filename('a<b>c:"d"|e?*.txt') == "a_b_c__d__e__.txt"
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("C:\\Windows\\evil.exe") == "evil.exe"
    assert sanitize_filename("CON.txt") == "_CON.txt"
    assert sanitize_filename("name. ") == "name"
    assert sanitize_filename("") == "download"
    assert sanitize_filename("%E2%82%AC.txt") == "€.txt"
    long = sanitize_filename("x" * 400 + ".mp4")
    assert len(long) <= 200 and long.endswith(".mp4")


def test_content_disposition():
    f = filename_from_content_disposition
    assert f('attachment; filename="report final.pdf"') == "report final.pdf"
    assert f("attachment; filename=plain.zip") == "plain.zip"
    assert f("attachment; filename*=UTF-8''%E2%82%AC%20rates.txt") == "€ rates.txt"
    assert f("attachment; filename=\"fallback.txt\"; filename*=UTF-8''better.txt") == "better.txt"
    assert f(None) is None and f("inline") is None


def test_guess_filename_priority():
    assert guess_filename("http://x/a.bin", "http://cdn/b.bin", 'attachment; filename="c.bin"') == "c.bin"
    assert guess_filename("http://x/a.bin", "http://cdn/b.bin") == "b.bin"
    assert guess_filename("http://x/a%20b.bin") == "a b.bin"
    assert guess_filename("http://x/", content_type="application/pdf").endswith(".pdf")


def test_unique_name(tmp_path):
    assert unique_name(str(tmp_path), "a.txt") == "a.txt"
    (tmp_path / "a.txt").write_bytes(b"x")
    assert unique_name(str(tmp_path), "a.txt") == "a (1).txt"
    (tmp_path / "a (1).txt.fetchx").write_bytes(b"x")  # an in-flight part file counts
    assert unique_name(str(tmp_path), "a.txt") == "a (2).txt"
    assert unique_name(str(tmp_path), "b.txt", taken=["B.TXT"]) == "b (1).txt"


def test_categorize():
    assert categorize("movie.MKV") == "Video"
    assert categorize("song.flac") == "Music"
    assert categorize("setup.exe") == "Programs"
    assert categorize("a.tar.gz") == "Compressed"
    assert categorize("thesis.pdf") == "Documents"
    assert categorize("mystery") == "Other"


@pytest.mark.parametrize("total,conns", [(10, 3), (1_000_003, 8), (5 * 2**20, 32), (1, 8)])
def test_plan_segments_tiles_exactly(total, conns):
    ranges = plan_segments(total, conns, 1 << 20)
    assert ranges[0][0] == 0 and ranges[-1][1] == total - 1
    for (_, e1), (s2, _) in zip(ranges, ranges[1:]):
        assert s2 == e1 + 1
    assert len(ranges) <= conns
    if total >= 2 << 20:
        assert all(e - s + 1 >= 1 << 20 for s, e in ranges)


def test_validate_partition():
    assert validate_partition([(0, 49, 10), (50, 99, 100)], 100)
    assert not validate_partition([(0, 49, 10), (51, 99, 51)], 100)  # gap
    assert not validate_partition([(0, 49, 10), (49, 99, 49)], 100)  # overlap
    assert not validate_partition([(0, 49, 60), (50, 99, 50)], 100)  # pos beyond end
    assert not validate_partition([(0, 49, 0)], 100)  # short
    assert not validate_partition([], 100)


def test_formatters():
    assert format_size(0) == "0 B"
    assert format_size(1536) == "1.50 KB"
    assert format_size(-1) == "Unknown"
    assert format_eta(65) == "01:05"
    assert format_eta(3725) == "1:02:05"
    assert format_eta(None) == ""


def test_token_bucket_throttles():
    async def main():
        bucket = TokenBucket(100_000)
        t0 = time.monotonic()
        for _ in range(5):
            await bucket.consume(40_000)  # 200 kB total at 100 kB/s
        return time.monotonic() - t0

    assert 1.6 <= asyncio.run(main()) < 3.0


def test_token_bucket_unlimited_and_live_rate_change():
    async def main():
        bucket = TokenBucket(0)
        t0 = time.monotonic()
        for _ in range(100):
            await bucket.consume(10**9)
        assert time.monotonic() - t0 < 0.2
        bucket.set_rate(1_000_000)
        assert bucket.rate == 1_000_000
        bucket.set_rate(0)
        assert bucket.rate == 0

    asyncio.run(main())


# --------------------------------------------------------------- database --


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    yield d
    d.close()


def test_add_get_update_roundtrip(db):
    i = db.add_download(
        "http://x/f.zip", "f.zip", "/dl",
        headers={"Cookie": "a=b"}, extra={"fmt": "137+140"}, filename_locked=True,
    )
    rec = db.get_download(i)
    assert rec.url == "http://x/f.zip" and rec.headers == {"Cookie": "a=b"}
    assert rec.extra == {"fmt": "137+140"} and rec.filename_locked is True
    assert rec.accepts_ranges is None and rec.total_size == -1
    db.update_download(i, accepts_ranges=True, total_size=500, status=Status.DOWNLOADING)
    rec = db.get_download(i)
    assert rec.accepts_ranges is True and rec.total_size == 500 and rec.status == "downloading"
    db.update_download(i, accepts_ranges=False)
    assert db.get_download(i).accepts_ranges is False


def test_unknown_fields_rejected(db):
    i = db.add_download("http://x/a", "a", "/dl")
    with pytest.raises(ValueError):
        db.update_download(i, **{"status=1; DROP TABLE downloads; --": 1})
    with pytest.raises(ValueError):
        db.add_download("http://x/b", "b", "/dl", bogus=1)


def test_list_filters(db):
    a = db.add_download("http://x/a.zip", "a.zip", "/dl", category="Compressed")
    b = db.add_download("http://x/b.mp4", "b.mp4", "/dl", category="Video", status="completed")
    db.add_download("http://x/c%d.txt", "c%d.txt", "/dl", category="Documents")
    assert [r.id for r in db.list_downloads(category="Video")] == [b]
    assert [r.id for r in db.list_downloads(statuses=["completed"])] == [b]
    assert [r.id for r in db.list_downloads(search="a.z")] == [a]
    # LIKE wildcards are matched literally: "%" only finds the one name containing a percent sign
    assert [r.filename for r in db.list_downloads(search="%")] == ["c%d.txt"]
    assert db.list_downloads(search="_") == []
    assert len(db.list_downloads(search="%d")) == 1
    assert len(db.list_downloads()) == 3


def test_progress_is_replaced_atomically_and_cascades(db):
    i = db.add_download("http://x/a", "a", "/dl", total_size=100)
    db.save_progress(i, 30, [(0, 0, 49, 20), (1, 50, 99, 60)])
    db.save_progress(i, 45, [(0, 0, 49, 25), (2, 50, 74, 60), (3, 75, 99, 80)])
    rows = db.load_chunks(i)
    assert [(c.idx, c.start, c.end, c.pos) for c in rows] == [
        (0, 0, 49, 25), (2, 50, 74, 60), (3, 75, 99, 80),
    ]
    assert db.get_download(i).downloaded == 45
    db.delete_download(i)
    assert db.load_chunks(i) == []  # ON DELETE CASCADE


def test_failed_transaction_rolls_back(db):
    i = db.add_download("http://x/a", "a", "/dl", total_size=100)
    db.save_progress(i, 10, [(0, 0, 99, 10)])
    with pytest.raises(Exception):
        db.save_progress(i, 99, [(0, 0, 49, 5), (0, 50, 99, 5)])  # duplicate PK
    assert [(c.start, c.pos) for c in db.load_chunks(i)] == [(0, 10)]
    assert db.get_download(i).downloaded == 10


def test_recover_interrupted(db):
    a = db.add_download("http://x/a", "a", "/dl", status="downloading")
    b = db.add_download("http://x/b", "b", "/dl", status="completed")
    assert db.recover_interrupted() == [a]
    assert db.get_download(a).status == "paused"
    assert db.get_download(b).status == "completed"


def test_persists_across_reopen(tmp_path):
    path = tmp_path / "p.db"
    d1 = Database(path)
    i = d1.add_download("http://x/a", "a", "/dl", total_size=10)
    d1.save_progress(i, 4, [(0, 0, 9, 4)])
    d1.set_setting("theme", "dark")
    d1.close()
    d2 = Database(path)
    assert d2.get_download(i).downloaded == 4
    assert d2.load_chunks(i)[0].pos == 4
    assert d2.get_setting("theme") == "dark"
    d2.close()


def test_queues_and_settings(db):
    main = db.list_queues()[0]
    assert main.id == DEFAULT_QUEUE_ID and main.name == "Main queue"
    q = db.create_queue("Night", start_time="01:00", stop_time="06:30", post_action="shutdown")
    db.update_queue(q, max_concurrent=1, enabled=False)
    rec = db.get_queue(q)
    assert (rec.start_time, rec.max_concurrent, rec.enabled, rec.post_action) == ("01:00", 1, False, "shutdown")
    with pytest.raises(ValueError):
        db.delete_queue(DEFAULT_QUEUE_ID)
    d = db.add_download("http://x/a", "a", "/dl", queue_id=q)
    db.delete_queue(q)
    assert db.get_download(d).queue_id is None  # download survives its queue

    assert db.get_setting("max_connections") == 8  # default
    db.set_setting("max_connections", 16)
    assert db.get_setting("max_connections") == 16
    assert db.all_settings()["max_connections"] == 16


def test_filename_in_use(db):
    db.add_download("http://x/a", "A.zip", "/dl")
    assert db.filename_in_use("/dl", "a.zip")
    assert not db.filename_in_use("/other", "a.zip")
    assert db.names_in_use("/dl") == ["A.zip"]
