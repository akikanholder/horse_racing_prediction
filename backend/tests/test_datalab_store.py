"""接続チェック、スナップショット、蓄積。実 DB は開かない。"""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from backend.datalab.connection import (
    DatalabPathRejected,
    connect_jvdata,
    iter_year_ranges,
    probe_jvdata,
    result_boundaries,
    sqlite_uri,
)
from backend.datalab.post_d import PostDStore
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot, resolve_snapshot_path
from tests.datalab_fixtures import (
    CHUKYO_11,
    CONFIRMED_DAY,
    ENTRY_DAY,
    H_FEW,
    H_MANY,
    build_jvdata,
    build_snapshot,
    record_bundle_worker,
    record_worker,
    settled_bundle,
    settled_result,
)


def test_fixed_path_is_rejected_and_missing_machine_is_not_found(tmp_path: Path):
    with pytest.raises(DatalabPathRejected):
        probe_jvdata(tmp_path / "other.db")
    with pytest.raises(DatalabPathRejected):
        connect_jvdata(tmp_path / "other.db")
    missing = probe_jvdata()
    assert missing.status == "not_found"
    uri = sqlite_uri(r"C:\ProgramData\JvLinkToImporter\jvdata.db")
    assert uri == "file:///C:/ProgramData/JvLinkToImporter/jvdata.db?mode=ro"
    assert "immutable" not in uri
    assert "immutable=1" in sqlite_uri(r"C:\ProgramData\JvLinkToImporter\jvdata.db", immutable=True)


def test_ro_connection_rejects_writes_and_does_not_add_files(tmp_path: Path):
    folder = tmp_path / "dbdir"
    folder.mkdir()
    db = folder / "fixture.db"
    build_jvdata(db)
    before = sorted(path.name for path in folder.iterdir())
    os.chmod(db, 0o444)
    os.chmod(folder, 0o555)
    try:
        probe = probe_jvdata(db, allow_path_override=True)
        conn = connect_jvdata(db, allow_path_override=True)
        try:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE nope (id INTEGER)")
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO kaisaibi (kaisaibi) VALUES ('20260101')")
            assert "immutable" not in sqlite_uri(db)
        finally:
            conn.close()
        after = sorted(path.name for path in folder.iterdir())
    finally:
        os.chmod(folder, 0o755)
        os.chmod(db, 0o644)
    assert before == after
    assert probe.status == "ok"
    assert probe.journal_mode
    assert set(probe.sidecars) == {"-wal", "-shm", "-journal"}
    assert probe.results_as_of == CONFIRMED_DAY
    assert probe.entries_as_of == ENTRY_DAY


def test_schema_mismatch_busy_and_confirmed_boundary(tmp_path: Path):
    broken = tmp_path / "broken.db"
    build_jvdata(broken, drop=("race_shosai", "tenko_code"))
    mismatch = probe_jvdata(broken, allow_path_override=True)
    assert mismatch.status == "schema_mismatch"
    assert "tenko_code" in mismatch.missing["race_shosai"]

    fresh = tmp_path / "fresh.db"
    heartbeat = "2026-12-08 01:04:48"
    build_jvdata(fresh, heartbeat=heartbeat)
    busy = probe_jvdata(
        fresh,
        allow_path_override=True,
        now=datetime(2026, 12, 8, 1, 9, tzinfo=UTC),
    )
    assert busy.status == "busy"
    quiet = probe_jvdata(
        fresh,
        allow_path_override=True,
        now=datetime(2026, 12, 8, 5, 0, tzinfo=UTC),
    )
    assert quiet.status == "ok"
    conn = connect_jvdata(fresh, allow_path_override=True)
    try:
        results, entries = result_boundaries(conn)
        assert results == CONFIRMED_DAY
        assert entries == ENTRY_DAY
        count = conn.execute(
            "SELECT COUNT(*) FROM umagoto_race_joho WHERE race_code = ? AND data_kubun = '2'",
            (CHUKYO_11,),
        ).fetchone()
        assert count is not None and count[0] == 16
        zeros = conn.execute(
            "SELECT soha_time, tansho_odds, kakutei_chakujun, futan_juryo "
            "FROM umagoto_race_joho WHERE race_code = ? AND umaban = '01'",
            (CHUKYO_11,),
        ).fetchone()
        assert tuple(zeros) == ("0000", "0000", "00", "580")
    finally:
        conn.close()
    ranges = list(iter_year_ranges(date(2025, 11, 1), date(2026, 2, 2)))
    assert ranges == [(date(2025, 11, 1), date(2025, 12, 31)), (date(2026, 1, 1), date(2026, 2, 2))]


