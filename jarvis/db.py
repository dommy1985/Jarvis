"""Connessione SQLite, schema e migrazioni."""

import logging
import sqlite3
import uuid
from pathlib import Path

DB_DIR = Path(__file__).resolve().parent.parent / "db"
SCHEMA = DB_DIR / "schema.sql"
MIGRATIONS = DB_DIR / "migrations"  # NNNN_nome.sql: portano user_version a NNNN
SNAPSHOT_KEEP = 5

log = logging.getLogger(__name__)


def connect(path: str | Path) -> sqlite3.Connection:
    # Transazioni esplicite; la connessione è condivisa tra thread dietro un lock (vedi server.App).
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
        conn.executescript(SCHEMA.read_text())
    migrate(conn)
    return conn


def _main_db_path(conn: sqlite3.Connection) -> Path | None:
    """Percorso del DB principale su disco, o None per DB in memoria o temporanei."""
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row[1] == "main":
            return Path(row[2]) if row[2] else None
    return None


def _snapshot_before_migrate(
    conn: sqlite3.Connection, db_file: Path, migration_stem: str, keep: int = SNAPSHOT_KEEP
) -> Path:
    """Salva uno snapshot consistente prima della migrazione e mantiene gli ultimi `keep`."""
    snapshots_dir = db_file.parent / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    dest = snapshots_dir / f"pre-{migration_stem}.db"
    # VACUUM INTO fallisce se il file esiste già: scriviamo su un nome temporaneo e sostituiamo.
    tmp = snapshots_dir / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    try:
        conn.execute("VACUUM INTO ?", (str(tmp),))
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    log.info("snapshot pre-migrazione: %s", dest)
    if keep > 0:
        snapshots = sorted(
            snapshots_dir.glob("pre-*.db"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
        )
        for old in snapshots[:-keep]:
            old.unlink(missing_ok=True)
    return dest


def migrate(conn: sqlite3.Connection, keep: int = SNAPSHOT_KEEP) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    pending = [
        (target, file)
        for file in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        if (target := int(file.name[:4])) > version
    ]
    if not pending:
        return
    if db_file := _main_db_path(conn):
        _snapshot_before_migrate(conn, db_file, pending[0][1].stem, keep=keep)
    for target, file in pending:
        try:
            conn.executescript(f"BEGIN;\n{file.read_text()}\nPRAGMA user_version = {target};\nCOMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
