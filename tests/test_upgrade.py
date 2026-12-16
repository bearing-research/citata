"""Schema upgrades: a database made by an earlier citata is brought up to this one's schema without rebuilding."""

import shutil

import psycopg
import pytest
from typer.testing import CliRunner

from citata import db
from citata.cli import app
from citata.db import SchemaOutOfDate, applied, check_current, pending, upgrade


def _before_upgrades(conn) -> None:
    """A database made at the baseline by citata before it recorded upgrades."""
    conn.execute("DROP TABLE kb.schema_upgrade")


@pytest.fixture
def schema_dir(tmp_path):
    """A copy of the schema files, to add upgrades to."""
    d = tmp_path / "schema"
    shutil.copytree(db.SCHEMA_DIR, d)
    return d


def test_a_new_database_is_current(conn):
    assert applied(conn) == ["baseline", *db.UPGRADES]
    assert pending(conn) == []
    check_current(conn)
    assert upgrade(conn) == []


def test_a_database_from_before_the_record_is_taken_as_the_baseline(conn):
    _before_upgrades(conn)
    assert pending(conn) == ["baseline", *db.UPGRADES]
    with pytest.raises(SchemaOutOfDate, match="citata upgrade"):
        check_current(conn)
    assert upgrade(conn) == ["baseline", *db.UPGRADES]
    check_current(conn)
    with pytest.raises(psycopg.errors.RestrictViolation):
        conn.execute("DELETE FROM kb.schema_upgrade")


def test_a_database_older_than_the_baseline_is_refused(conn, monkeypatch):
    _before_upgrades(conn)
    monkeypatch.setattr(db, "BASELINE_MARK", ("version", "a_column_from_the_future"))
    with pytest.raises(SchemaOutOfDate, match="rebuild"):
        upgrade(conn)
    assert applied(conn) is None


def test_an_empty_database_is_refused(make_db):
    with db.connect(make_db()) as conn, pytest.raises(SchemaOutOfDate, match="citata init"):
        pending(conn)


def test_upgrades_run_in_order_once(conn, schema_dir):
    (schema_dir / "upgrades" / "add_note.sql").write_text("ALTER TABLE kb.corpus ADD COLUMN note text;")
    (schema_dir / "upgrades" / "fill_note.sql").write_text("UPDATE kb.corpus SET note = 'x';")
    both = (*db.UPGRADES, "add_note", "fill_note")
    assert pending(conn, both) == ["add_note", "fill_note"]
    assert upgrade(conn, schema_dir, both) == ["add_note", "fill_note"]
    assert upgrade(conn, schema_dir, both) == []
    assert applied(conn) == ["baseline", *db.UPGRADES, "add_note", "fill_note"]
    # older code on a newer database: refused, not silently served
    with pytest.raises(SchemaOutOfDate, match="newer code"):
        pending(conn, db.UPGRADES)


def test_a_failed_upgrade_leaves_nothing(conn, schema_dir):
    (schema_dir / "upgrades" / "good.sql").write_text("ALTER TABLE kb.corpus ADD COLUMN note text;")
    (schema_dir / "upgrades" / "bad.sql").write_text("ALTER TABLE kb.corpus ADD COLUMN other text; SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        upgrade(conn, schema_dir, (*db.UPGRADES, "good", "bad"))
    assert applied(conn) == ["baseline", *db.UPGRADES, "good"]  # the first is kept, the failed one left no trace
    cols = conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'corpus' AND column_name = 'other'"
    ).fetchall()
    assert cols == []


def test_the_server_refuses_an_old_schema(empty_db, conn, monkeypatch, web_app):
    _before_upgrades(conn)
    monkeypatch.setenv("CITATA_DSN", empty_db)
    with pytest.raises(SchemaOutOfDate):
        web_app()


def test_cli(empty_db, conn, monkeypatch):
    monkeypatch.setenv("CITATA_DSN", empty_db)
    runner = CliRunner()
    assert runner.invoke(app, ["upgrade", "--check"]).exit_code == 0
    _before_upgrades(conn)
    r = runner.invoke(app, ["upgrade", "--check"])
    assert r.exit_code == 1 and "baseline" in r.output
    r = runner.invoke(app, ["mcp", "--person", "x", "--as-of", "2025-01-01"])
    assert r.exit_code == 2 and "citata upgrade" in r.output
    r = runner.invoke(app, ["upgrade"])
    assert r.exit_code == 0 and "applied: baseline" in r.output
    assert runner.invoke(app, ["upgrade"]).output.strip() == "up to date"


def test_older_than_the_baseline_is_named_at_once(conn, monkeypatch):
    _before_upgrades(conn)
    monkeypatch.setattr(db, "BASELINE_MARK", ("version", "a_column_from_the_future"))
    with pytest.raises(SchemaOutOfDate, match="rebuild"):
        check_current(conn)


def test_the_record_keeps_the_order_applied(conn, schema_dir, monkeypatch):
    names = ("zz_first", "aa_second")
    for n in names:
        (schema_dir / "upgrades" / f"{n}.sql").write_text("SELECT 1;")
    upgrade(conn, schema_dir, (*db.UPGRADES, *names))
    assert applied(conn) == ["baseline", *db.UPGRADES, *names]


def test_upgrade_needs_autocommit(empty_db):
    with db.connect(empty_db, autocommit=False) as c, pytest.raises(ValueError, match="autocommit"):
        upgrade(c)
