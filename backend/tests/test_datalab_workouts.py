"""調教の変換とスナップショット v2。実 DB は開かない。"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from backend.datalab.connection import REQUIRED_COLUMNS, connect_jvdata, probe_jvdata
from backend.datalab.convert import parse_workout_lap, parse_workout_total
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
from backend.datalab.snapshot_schema import SCHEMA_VERSION, SLOP_COLUMNS, WOOD_COLUMNS
from tests.datalab_fixtures import (
    H_ABSENT,
    H_DEBUT,
    H_FEW,
    H_MANY,
    build_jvdata,
    build_snapshot,
    build_snapshot_v2,
)


def test_schema_version_is_v2_and_clock_columns_have_no_total_1f():
    assert SCHEMA_VERSION == "2"
    assert "total_1f" not in SLOP_COLUMNS
    assert "total_1f" not in WOOD_COLUMNS
    assert "lap_1f" in SLOP_COLUMNS
    assert "total_10f" in WOOD_COLUMNS
    assert "lap_time_3furlong" in REQUIRED_COLUMNS["hanro_chokyo"]
    assert "laptime_4furlong" in REQUIRED_COLUMNS["woodchip_chokyo"]
    assert "lap_time_4furlong" not in REQUIRED_COLUMNS["woodchip_chokyo"]


def test_jvdata_fixture_converts_the_sample_clocks(tmp_path: Path):
    path = tmp_path / "jv.db"
    build_jvdata(path)
    assert probe_jvdata(path, allow_path_override=True).status == "ok"
    conn = connect_jvdata(path, allow_path_override=True)
    try:
        slop = conn.execute(
            "SELECT time_gokei_3furlong, lap_time_3furlong, time_gokei_2furlong, "
            "lap_time_2furlong, lap_time_1furlong FROM hanro_chokyo"
        ).fetchone()
        wood = conn.execute(
            "SELECT time_gokei_4furlong, laptime_4furlong, time_gokei_3furlong, "
            "laptime_3furlong, time_gokei_2furlong, laptime_2furlong, laptime_1furlong "
            "FROM woodchip_chokyo"
        ).fetchone()
    finally:
        conn.close()
    assert slop is not None and wood is not None
    assert parse_workout_total(slop[0]) == pytest.approx(
        parse_workout_lap(slop[1]) + parse_workout_lap(slop[3]) + parse_workout_lap(slop[4])
    )
    assert parse_workout_total(wood[0]) == pytest.approx(
        parse_workout_lap(wood[1])
        + parse_workout_lap(wood[3])
        + parse_workout_lap(wood[5])
        + parse_workout_lap(wood[6])
    )


def test_missing_workout_column_is_schema_mismatch(tmp_path: Path):
    path = tmp_path / "broken.db"
    build_jvdata(path, drop=("hanro_chokyo", "lap_time_1furlong"))
    mismatch = probe_jvdata(path, allow_path_override=True)
    assert mismatch.status == "schema_mismatch"
    assert "lap_time_1furlong" in mismatch.missing["hanro_chokyo"]


def test_v1_snapshot_has_no_workouts_and_runs_stay_the_same(tmp_path: Path):
    path = tmp_path / "v1.sqlite"
    build_snapshot(path)
    reader = open_snapshot(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader._conn.execute("CREATE TABLE nope (id INTEGER)")
        runs = reader.runs([H_MANY], before=date(2026, 12, 7))[H_MANY]
        assert len(runs) == 20
        page = reader.workouts([H_MANY], before=date(2026, 12, 7), window_days=35)
        assert page.available is False
        assert page.reason == "snapshot_v1_no_workouts"
        assert page.slop[H_MANY] == []
        assert page.wood[H_MANY] == []
        assert reader.workouts_as_of() == (None, None)
        assert reader.meeting_days() is None
    finally:
        reader.close()


def test_unknown_version_and_incomplete_v2_are_schema_mismatch(tmp_path: Path):
    unknown = tmp_path / "unknown.sqlite"
    build_snapshot(unknown, schema_version="9")
    with pytest.raises(DatalabUnavailable) as version:
        open_snapshot(unknown)
    assert version.value.reason == "schema_mismatch"

    labeled = tmp_path / "labeled.sqlite"
    build_snapshot(labeled, schema_version="2")
    with pytest.raises(DatalabUnavailable) as missing:
        open_snapshot(labeled)
    assert missing.value.reason == "schema_mismatch"
    assert "workouts_slop_as_of" in missing.value.detail


def test_v2_reader_drops_future_deleted_and_empty_clocks(tmp_path: Path):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path)
    reader = open_snapshot(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            reader._conn.execute("INSERT INTO meeting_days (kaisaibi) VALUES ('2026-01-01')")
        assert reader.schema_version == "2"
        assert reader.workouts_as_of() == (date(2026, 11, 20), date(2026, 11, 25))
        assert reader.meeting_days() == [
            date(2026, 11, 30),
            date(2026, 12, 6),
            date(2026, 12, 7),
            date(2026, 12, 27),
        ]
        page = reader.workouts(
            [H_MANY, H_FEW, H_DEBUT, H_ABSENT], before=date(2026, 12, 7), window_days=120
        )
        assert page.available is True
        assert page.reason is None
        slop_days = [row["workout_date"] for row in page.slop[H_MANY]]
        wood_days = [row["workout_date"] for row in page.wood[H_MANY]]
        assert slop_days == [date(2026, 11, 20), date(2026, 11, 18)]
        assert wood_days == [date(2026, 11, 21), date(2026, 11, 20)]
        assert page.slop[H_MANY][0]["total_3f"] == pytest.approx(49.4)
        assert page.wood[H_MANY][0]["total_4f"] == pytest.approx(66.3)
        assert [row["workout_date"] for row in page.slop[H_FEW]] == [date(2026, 11, 10)]
        assert page.wood[H_FEW] == []
        assert page.slop[H_DEBUT] == []
        assert [row["workout_date"] for row in page.wood[H_DEBUT]] == [date(2026, 11, 12)]
        assert page.slop[H_ABSENT] == []
        assert page.wood[H_ABSENT] == []

        tight = reader.workouts([H_MANY], before=date(2026, 11, 21), window_days=2)
        assert [row["workout_date"] for row in tight.slop[H_MANY]] == [date(2026, 11, 20)]
        assert [row["workout_date"] for row in tight.wood[H_MANY]] == [date(2026, 11, 20)]
        on_the_day = reader.workouts([H_MANY], before=date(2026, 11, 20), window_days=30)
        assert date(2026, 11, 20) not in [row["workout_date"] for row in on_the_day.slop[H_MANY]]
    finally:
        reader.close()


def test_empty_as_of_makes_that_side_empty(tmp_path: Path):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path, wood_as_of="")
    reader = open_snapshot(path)
    try:
        assert reader.workouts_as_of() == (date(2026, 11, 20), None)
        page = reader.workouts([H_MANY], before=date(2026, 12, 7), window_days=120)
        assert page.slop[H_MANY]
        assert page.wood[H_MANY] == []
    finally:
        reader.close()
