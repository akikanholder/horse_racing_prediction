"""調教の変換とスナップショット v2。実 DB は開かない。"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from backend.datalab import provisional
from backend.datalab.connection import REQUIRED_COLUMNS, connect_jvdata, probe_jvdata
from backend.datalab.convert import parse_workout_lap, parse_workout_total, workout_sum_is_missing
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
from backend.datalab.snapshot_schema import SCHEMA_VERSION, SLOP_COLUMNS, WOOD_COLUMNS
from backend.datalab.workouts import _from_row, assemble_horse_training, workout_coverage
from backend.models.training import Workout, gap_warning
from backend.utils.host_policy import HostCooldown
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


def _net(day: date, course: str, clock: str = "52.0") -> Workout:
    return Workout(date=day, course=course, distance="4F", time=clock, source="netkeiba")


def test_coverage_is_the_earlier_as_of_and_stops_at_the_day_before(tmp_path: Path):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path, slop_as_of="2026-11-20", wood_as_of="2026-11-20")
    reader = open_snapshot(path)
    try:
        exact = workout_coverage(date(2026, 11, 21), reader)
        assert exact.state == "covered"
        assert exact.through == date(2026, 11, 20)
        assert exact.gap_from is None
        one = workout_coverage(date(2026, 11, 22), reader)
        assert one.state == "gap"
        assert one.gap_from == date(2026, 11, 21)
        assert one.gap_to == date(2026, 11, 21)
    finally:
        reader.close()

    mixed = tmp_path / "mixed.sqlite"
    build_snapshot_v2(mixed)
    reader = open_snapshot(mixed)
    try:
        decision = workout_coverage(date(2026, 12, 7), reader)
        assert decision.state == "gap"
        assert decision.through == date(2026, 11, 20)
        assert decision.gap_from == date(2026, 11, 21)
        assert decision.gap_to == date(2026, 12, 6)
    finally:
        reader.close()

    empty = tmp_path / "empty-side.sqlite"
    build_snapshot_v2(empty, wood_as_of="")
    reader = open_snapshot(empty)
    try:
        missing = workout_coverage(date(2026, 12, 7), reader)
        assert missing.state == "gap"
        assert missing.through is None
    finally:
        reader.close()

    v1 = tmp_path / "v1.sqlite"
    build_snapshot(v1)
    reader = open_snapshot(v1)
    try:
        blocked = workout_coverage(date(2026, 12, 7), reader)
        assert blocked.state == "unavailable"
        assert blocked.reason == "snapshot_v1_no_workouts"
    finally:
        reader.close()
    assert workout_coverage(date(2026, 12, 7), None).state == "unavailable"


def test_coverage_follows_the_gap_threshold(tmp_path: Path, monkeypatch):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path)
    reader = open_snapshot(path)
    try:
        assert workout_coverage(date(2026, 12, 7), reader).state == "gap"
        monkeypatch.setitem(
            provisional._OVERRIDES,
            "P21",
            {"gap_if_more_than_days": 1000, "lookback_days": 35},
        )
        assert workout_coverage(date(2026, 12, 7), reader).state == "covered"
    finally:
        reader.close()


def test_assembly_keeps_db_times_and_a_gap_warning(tmp_path: Path, monkeypatch):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path)
    reader = open_snapshot(path)
    try:
        training = assemble_horse_training(
            target_date=date(2026, 12, 7),
            reader=reader,
            ketto=H_MANY,
            netkeiba_workouts=[
                _net(date(2026, 11, 20), "美浦 坂路", "99.9"),
                _net(date(2026, 12, 5), "美浦 坂路", "51.2"),
            ],
            netkeiba_status="ok",
        )
        assert training.source == "datalab+netkeiba"
        assert training.data_sufficiency == "sufficient"
        assert training.warning == gap_warning(date(2026, 11, 20))
        assert training.coverage is not None
        assert training.coverage.netkeiba == "ok"
        assert training.coverage.datalab_through == date(2026, 11, 20)
        courses = [(row.date, row.course, row.time, row.source) for row in training.workouts]
        assert (date(2026, 11, 20), "美浦 坂路", "49.4", "datalab_slop") in courses
        assert (date(2026, 11, 20), "美浦 坂路", "99.9", "netkeiba") not in courses
        assert (date(2026, 12, 5), "美浦 坂路", "51.2", "netkeiba") in courses
        assert (date(2026, 11, 20), "美浦 ウッド", "66.3", "datalab_wood") in courses
        db_row = next(row for row in training.workouts if row.source == "datalab_slop")
        assert db_row.distance == "3F"
        assert db_row.comment is None
        assert db_row.rider is None
        assert db_row.gait is None
        assert db_row.partner_note is None
        assert db_row.final_workout is None
        assert {split.label for split in db_row.splits} >= {"3F", "2F", "1F"}
        assert "datalab_slop" in training.sources
        assert "datalab_wood" in training.sources

        monkeypatch.setitem(provisional._OVERRIDES, "P20", {"same_horse_same_day": "drop_one"})
        dropped = assemble_horse_training(
            target_date=date(2026, 12, 7),
            reader=reader,
            ketto=H_MANY,
            netkeiba_status="not_collected",
        )
        wood_on_slop_day = [
            row
            for row in dropped.workouts
            if row.source == "datalab_wood" and row.date == date(2026, 11, 20)
        ]
        assert wood_on_slop_day == []
        assert any(
            row.source == "datalab_wood" and row.date == date(2026, 11, 21)
            for row in dropped.workouts
        )
    finally:
        reader.close()


def test_netkeiba_only_when_the_snapshot_has_no_workouts(tmp_path: Path):
    path = tmp_path / "v1.sqlite"
    build_snapshot(path)
    reader = open_snapshot(path)
    try:
        training = assemble_horse_training(
            target_date=date(2026, 12, 7),
            reader=reader,
            ketto=H_MANY,
            netkeiba_workouts=[
                _net(date(2026, 12, 4), "美浦 坂路"),
                _net(date(2026, 12, 5), "栗東 ウッド", "48.0"),
            ],
            netkeiba_status="ok",
        )
        assert training.source == "netkeiba"
        assert training.data_sufficiency == "sufficient"
        assert training.coverage is not None
        assert training.coverage.netkeiba == "ok"
        assert training.workouts
        assert all(row.comment is None for row in training.workouts)
    finally:
        reader.close()


def test_covered_snapshot_does_not_ask_netkeiba(tmp_path: Path):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path, slop_as_of="2026-11-20", wood_as_of="2026-11-20")
    reader = open_snapshot(path)
    try:
        training = assemble_horse_training(
            target_date=date(2026, 11, 21),
            reader=reader,
            ketto=H_MANY,
            netkeiba_workouts=[_net(date(2026, 11, 19), "美浦 坂路")],
            netkeiba_status="ok",
        )
        assert training.source == "datalab"
        assert training.warning is None
        assert training.coverage is not None
        assert training.coverage.netkeiba == "not_needed"
        assert all(row.source != "netkeiba" for row in training.workouts)
    finally:
        reader.close()


def test_assembly_reraises_a_gate_exception(tmp_path: Path, monkeypatch):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path)
    reader = open_snapshot(path)

    def _boom(*_args, **_kwargs):
        raise HostCooldown("jra", 3.0)

    monkeypatch.setattr(reader, "workouts", _boom)
    try:
        with pytest.raises(HostCooldown):
            assemble_horse_training(target_date=date(2026, 12, 7), reader=reader, ketto=H_MANY)
    finally:
        reader.close()


def test_mismatched_workout_sum_is_missing_in_assembly(tmp_path: Path):
    path = tmp_path / "v2.sqlite"
    build_snapshot_v2(path)
    reader = open_snapshot(path)
    try:
        page = reader.workouts([H_MANY], before=date(2026, 12, 7), window_days=120)
        mismatched = next(
            row for row in page.slop[H_MANY] if row["workout_date"] == date(2026, 11, 18)
        )
        assert mismatched["total_3f"] == pytest.approx(50.0)
        assert workout_sum_is_missing(
            float(mismatched["total_3f"]),
            [float(mismatched["lap_3f"]), float(mismatched["lap_2f"]), float(mismatched["lap_1f"])],
        )
        training = assemble_horse_training(
            target_date=date(2026, 12, 7),
            reader=reader,
            ketto=H_MANY,
            netkeiba_status="not_collected",
        )
        clocks = {(row.date, row.course): (row.distance, row.time) for row in training.workouts}
        assert clocks[(date(2026, 11, 20), "美浦 坂路")] == ("3F", "49.4")
        assert clocks[(date(2026, 11, 18), "美浦 坂路")] == ("2F", "33.6")
        raw = assemble_horse_training(
            target_date=date(2026, 12, 7),
            reader=reader,
            ketto=H_FEW,
            netkeiba_status="not_collected",
        )
        assert any(row.time == "49.4" and row.source == "datalab_slop" for row in raw.workouts)
    finally:
        reader.close()


def test_raw_workout_clocks_use_the_shared_parsers():
    built = _from_row(
        {
            "workout_date": date(2026, 11, 20),
            "tracen": "美浦",
            "total_4f": None,
            "lap_4f": None,
            "total_3f": "0494",
            "lap_3f": "158",
            "total_2f": "0336",
            "lap_2f": "170",
            "lap_1f": "166",
        },
        "datalab_slop",
        "坂路",
        (4, 3, 2, 1),
    )
    assert built is not None
    assert built.time == "49.4"
    assert built.distance == "3F"
    mismatch = _from_row(
        {
            "workout_date": date(2026, 11, 18),
            "tracen": "美浦",
            "total_3f": "0500",
            "lap_3f": "158",
            "total_2f": "0336",
            "lap_2f": "170",
            "lap_1f": "166",
        },
        "datalab_slop",
        "坂路",
        (4, 3, 2, 1),
    )
    assert mismatch is not None
    assert mismatch.distance == "2F"
    assert mismatch.time == "33.6"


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
