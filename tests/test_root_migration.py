"""Tests for auto_vacuum root-page migration and old-page reuse.

The device ledger runs with ``auto_vacuum=FULL``: dropping abandoned tables
relocates the meter table's root page without changing its definition.  The
history API must follow the table to its new root page (resolved from
sqlite_master at each commit boundary), must not report the migration or the
recycling of the vacated page as multiplier changes, and must still return
the verified prefix when the WAL breaks inside the migration transaction.
"""

from __future__ import annotations

import sqlite3

import pytest

from app.btree import BTreeError, PageStore, find_row, introspect_table, read_table_entry
from app.wal import parse_wal
from scripts.migration_fixtures import (
    IMPOSTOR_MULTIPLIER,
    build_migration_plus_update_scenario,
)
from scripts.wal_fixtures import corrupt_frame, truncate_after_frame
from tests.conftest import analyze


def _pairs(history):
    return [(c.old["multiplier"], c.new["multiplier"]) for c in history.changes]


def test_fixture_root_page_really_migrated(migration_dataset):
    scenario = migration_dataset
    assert scenario.root_after != scenario.root_before
    # The backup still records the pre-migration root page.
    info = introspect_table(scenario.backup_path, "meter")
    assert info.root_page == scenario.root_before
    # The live database (backup + WAL applied by SQLite itself) agrees the
    # root moved and that the reuse table got the vacated page.
    assert scenario.reused_table


def test_history_follows_table_across_root_migration(migration_dataset):
    scenario = migration_dataset
    history, wal = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    assert history.baseline.present is True
    assert history.baseline.multiplier == 1.0
    assert _pairs(history) == list(scenario.expected_pairs)
    # The three value changes belong to txn 1, 3 and 5 respectively.
    assert [c.commit_frame for c in history.changes] == [
        wal.commit_frames[0],
        wal.commit_frames[2],
        wal.commit_frames[4],
    ]
    for change in history.changes:
        assert change.old_state == "present" and change.new_state == "present"


def test_pure_migration_transaction_emits_nothing(migration_dataset):
    scenario = migration_dataset
    history, wal = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    migration_commit = wal.commit_frames[1]  # txn 2: DROP junk tables only
    assert all(c.commit_frame != migration_commit for c in history.changes)


def test_old_page_reuse_emits_nothing(migration_dataset):
    scenario = migration_dataset
    history, wal = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    reuse_commit = wal.commit_frames[3]  # txn 4: impostor table on old root
    assert all(c.commit_frame != reuse_commit for c in history.changes)
    # The impostor multiplier never leaks into the meter's history.
    for change in history.changes:
        assert change.old["multiplier"] != IMPOSTOR_MULTIPLIER
        assert change.new["multiplier"] != IMPOSTOR_MULTIPLIER


def test_stale_root_page_would_misreport(migration_dataset):
    """Documents the original bug: a root page pinned from the backup reads
    the impostor row once another table reuses the vacated page."""
    scenario = migration_dataset
    wal = parse_wal(scenario.wal_path.read_bytes())
    store = PageStore(scenario.backup_path, wal.page_size, 0)
    try:
        for frame in wal.frames:
            store.apply_frame(frame)
        # Pinned to the backup's root page, the final overlay state resolves
        # the target meter to the impostor row planted by the reuse table.
        row = find_row(store, scenario.root_before, 0, scenario.target_meter)
        assert row is not None
        assert row[1] == IMPOSTOR_MULTIPLIER
        # The fixed resolution path sees the real table instead.
        root_page, _sql = read_table_entry(store, "meter")
        assert root_page == scenario.root_after
    finally:
        store.close()


def test_root_resolution_at_each_commit_boundary(migration_dataset):
    """Replay commit by commit: sqlite_master reports the old root page up
    to the migration commit and the new one afterwards."""
    scenario = migration_dataset
    wal = parse_wal(scenario.wal_path.read_bytes())
    store = PageStore(scenario.backup_path, wal.page_size, 0)
    migration_commit = wal.commit_frames[1]
    try:
        for frame in wal.frames:
            store.apply_frame(frame)
            if not frame.is_commit:
                continue
            root_page, _ = read_table_entry(store, "meter")
            if frame.index < migration_commit:
                assert root_page == scenario.root_before
            else:
                assert root_page == scenario.root_after
    finally:
        store.close()


def test_migration_and_value_change_same_transaction(tmp_path):
    """A transaction that both migrates the root page and edits the row is
    compared pre/post commit: exactly one entry, no migration noise."""
    scenario = build_migration_plus_update_scenario(tmp_path / "combo")
    history, wal = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    assert history.baseline.multiplier == 1.0
    assert _pairs(history) == [(1.0, 7.0)]
    assert len(history.changes) == 1
    assert history.changes[0].commit_frame == wal.commit_frames[-1]


def test_truncated_inside_migration_transaction(migration_dataset):
    scenario = migration_dataset
    blob = scenario.wal_path.read_bytes()
    wal = parse_wal(blob)
    txn1_commit = wal.commit_frames[0]
    migration_commit = wal.commit_frames[1]
    # Cut in the middle of the migration transaction (txn 2).
    mid_frame = (txn1_commit + 1 + migration_commit) // 2
    scenario.wal_path.write_bytes(truncate_after_frame(blob, keep_frames=mid_frame))

    history, damaged = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    assert damaged.error_kind == "truncated"
    assert txn1_commit < damaged.error_frame_index <= migration_commit
    # Only the pre-migration change survives; the last verified commit frame
    # is txn 1's, before the migration transaction started.
    assert history.last_verified_commit_frame == txn1_commit
    assert _pairs(history) == [(1.0, 100.0)]
    assert all(c.commit_frame <= txn1_commit for c in history.changes)


def test_corrupted_inside_migration_transaction(migration_dataset):
    scenario = migration_dataset
    blob = scenario.wal_path.read_bytes()
    wal = parse_wal(blob)
    txn1_commit = wal.commit_frames[0]
    migration_commit = wal.commit_frames[1]
    mid_frame = (txn1_commit + 1 + migration_commit) // 2
    scenario.wal_path.write_bytes(corrupt_frame(blob, mid_frame))

    history, damaged = analyze(
        scenario.backup_path, scenario.wal_path, meter_no=scenario.target_meter
    )
    assert damaged.error_kind == "corrupted"
    assert damaged.error_frame_index == mid_frame
    assert history.last_verified_commit_frame == txn1_commit
    assert _pairs(history) == [(1.0, 100.0)]


def test_table_dropped_inside_wal_round_raises(tmp_path):
    """If the meter table itself is dropped inside the WAL round, the query
    fails loudly instead of silently reading a recycled page."""
    work = tmp_path / "dropped"
    work.mkdir()
    db_path = work / "meter.db"
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute(
        "CREATE TABLE meter (meter_no TEXT PRIMARY KEY, multiplier REAL NOT NULL)"
    )
    con.execute("INSERT INTO meter VALUES ('M-1001', 1.0)")
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    import shutil

    backup = work / "backup.db"
    shutil.copyfile(db_path, backup)
    con.execute("DROP TABLE meter")
    con.commit()
    wal_path = work / "saved.wal"
    shutil.copyfile(db_path.with_name("meter.db-wal"), wal_path)
    con.close()

    with pytest.raises(BTreeError, match="not found in sqlite_master"):
        analyze(backup, wal_path, meter_no="M-1001")
