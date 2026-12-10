"""The object store, the order of a load's writes, and `verify`."""

import datetime as dt
import os
import threading
from pathlib import Path

import psycopg
import pytest

from citata import load, objstore
from citata.db import connect
from citata.verify import _remove_if_unnamed, verify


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


def test_put_syncs_the_directory(store, monkeypatch):
    synced = []
    monkeypatch.setattr(objstore, "_fsync_dir", synced.append)
    h = objstore.put(b"durable")
    # The new two-character directory in the store's root, then the new name in it.
    assert synced == [objstore.path_of(h).parent.parent, objstore.path_of(h).parent]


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


def test_a_load_stores_its_file_last(law_conn, load_dam, texts, store, monkeypatch):
    def fail(data):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(objstore, "put", fail)
        with pytest.raises(OSError, match="disk full"):
            load_dam(law_conn)
    assert law_conn.execute("SELECT count(*) AS n FROM kb.version").fetchone() == {"n": 0}
    assert law_conn.execute("SELECT count(*) AS n FROM kb.work").fetchone() == {"n": 0}
    load_dam(law_conn)
    v = law_conn.execute("SELECT source_hash, source_type FROM kb.version").fetchone()
    assert v is not None
    assert objstore.get(v["source_hash"]) == (texts / "law_v1.txt").read_bytes()
    assert v["source_type"] == "text/plain"


def test_a_refused_load_stores_nothing(law_conn, load_dam, texts, store):
    with pytest.raises(load.LoadRefused):
        load_dam(law_conn, "law_broken.txt")
    load_dam(law_conn)
    with pytest.raises(psycopg.errors.UniqueViolation):
        load_dam(law_conn, "law_v2.txt")  # the same version date with other bytes: refused before storing
    assert [h for h, _ in objstore.objects()] == [objstore.hash_of((texts / "law_v1.txt").read_bytes())]


def test_verify(law_conn, load_dam, store):
    load_dam(law_conn)
    load_dam(law_conn, "law_v2.txt", dt.date(2026, 5, 1))
    r = verify(law_conn)
    assert r.ok and r.objects == 2 and r.references == 2 and not r.orphans

    orphan = objstore.put(b"left by a load that failed at commit")
    leftover = store / orphan[:2] / f".{orphan[2:10]}.abc.tmp"
    leftover.write_bytes(b"half")
    r = verify(law_conn)
    assert r.ok and r.orphans == [orphan] and r.leftovers == [leftover]
    r = verify(law_conn, remove_orphans=True)  # younger than the grace period: kept
    assert r.removed == [] and objstore.has(orphan)
    r = verify(law_conn, remove_orphans=True, grace=dt.timedelta(0))
    assert set(r.removed) == {orphan, str(leftover)}
    assert not objstore.has(orphan) and not leftover.exists()

    v1, v2 = (row["source_hash"] for row in law_conn.execute("SELECT source_hash FROM kb.version ORDER BY 1"))
    objstore.path_of(v1).unlink()
    p = objstore.path_of(v2)
    p.chmod(0o644)
    p.write_bytes(b"tampered")
    r = verify(law_conn, remove_orphans=True, grace=dt.timedelta(0))
    assert not r.ok
    assert [h for h, _ in r.missing] == [v1] and r.missing[0][1].startswith("DAM@")
    assert r.damaged == [v2] and r.removed == []  # a damaged file is never removed


def test_verify_checks_asset_files(law_conn, load_dam, store):
    load_dam(law_conn)
    img = objstore.put(b"an image")
    law_conn.execute(
        """INSERT INTO kb.asset (provision_id, kind, ordinal, caption, object_hash)
           SELECT provision_id, 'figure', 1, 'Figure 1', %s FROM kb.provision WHERE path = '第一条'""",
        (img,),
    )
    assert verify(law_conn).ok and verify(law_conn).orphans == []
    objstore.path_of(img).unlink()
    assert verify(law_conn).missing == [(img, "DAM@2024-12-01#第一条 asset 1")]


def test_an_orphan_a_load_is_about_to_name_is_not_removed(law_conn, load_dam, texts, empty_db, store):
    h = objstore.put((texts / "law_v1.txt").read_bytes())  # left by a load that failed at commit
    with connect(empty_db) as loading, loading.transaction():  # a load of the same file, not yet committed
        loading.execute("SELECT pg_advisory_xact_lock_shared(%s)", (objstore.lock_key(h),))
        r = verify(law_conn, remove_orphans=True, grace=dt.timedelta(0))
        assert r.orphans == [h] and r.removed == [] and objstore.has(h)
    # Something names it after the references were read: the second look keeps it.
    load_dam(law_conn)
    assert not _remove_if_unnamed(law_conn, h) and objstore.has(h)


def test_a_load_takes_the_objects_lock(law_conn, load_dam, empty_db, store, monkeypatch):
    seen = []
    real_put = objstore.put

    def put(data):
        with connect(empty_db) as other:  # verify, at the moment the load stores its file
            row = other.execute(
                "SELECT pg_try_advisory_lock(%s) AS got", (objstore.lock_key(objstore.hash_of(data)),)
            ).fetchone()
            seen.append(row["got"] if row else None)
        return real_put(data)

    monkeypatch.setattr(objstore, "put", put)
    load_dam(law_conn)
    assert seen == [False]
