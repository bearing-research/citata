"""The object store, the order of a load's writes, and `verify`."""

import datetime as dt
import os
import threading
from pathlib import Path

import pytest

from citata import load, objstore
from citata.db import connect
from citata.verify import verify

TEXTS = Path(__file__).parent / "texts"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CITATA_OBJECTS", str(tmp_path / "objects"))
    return tmp_path / "objects"


def test_put_and_get(store):
    h = objstore.put(b"some bytes")
    assert h == objstore.hash_of(b"some bytes")
    p = store / h[:2] / h[2:]
    assert p.read_bytes() == b"some bytes"
    assert p.stat().st_mode & 0o222 == 0
    assert objstore.put(b"some bytes") == h
    assert objstore.get(h) == b"some bytes"
    assert [x for x, _ in objstore.objects()] == [h]
    assert list(objstore.leftovers()) == []


def test_missing_and_damaged(store):
    with pytest.raises(objstore.ObjectError, match="missing"):
        objstore.get("0" * 64)
    h = objstore.put(b"original")
    p = objstore.path_of(h)
    p.chmod(0o644)
    p.write_bytes(b"changed")
    with pytest.raises(objstore.ObjectError, match="does not match"):
        objstore.get(h)
    with pytest.raises(objstore.ObjectError):
        objstore.put(b"original")  # storing it again checks the stored copy


def test_concurrent_writers_of_the_same_bytes(store):
    data = os.urandom(1 << 20)
    errors: list[Exception] = []
    start = threading.Barrier(16)

    def put():
        start.wait()
        try:
            objstore.put(data)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=put) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert objstore.get(objstore.hash_of(data)) == data
    assert list(objstore.leftovers()) == []


def test_a_writer_that_loses_the_race_checks_the_winner(store, monkeypatch):
    data = b"raced"
    h = objstore.hash_of(data)
    real_link = os.link

    def link_after_another_writer(src, dst):
        objstore.path_of(h).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(data)  # the other writer finishes first
        real_link(src, dst)

    monkeypatch.setattr(objstore.os, "link", link_after_another_writer)
    assert objstore.put(data) == h
    assert objstore.get(h) == data
    assert list(objstore.leftovers()) == []


def _add_law(conn):
    load.add_corpus(conn, "law", "Test regulations", "zh", "cjk_bigram", "legal_zh")


def _load(conn, date="2024-12-01", text="law_v1.txt"):
    return load.load_version(conn, "law", "DAM", "示例档案管理办法", TEXTS / text, dt.date.fromisoformat(date))


def test_a_load_stores_its_file_last(empty_db, store, monkeypatch):
    def fail(data):
        raise OSError("disk full")

    with connect(empty_db) as conn:
        _add_law(conn)
        monkeypatch.setattr(objstore, "put", fail)
        with pytest.raises(OSError, match="disk full"):
            _load(conn)
        assert conn.execute("SELECT count(*) AS n FROM kb.version").fetchone() == {"n": 0}
        assert conn.execute("SELECT count(*) AS n FROM kb.work").fetchone() == {"n": 0}
        monkeypatch.undo()
        monkeypatch.setenv("CITATA_OBJECTS", str(store))
        _load(conn)
        v = conn.execute("SELECT source_hash, source_type FROM kb.version").fetchone()
    assert v is not None
    assert objstore.get(v["source_hash"]) == (TEXTS / "law_v1.txt").read_bytes()
    assert v["source_type"] == "text/plain"


def test_a_refused_load_stores_nothing(empty_db, store):
    with connect(empty_db) as conn:
        _add_law(conn)
        with pytest.raises(load.LoadRefused):
            _load(conn, text="law_broken.txt")
        _load(conn)
        with pytest.raises(Exception, match="duplicate key"):
            # Same version again with other bytes: the insert fails before the file is stored.
            load.load_version(conn, "law", "DAM", "x", TEXTS / "law_v2.txt", dt.date(2024, 12, 1))
    assert [h for h, _ in objstore.objects()] == [objstore.hash_of((TEXTS / "law_v1.txt").read_bytes())]


def test_verify(empty_db, store):
    with connect(empty_db) as conn:
        _add_law(conn)
        _load(conn)
        _load(conn, "2026-05-01", "law_v2.txt")
        r = verify(conn)
        assert r.ok and r.objects == 2 and r.references == 2 and not r.orphans

        orphan = objstore.put(b"left by a load that failed at commit")
        leftover = store / orphan[:2] / f".{orphan[2:10]}.abc.tmp"
        leftover.write_bytes(b"half")
        r = verify(conn)
        assert r.ok and r.orphans == [orphan] and r.leftovers == [leftover]
        r = verify(conn, remove_orphans=True)  # younger than the grace period: kept
        assert r.removed == [] and objstore.has(orphan)
        r = verify(conn, remove_orphans=True, grace=dt.timedelta(0))
        assert set(r.removed) == {orphan, str(leftover)}
        assert not objstore.has(orphan) and not leftover.exists()

        v1, v2 = (row["source_hash"] for row in conn.execute("SELECT source_hash FROM kb.version ORDER BY 1"))
        objstore.path_of(v1).unlink()
        p = objstore.path_of(v2)
        p.chmod(0o644)
        p.write_bytes(b"tampered")
        r = verify(conn, remove_orphans=True, grace=dt.timedelta(0))
        assert not r.ok
        assert [h for h, _ in r.missing] == [v1] and r.missing[0][1].startswith("DAM@")
        assert r.damaged == [v2] and r.removed == []  # a damaged file is never removed


def test_verify_checks_asset_files(empty_db, store):
    with connect(empty_db) as conn:
        _add_law(conn)
        _load(conn)
        img = objstore.put(b"an image")
        conn.execute(
            """INSERT INTO kb.asset (provision_id, kind, ordinal, caption, object_hash)
               SELECT provision_id, 'figure', 1, 'Figure 1', %s FROM kb.provision WHERE path = '第一条'""",
            (img,),
        )
        assert verify(conn).ok and verify(conn).orphans == []
        objstore.path_of(img).unlink()
        r = verify(conn)
        assert r.missing == [(img, "DAM@2024-12-01#第一条 asset 1")]


def test_an_orphan_a_load_is_about_to_name_is_not_removed(empty_db, store):
    data = (TEXTS / "law_v1.txt").read_bytes()
    h = objstore.put(data)  # left by a load that failed at commit
    with connect(empty_db) as conn, connect(empty_db) as loading:
        _add_law(conn)
        with loading.transaction():  # a load of the same file, stored again, not yet committed
            loading.execute("SELECT pg_advisory_xact_lock_shared(%s)", (objstore.lock_key(h),))
            r = verify(conn, remove_orphans=True, grace=dt.timedelta(0))
            assert r.orphans == [h] and r.removed == [] and objstore.has(h)
        # Something names it after the references were read: the second look keeps it.
        _load(conn)
        from citata.verify import _remove_if_unnamed

        assert not _remove_if_unnamed(conn, h) and objstore.has(h)


def test_a_load_takes_the_objects_lock(empty_db, store, monkeypatch):
    seen = []
    real_put = objstore.put

    def put(data):
        with connect(empty_db) as other:  # verify, at the moment the load stores its file
            row = other.execute(
                "SELECT pg_try_advisory_lock(%s) AS got", (objstore.lock_key(objstore.hash_of(data)),)
            ).fetchone()
            seen.append(row["got"] if row else None)
        return real_put(data)

    with connect(empty_db) as conn:
        _add_law(conn)
        monkeypatch.setattr(objstore, "put", put)
        _load(conn)
    assert seen == [False]
