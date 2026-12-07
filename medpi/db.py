"""SQLite engine, sessions and a tiny forward-only migration runner.

Migrations are plain SQL files in ``medpi/migrations`` named ``NNNN_description.sql``.
The applied version is tracked with ``PRAGMA user_version``; each file runs in its
own transaction and the database is snapshotted before upgrading a non-empty DB.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_RE = re.compile(r"^(\d{4})_[\w-]+\.sql$")


class Base(DeclarativeBase):
    pass


def available_migrations() -> list[tuple[int, Path]]:
    found = []
    for path in MIGRATIONS_DIR.iterdir():
        m = _MIGRATION_RE.match(path.name)
        if m:
            found.append((int(m.group(1)), path))
    return sorted(found)


def schema_version(db_path: Path) -> int:
    con = sqlite3.connect(db_path)
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


def migrate(db_path: Path, backups_dir: Path | None = None) -> int:
    """Apply pending migrations. Returns the resulting schema version."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    existed = db_path.exists() and db_path.stat().st_size > 0
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        current = con.execute("PRAGMA user_version").fetchone()[0]
        pending = [(v, p) for v, p in available_migrations() if v > current]
        if not pending:
            return current
        if existed and current > 0 and backups_dir is not None:
            backups_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            snapshot = backups_dir / f"pre-migration-v{current}-{stamp}.db"
            dest = sqlite3.connect(snapshot)
            try:
                con.backup(dest)
            finally:
                dest.close()
            log.info("Saved pre-migration snapshot to %s", snapshot)
        for version, path in pending:
            sql = path.read_text(encoding="utf-8")
            log.info("Applying migration %s", path.name)
            try:
                con.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
            except Exception:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
            current = version
        return current
    finally:
        con.close()


def make_engine(db_path: Path) -> Engine:
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_con, _record):  # pragma: no cover - trivial
        cur = dbapi_con.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    return engine


class Database:
    """Owns the engine + session factory for one data directory."""

    def __init__(self, db_path: Path, backups_dir: Path | None = None):
        self.db_path = db_path
        migrate(db_path, backups_dir)
        self.engine = make_engine(db_path)
        self.session_factory = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self.session_factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def dispose(self) -> None:
        self.engine.dispose()


def copy_db_file(src: Path, dest: Path) -> None:
    """Consistent copy of a live SQLite database (handles WAL)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    s = sqlite3.connect(src)
    d = sqlite3.connect(tmp)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    shutil.move(tmp, dest)