def test_snapshot_reader_filters_kubun_and_stays_read_only(tmp_path: Path, monkeypatch):
    path = tmp_path / "snap.sqlite"
    build_snapshot(path)
    folder_before = sorted(item.name for item in tmp_path.iterdir())
    reader = open_snapshot(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader._conn.execute("CREATE TABLE nope (id INTEGER)")
        assert reader.db_as_of == CONFIRMED_DAY
        assert reader.entries_as_of == ENTRY_DAY
        assert reader.created_at.isoformat().startswith("2026-12-08T11:57:27")
        runs = reader.runs([H_MANY], before=date(2026, 12, 7))[H_MANY]
        names = {row["race_name"] for row in runs}
        assert len(runs) == 20
        assert "NEW" in names
        assert "OLD" not in names
        assert "KUBUN2" not in names
        assert "AFTER_AS_OF" not in names
        assert "重不良" in names
        assert reader.horses([H_MANY])[H_MANY]["name"] == "テストホース"
    finally:
        reader.close()
    assert sorted(item.name for item in tmp_path.iterdir()) == folder_before

    conn = sqlite3.connect(path)
    try:
        blanks = (
            ("2026112905050801", "2026-11-29", "NULL区分", None),
            ("2026112805050801", "2026-11-28", "空区分", ""),
            ("2026112705050801", "2026-11-27", "空白区分", "   "),
        )
        conn.executemany(
            "INSERT INTO runs (ketto_toroku_bango, race_code, race_date, race_name, data_kubun) "
            "VALUES (?, ?, ?, ?, ?)",
            [(H_MANY, code, raced, name, kubun) for code, raced, name, kubun in blanks],
        )
        conn.commit()
    finally:
        conn.close()
    reader = open_snapshot(path)
    try:
        blank_runs = reader.runs([H_MANY], before=date(2026, 12, 7))[H_MANY]
        blank_names = {row["race_name"] for row in blank_runs}
        assert len(blank_runs) == 20
        assert "NEW" in blank_names
        assert "NULL区分" not in blank_names
        assert "空区分" not in blank_names
        assert "空白区分" not in blank_names
    finally:
        reader.close()

    monkeypatch.setenv("HRP_DATALAB_SNAPSHOT", str(path))
    monkeypatch.delenv("HRP_STATE_DIR", raising=False)
    assert resolve_snapshot_path(None) == path
    assert resolve_snapshot_path(tmp_path / "explicit.sqlite") == tmp_path / "explicit.sqlite"
    monkeypatch.delenv("HRP_DATALAB_SNAPSHOT")
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    assert resolve_snapshot_path(None) == tmp_path / "state" / "datalab" / "snapshot.sqlite"


def test_snapshot_rejects_bad_files(tmp_path: Path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(DatalabUnavailable) as not_found:
        open_snapshot(missing)
    assert not_found.value.reason == "not_found"

    garbage = tmp_path / "garbage.sqlite"
    garbage.write_bytes(b"this is not a database")
    with pytest.raises(DatalabUnavailable) as unreadable:
        open_snapshot(garbage)
    assert unreadable.value.reason == "unreadable"

    wrong = tmp_path / "wrong.sqlite"
    build_snapshot(wrong, schema_version="2")
    with pytest.raises(DatalabUnavailable) as version:
        open_snapshot(wrong)
    assert version.value.reason == "schema_mismatch"

    drifted = tmp_path / "drift.sqlite"
    build_snapshot(drifted, db_as_of="2026-12-06")
    with pytest.raises(DatalabUnavailable) as mismatch:
        open_snapshot(drifted)
    assert mismatch.value.reason == "schema_mismatch"

    dropped = tmp_path / "dropped.sqlite"
    build_snapshot(dropped)
    conn = sqlite3.connect(dropped)
    conn.execute("DELETE FROM meta WHERE key = 'etl_mode'")
    conn.commit()
    conn.close()
    with pytest.raises(DatalabUnavailable) as meta:
        open_snapshot(dropped)
    assert meta.value.reason == "schema_mismatch"


def test_post_d_is_idempotent_and_skips_unsettled_rows(tmp_path: Path):
    path = tmp_path / "post.sqlite"
    store = PostDStore(path)
    try:
        assert store.record_settled(settled_result(None), None).recorded is False
        assert store.has_race("202612060711") is False
        assert (
            store.record_settled(settled_result(H_MANY, phase="provisional"), None).recorded
            is False
        )
        assert store.record_settled(settled_result(H_MANY, complete=False), None).recorded is False
        first = store.record_settled(settled_result(H_MANY), None)
        second = store.record_settled(settled_result(H_MANY), None)
        assert first.recorded and second.recorded
        assert store.has_race("202612060711") is True
        rows = store.runs_for(H_MANY, after=CONFIRMED_DAY, before=date(2026, 12, 7))
        assert len(rows) == 1
        assert rows[0]["margin"] == "クビ"
        assert store.runs_for(H_MANY, after=CONFIRMED_DAY, before=ENTRY_DAY) == []
        assert store.runs_for(H_MANY, after=ENTRY_DAY, before=date(2026, 12, 10)) == []
        assert store.accumulated_through() == ENTRY_DAY
    finally:
        store.close()
    count = sqlite3.connect(path).execute("SELECT COUNT(*) FROM settled_runs").fetchone()
    assert count is not None and count[0] == 1


def test_rewrite_drops_horses_missing_from_the_new_result(tmp_path: Path):
    path = tmp_path / "post.sqlite"
    store = PostDStore(path)
    try:
        assert store.record_settled(settled_bundle([H_MANY, H_FEW], tag="FIRST"), None).recorded
        assert store.record_settled(settled_bundle([H_MANY], tag="SECOND"), None).recorded
        kept = store.runs_for(H_MANY, after=CONFIRMED_DAY, before=None)
        dropped = store.runs_for(H_FEW, after=CONFIRMED_DAY, before=None)
        assert len(kept) == 1
        assert kept[0]["margin"] == "SECOND"
        assert dropped == []
        count = store._conn.execute("SELECT COUNT(*) FROM settled_runs").fetchone()
        assert count is not None and count[0] == 1
    finally:
        store.close()


def test_two_processes_record_one_race(tmp_path: Path):
    import multiprocessing

    path = tmp_path / "shared.sqlite"
    PostDStore(path).close()
    context = multiprocessing.get_context("spawn")
    first = context.Process(target=record_worker, args=(str(path), "1000000001", 1))
    second = context.Process(target=record_worker, args=(str(path), "1000000002", 2))
    first.start()
    second.start()
    first.join(30)
    second.join(30)
    assert first.exitcode == 0
    assert second.exitcode == 0
    store = PostDStore(path)
    try:
        assert store.has_race("202612060711") is True
        rows = store._conn.execute(
            "SELECT ketto_toroku_bango FROM settled_runs ORDER BY ketto_toroku_bango"
        ).fetchall()
    finally:
        store.close()
    ids = [row[0] for row in rows]
    assert len(ids) == len(set(ids)) == 1
    assert set(ids) in ({"1000000001"}, {"1000000002"})


def test_two_processes_writing_the_same_horse_keep_one_complete_result(tmp_path: Path):
    import multiprocessing

    path = tmp_path / "shared.sqlite"
    PostDStore(path).close()
    shared = "1000000099"
    context = multiprocessing.get_context("spawn")
    first = context.Process(
        target=record_bundle_worker,
        args=(str(path), [shared, H_MANY], "LEFT"),
    )
    second = context.Process(
        target=record_bundle_worker,
        args=(str(path), [shared, H_FEW], "RIGHT"),
    )
    first.start()
    second.start()
    first.join(30)
    second.join(30)
    assert first.exitcode == 0
    assert second.exitcode == 0
    store = PostDStore(path)
    try:
        rows = store._conn.execute(
            "SELECT ketto_toroku_bango, margin FROM settled_runs ORDER BY ketto_toroku_bango"
        ).fetchall()
    finally:
        store.close()
    assert rows
    margins = {row[1] for row in rows}
    ids = [row[0] for row in rows]
    assert len(ids) == len(set(ids))
    assert margins in ({"LEFT"}, {"RIGHT"})
    if "LEFT" in margins:
        assert set(ids) == {shared, H_MANY}
    else:
        assert set(ids) == {shared, H_FEW}
