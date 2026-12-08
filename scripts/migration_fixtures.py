"""Build a real SQLite auto_vacuum root-page-migration scenario.

The device-ledger database runs with ``auto_vacuum=FULL``.  Dropping the
abandoned ``junk*`` tables frees pages below the ``meter`` table's root, so
SQLite relocates the meter root page on commit and records the new location
in ``sqlite_master`` — the table definition itself never changes.  A history
query that pins the root page from the backup then (a) misses every
post-migration edit and (b) can mistake another table's rows for meter rows
once the vacated page is recycled.

Transaction layout produced here (one WAL round, no checkpoint):

  txn 1  UPDATE meter M-1001: 1.0 -> 100.0   (pre-migration change)
  txn 2  DROP TABLE junk0..junk7             (root page migrates, no edit)
  txn 3  UPDATE meter M-1001: 100.0 -> 200.0 (post-migration change)
  txn 4  CREATE reuse_* until one lands on the vacated root page and
         INSERT impostor row ('M-1001', 999.0) (old-page reuse, no edit)
  txn 5  UPDATE meter M-1001: 200.0 -> 300.0 (post-reuse change)

The builder self-validates: it asserts the root page really moved and that
some reuse table really received the vacated page, so fixtures fail loudly
rather than silently if SQLite's allocation strategy ever changes.
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path

METER_DDL = (
    "CREATE TABLE meter ("
    "meter_no TEXT PRIMARY KEY, "
    "multiplier REAL NOT NULL, "
    "note TEXT)"
)
REUSE_DDL = (
    "(meter_no TEXT PRIMARY KEY, multiplier REAL NOT NULL, note TEXT)"
)
JUNK_TABLES = 8
JUNK_ROWS = 8
TARGET_METER = "M-1001"
IMPOSTOR_MULTIPLIER = 999.0
MAX_REUSE_TABLES = 30


@dataclass(frozen=True)
class MigrationScenario:
    backup_path: Path
    wal_path: Path
    target_meter: str
    root_before: int  # meter root page recorded in the backup
    root_after: int  # meter root page after the DROP migration
    reused_table: str  # table that received the vacated root page
    # (old, new) multiplier pairs the fixed analyzer must report, in order.
    expected_pairs: tuple[tuple[float, float], ...]


def _roots(con: sqlite3.Connection) -> dict[str, int]:
    return dict(
        con.execute(
            "SELECT name, rootpage FROM sqlite_master WHERE type='table'"
        ).fetchall()
    )


def _open_migration_db(db_path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db_path)
    # Small pages make the b-tree span many pages; auto_vacuum=FULL is the
    # scenario under test; the tiny cache spills dirty pages into the WAL
    # mid-transaction exactly as a busy ledger database would.
    con.execute("PRAGMA page_size=512")
    con.execute("PRAGMA auto_vacuum=FULL")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("PRAGMA cache_size=-1")
    return con


def _seed(con: sqlite3.Connection) -> None:
    for i in range(JUNK_TABLES):
        con.execute(f"CREATE TABLE junk{i} (id INTEGER PRIMARY KEY, payload TEXT)")
        con.executemany(
            f"INSERT INTO junk{i}(payload) VALUES (?)", [("J" * 250,)] * JUNK_ROWS
        )
    con.execute(METER_DDL)
    con.executemany(
        "INSERT INTO meter(meter_no, multiplier, note) VALUES (?, ?, ?)",
        [(f"M-{i:04d}", 1.0, f"note-{i}") for i in range(1001, 1040)],
    )
    con.commit()


def _drop_junk_in_one_transaction(con: sqlite3.Connection) -> None:
    con.execute("BEGIN")
    for i in range(JUNK_TABLES):
        con.execute(f"DROP TABLE junk{i}")
    con.execute("COMMIT")


def _reuse_old_root_page(con: sqlite3.Connection, old_root: int) -> str:
    """Create tables (in one transaction) until one occupies ``old_root``,
    then plant an impostor meter row in it."""
    con.execute("BEGIN")
    reused = None
    for i in range(MAX_REUSE_TABLES):
        name = f"reuse_{i}"
        con.execute(f"CREATE TABLE {name} {REUSE_DDL}")
        if _roots(con)[name] == old_root:
            con.execute(
                f"INSERT INTO {name} VALUES (?, ?, 'impostor')",
                (TARGET_METER, IMPOSTOR_MULTIPLIER),
            )
            reused = name
            break
    con.execute("COMMIT")
    if reused is None:
        raise RuntimeError(
            f"no reuse table landed on vacated root page {old_root} "
            f"within {MAX_REUSE_TABLES} attempts"
        )
    return reused


def build_migration_scenario(work: Path) -> MigrationScenario:
    """Create ``backup.db`` + ``saved.wal`` under ``work`` (must be empty)."""
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "meter.db"
    con = _open_migration_db(db_path)
    _seed(con)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    backup_path = work / "backup.db"
    shutil.copyfile(db_path, backup_path)
    root_before = _roots(con)["meter"]

    con.execute(
        "UPDATE meter SET multiplier=100.0 WHERE meter_no=?", (TARGET_METER,)
    )
    con.commit()  # txn 1

    _drop_junk_in_one_transaction(con)  # txn 2: root page migrates here
    root_after = _roots(con)["meter"]
    if root_after == root_before:
        raise RuntimeError(
            "meter root page did not migrate; fixture construction is broken"
        )

    con.execute(
        "UPDATE meter SET multiplier=200.0 WHERE meter_no=?", (TARGET_METER,)
    )
    con.commit()  # txn 3

    reused = _reuse_old_root_page(con, root_before)  # txn 4

    con.execute(
        "UPDATE meter SET multiplier=300.0 WHERE meter_no=?", (TARGET_METER,)
    )
    con.commit()  # txn 5

    wal_path = work / "saved.wal"
    shutil.copyfile(db_path.with_name(db_path.name + "-wal"), wal_path)
    con.close()  # closing would checkpoint/remove the original WAL

    return MigrationScenario(
        backup_path=backup_path,
        wal_path=wal_path,
        target_meter=TARGET_METER,
        root_before=root_before,
        root_after=root_after,
        reused_table=reused,
        expected_pairs=((1.0, 100.0), (100.0, 200.0), (200.0, 300.0)),
    )


def build_migration_plus_update_scenario(work: Path) -> MigrationScenario:
    """Variant: the DROP migration and a multiplier edit share one transaction.

    Only the pre/post-commit values may be reported — the migration itself is
    not a change, and the intermediate states inside the transaction are
    invisible.
    """
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "meter.db"
    con = _open_migration_db(db_path)
    _seed(con)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    backup_path = work / "backup.db"
    shutil.copyfile(db_path, backup_path)
    root_before = _roots(con)["meter"]

    con.execute("BEGIN")
    for i in range(JUNK_TABLES):
        con.execute(f"DROP TABLE junk{i}")
    con.execute(
        "UPDATE meter SET multiplier=7.0 WHERE meter_no=?", (TARGET_METER,)
    )
    con.execute("COMMIT")
    root_after = _roots(con)["meter"]
    if root_after == root_before:
        raise RuntimeError(
            "meter root page did not migrate; fixture construction is broken"
        )

    wal_path = work / "saved.wal"
    shutil.copyfile(db_path.with_name(db_path.name + "-wal"), wal_path)
    con.close()

    return MigrationScenario(
        backup_path=backup_path,
        wal_path=wal_path,
        target_meter=TARGET_METER,
        root_before=root_before,
        root_after=root_after,
        reused_table="",
        expected_pairs=((1.0, 7.0),),
    )
