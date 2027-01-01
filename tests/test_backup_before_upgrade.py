"""Tests for the copy taken before a schema upgrade.

SQLite migrations are not atomic. One that is interrupted leaves a half-migrated file that fails
every later start, so the database is copied before the migrations touch it.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import URL

from spoolman.database.database import BACKUP_NAME, MIGRATIONS_DIR, Database

REVISIONS = [script.revision for script in ScriptDirectory(str(MIGRATIONS_DIR)).walk_revisions()]
HEAD, PREVIOUS = REVISIONS[0], REVISIONS[1]
COPY_NAME = f"spoolman-before-upgrade-from-{PREVIOUS}.db"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "live.db"


@pytest.fixture
def db(db_path: Path) -> Database:
    return Database(URL.create(drivername="sqlite+aiosqlite", database=str(db_path)))


@pytest.fixture
def backups(tmp_path: Path) -> Path:
    return tmp_path / "backups"


def create_database(path: Path, revision: str | None) -> None:
    """Create a database with one spool, at the given schema revision."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE spool (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO spool (note) VALUES ('original')")
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        if revision is not None:
            conn.execute("INSERT INTO alembic_version VALUES (?)", (revision,))


def add_spool(path: Path, note: str) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO spool (note) VALUES (?)", (note,))


def read(path: Path, query: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(query).fetchall()


def test_old_revision_is_copied(db: Database, db_path: Path, backups: Path):
    create_database(db_path, PREVIOUS)

    result = db.backup_before_upgrade(backups)

    assert result.created is True
    assert result.path == backups / COPY_NAME
    assert [p.name for p in backups.iterdir()] == [COPY_NAME]
    assert read(backups / COPY_NAME, "SELECT note FROM spool") == [("original",)]
    assert read(backups / COPY_NAME, "SELECT version_num FROM alembic_version") == [(PREVIOUS,)]


def test_repeated_start_keeps_the_first_copy(db: Database, db_path: Path, backups: Path):
    """After an interrupted migration the live file is the damaged one, so it must not replace the copy."""
    create_database(db_path, PREVIOUS)
    db.backup_before_upgrade(backups)
    add_spool(db_path, "half-migrated")

    result = db.backup_before_upgrade(backups)

    assert result.created is False
    assert [p.name for p in backups.iterdir()] == [COPY_NAME]
    assert read(backups / COPY_NAME, "SELECT note FROM spool") == [("original",)]


def test_current_revision_is_not_copied(db: Database, db_path: Path, backups: Path):
    create_database(db_path, HEAD)
    assert db.backup_before_upgrade(backups).path is None
    assert not backups.exists()


def test_missing_database_is_not_created(db: Database, db_path: Path, backups: Path):
    assert db.backup_before_upgrade(backups).path is None
    assert not db_path.exists()
    assert not backups.exists()


def test_database_without_a_revision_is_not_copied(db: Database, db_path: Path, backups: Path):
    """Alembic creates its table before the first migration runs, and an empty file is a fresh install too."""
    db_path.touch()
    assert db.backup_before_upgrade(backups).path is None
    create_database(db_path, None)
    assert db.backup_before_upgrade(backups).path is None
    assert not backups.exists()


def test_other_databases_are_skipped(backups: Path):
    db = Database(URL.create(drivername="postgresql+asyncpg", host="localhost", database="spoolman"))
    assert db.backup_before_upgrade(backups).path is None
    assert not backups.exists()


def test_rotation_leaves_the_copy_alone(db: Database, db_path: Path, backups: Path):
    create_database(db_path, PREVIOUS)
    db.backup_before_upgrade(backups)

    for i in range(4):
        add_spool(db_path, f"change-{i}")
        db._last_rotation = None  # noqa: SLF001
        assert db.backup_and_rotate(backups, num_backups=2).created is True

    assert sorted(p.name for p in backups.iterdir()) == [
        COPY_NAME,
        BACKUP_NAME,
        f"{BACKUP_NAME}.1",
        f"{BACKUP_NAME}.2",
    ]
    assert read(backups / COPY_NAME, "SELECT note FROM spool") == [("original",)]


def test_unusable_backup_folder_warns_and_continues(
    db: Database,
    db_path: Path,
    backups: Path,
    caplog: pytest.LogCaptureFixture,
):
    create_database(db_path, PREVIOUS)
    backups.write_text("a file where the folder should be")

    assert db.backup_before_upgrade(backups).path is None

    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert str(backups) in warnings[0]


def test_newer_database_is_refused(
    db: Database,
    db_path: Path,
    backups: Path,
    caplog: pytest.LogCaptureFixture,
):
    create_database(db_path, "ffffffffffff")

    with pytest.raises(SystemExit) as exc_info:
        db.backup_before_upgrade(backups)

    assert exc_info.value.code == 1
    assert "newer version" in caplog.text
    assert not backups.exists()
