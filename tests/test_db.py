import sqlite3
import shutil

import pytest

from jarvis import db


def _setup_v1_db(tmp_path, monkeypatch, name="test.db"):
    """Crea un DB su disco allo schema v1 e punta db.MIGRATIONS a una directory isolata."""
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    monkeypatch.setattr(db, "MIGRATIONS", migrations_dir)
    db_path = tmp_path / name
    conn = db.connect(db_path)
    conn.execute(
        "INSERT INTO tasks (source, external_id, title, url, source_status, content_hash, first_seen_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("github", "acme/app#1", "seed", "https://example.com/1", "OPEN", "h1", "2026-01-01", "2026-01-01"),
    )
    return conn, db_path, migrations_dir


def test_snapshot_created_before_pending_migration(tmp_path, monkeypatch):
    conn, db_path, migrations_dir = _setup_v1_db(tmp_path, monkeypatch)
    (migrations_dir / "0002_add_notes.sql").write_text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT);")

    db.migrate(conn)

    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notes'").fetchone() is not None

    snap_path = tmp_path / "snapshots" / "pre-0002_add_notes.db"
    assert snap_path.exists()
    snap_conn = sqlite3.connect(snap_path)
    try:
        assert snap_conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert snap_conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert snap_conn.execute("SELECT title FROM tasks").fetchall() == [("seed",)]
        assert snap_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notes'").fetchone() is None
    finally:
        snap_conn.close()
        conn.close()


def test_no_snapshot_when_nothing_pending(tmp_path, monkeypatch):
    conn, db_path, _ = _setup_v1_db(tmp_path, monkeypatch)
    conn.close()

    snapshots_dir = tmp_path / "snapshots"
    assert not snapshots_dir.exists()

    conn2 = db.connect(db_path)
    try:
        assert not snapshots_dir.exists()
        db.migrate(conn2)
        assert not snapshots_dir.exists()
    finally:
        conn2.close()


def test_memory_db_skips_snapshot(tmp_path, monkeypatch):
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    (migrations_dir / "0002_add_notes.sql").write_text("CREATE TABLE notes (id INTEGER PRIMARY KEY);")
    monkeypatch.setattr(db, "MIGRATIONS", migrations_dir)
    monkeypatch.chdir(tmp_path)

    conn = db.connect(":memory:")
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='notes'").fetchone() is not None
        assert not (tmp_path / "snapshots").exists()
    finally:
        conn.close()


def test_snapshot_retention_keeps_last_n(tmp_path, monkeypatch):
    conn, _, migrations_dir = _setup_v1_db(tmp_path, monkeypatch)
    try:
        for idx in range(2, 9):
            (migrations_dir / f"{idx:04d}_step_{idx}.sql").write_text(f"CREATE TABLE t_{idx} (id INTEGER PRIMARY KEY);")
            db.migrate(conn)

        snapshots = sorted(p.name for p in (tmp_path / "snapshots").glob("pre-*.db"))
        assert len(snapshots) == db.SNAPSHOT_KEEP == 5
        assert snapshots == [
            "pre-0004_step_4.db",
            "pre-0005_step_5.db",
            "pre-0006_step_6.db",
            "pre-0007_step_7.db",
            "pre-0008_step_8.db",
        ]
    finally:
        conn.close()


def test_multiple_pending_migrations_create_single_snapshot(tmp_path, monkeypatch):
    conn, _, migrations_dir = _setup_v1_db(tmp_path, monkeypatch)
    (migrations_dir / "0002_first.sql").write_text("CREATE TABLE a (id INTEGER PRIMARY KEY);")
    (migrations_dir / "0003_second.sql").write_text("CREATE TABLE b (id INTEGER PRIMARY KEY);")
    try:
        db.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        snapshots = list((tmp_path / "snapshots").glob("pre-*.db"))
        assert [p.name for p in snapshots] == ["pre-0002_first.db"]
        snap_conn = sqlite3.connect(snapshots[0])
        try:
            assert snap_conn.execute("PRAGMA user_version").fetchone()[0] == 1
        finally:
            snap_conn.close()
    finally:
        conn.close()


def test_retry_after_failed_migration_replaces_existing_snapshot(tmp_path, monkeypatch):
    conn, _, migrations_dir = _setup_v1_db(tmp_path, monkeypatch)
    mig = migrations_dir / "0002_broken.sql"
    mig.write_text("CREATE TABLE partial (id INTEGER PRIMARY KEY);\nTHIS IS NOT VALID SQL;")
    try:
        with pytest.raises(sqlite3.OperationalError):
            db.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='partial'").fetchone() is None
        assert (tmp_path / "snapshots" / "pre-0002_broken.db").exists()

        mig.write_text("CREATE TABLE recovered (id INTEGER PRIMARY KEY);")
        db.migrate(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert list((tmp_path / "snapshots").glob("*.tmp")) == []
    finally:
        conn.close()


def test_connect_real_migrations_snapshots_on_initial_upgrade(tmp_path):
    """Connessione con le migrazioni reali del repo crea lo snapshot prima di 0002..N e poi non più."""
    db_path = tmp_path / "real.db"
    conn = db.connect(db_path)
    try:
        snapshots = list((tmp_path / "snapshots").glob("pre-*.db"))
        assert len(snapshots) == 1
        assert snapshots[0].name.startswith("pre-0002_")
        snap_conn = sqlite3.connect(snapshots[0])
        try:
            assert snap_conn.execute("PRAGMA user_version").fetchone()[0] == 1
        finally:
            snap_conn.close()
    finally:
        conn.close()

    shutil.rmtree(tmp_path / "snapshots")
    conn2 = db.connect(db_path)
    try:
        assert not (tmp_path / "snapshots").exists()
    finally:
        conn2.close()
