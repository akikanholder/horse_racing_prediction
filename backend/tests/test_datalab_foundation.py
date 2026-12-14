"""仮置き、コード変換、ID、標準ライブラリだけの import。"""

from __future__ import annotations

import ast
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from backend.datalab import provisional
from backend.datalab.codes import (
    going_for_surface,
    going_name,
    grade_name,
    ijo_disposition,
    is_active_horse,
    is_confirmed_data_kubun,
    is_deleted_workout_kubun,
    is_valid_workout_kubun,
    running_style_name,
    sex_name,
    tracen_name,
    track_parts,
    weather_name,
    wood_course_name,
    wood_direction_name,
)
from backend.datalab.convert import (
    egress_asns,
    egress_country,
    gap_threshold_days,
    parse_body_weight,
    parse_body_weight_diff,
    parse_chokyo_date,
    parse_chokyo_time,
    parse_last_3f,
    parse_place,
    parse_time,
    parse_time_sa,
    parse_weight_carried,
    parse_win_odds,
    parse_workout_lap,
    parse_workout_total,
    passing_order,
    raw_clocks_all_zero,
    same_day_workouts_kept_together,
    snapshot_workout_window_days,
    strip_fullwidth,
    workout_as_of_uses_fromtime,
    workout_lookback_days,
    workout_sum_is_missing,
)
from backend.datalab.ids import (
    netkeiba_id_from_race_code,
    normalize_registration,
    parse_race_code,
    project_id_from_race_code,
    race_code_from_netkeiba,
    race_code_from_project,
)
from backend.datalab.provisional import items, render_markdown, unconfirmed_ids

ROOT = Path(__file__).resolve().parents[1]
STDLIB_FILES = (
    "provisional.py",
    "codes.py",
    "convert.py",
    "connection.py",
    "snapshot_schema.py",
)
ALLOWED = {
    "backend.datalab.provisional",
    "backend.datalab.codes",
    "backend.datalab.convert",
    "backend.datalab.connection",
    "backend.datalab.snapshot_schema",
}
SAMPLE = "1993060505030501"


def test_provisional_listing_matches_the_registry():
    text = render_markdown()
    for item in items():
        assert f"| {item.id} |" in text
        assert ("yes" if item.confirmed else "no") in text
    completed = subprocess.run(
        [sys.executable, "-m", "backend.datalab.provisional"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stdout.strip() == text


def test_confirmed_flags_follow_s0():
    flags = {item.id: item.confirmed for item in items()}
    assert flags["P1"] is True
    assert flags["P2"] is True
    assert flags["P5"] is True
    assert flags["P7"] is True
    assert flags["P10"] is True
    assert flags["P14"] is True
    assert flags["P15"] is True
    assert flags["P17"] is True
    assert flags["P19"] is True
    for item_id in ("P8", "P16", "P18", "P20", "P21", "P22"):
        assert flags[item_id] is False
    assert unconfirmed_ids() == [item.id for item in items() if not item.confirmed]
    assert "P8" in unconfirmed_ids()
    assert "P16" in unconfirmed_ids()


def test_lookup_values_are_not_hardcoded_outside_provisional():
    banned = ("稍重", "追込", "MSST", "Jpn1")
    package = ROOT / "src" / "datalab"
    for name in (
        "codes.py",
        "convert.py",
        "connection.py",
        "snapshot_schema.py",
        "snapshot.py",
        "horse_repo.py",
        "ids.py",
    ):
        text = (package / name).read_text(encoding="utf-8")
        for word in banned:
            assert word not in text, name
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"backend.datalab"' in pyproject


def test_stdlib_modules_do_not_import_the_rest_of_the_app():
    package = ROOT / "src" / "datalab"
    for name in STDLIB_FILES:
        tree = ast.parse((package / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [] if node.module is None else [node.module]
            else:
                continue
            for module in modules:
                if module in ALLOWED or module.split(".")[0] in sys.stdlib_module_names:
                    continue
                raise AssertionError(f"{name} imports {module}")


def test_track_going_and_unknown_codes_stay_empty():
    assert track_parts("23") == ("ダート", "左")
    assert track_parts("11") == ("芝", "左")
    assert track_parts("17") == ("芝", "右")
    assert track_parts("10") == ("芝", "直線")
    assert track_parts("52") == ("障害", None)
    assert track_parts("99") == (None, None)
    assert track_parts(None) == (None, None)
    assert going_name("1") == "良"
    assert going_name("3") == "重"
    assert going_name("0") is None
    assert going_name("9") is None
    assert going_for_surface("ダート", "1", "4") == "不良"
    assert going_for_surface("芝", "2", "1") == "稍重"
    assert going_for_surface("障害", "1", "3") == "良"
    assert going_for_surface("障害", "0", "3") is None
    assert weather_name("1") == "晴"
    assert weather_name("8") is None
    assert sex_name("2") == "牝"
    assert sex_name("9") is None
    assert ijo_disposition("0") == "count"
    assert ijo_disposition("1") == "skip"
    assert ijo_disposition("2") == "skip"
    assert ijo_disposition("4") == "unplaced"
    assert ijo_disposition("9") is None
    assert grade_name("A") == "G1"
    assert grade_name("F") == "Jpn1"
    assert grade_name("Z") is None
    assert running_style_name("4") == "追込"
    assert running_style_name("0") is None


def test_swapping_a_provisional_value_changes_the_result(monkeypatch):
    monkeypatch.setitem(provisional._OVERRIDES, "P6", {"23": {"surface": "芝", "direction": "右"}})
    assert track_parts("23") == ("芝", "右")
    monkeypatch.setitem(provisional._OVERRIDES, "P2", {"divisor": 100, "unset_if_all_zero": True})
    assert parse_win_odds("2303") == pytest.approx(23.03)


def test_numeric_parsers_and_fullwidth_text():
    assert parse_win_odds("2303") == pytest.approx(230.3)
    assert parse_win_odds("0156") == pytest.approx(15.6)
    assert parse_win_odds("0011") == pytest.approx(1.1)
    assert parse_win_odds("9999") == pytest.approx(999.9)
    assert parse_win_odds("0010") is None
    assert parse_win_odds("0000") is None
    assert parse_win_odds("") is None
    assert parse_win_odds("abcd") is None
    assert parse_time("1543") == ("1:54.3", pytest.approx(114.3))
    assert parse_time("0000") is None
    assert parse_time("9999") is None
    assert parse_last_3f("334") == pytest.approx(33.4)
    assert parse_last_3f("000") is None
    assert parse_time_sa("012") == "1.2"
    assert parse_time_sa("-012") == "-1.2"
    assert parse_time_sa("000") == "0.0"
    assert parse_weight_carried("530") == pytest.approx(53.0)
    assert parse_weight_carried("580") == pytest.approx(58.0)
    assert parse_weight_carried("490") == pytest.approx(49.0)
    assert parse_weight_carried("650") == pytest.approx(65.0)
    assert parse_weight_carried("489") is None
    assert parse_weight_carried("000") is None
    assert parse_body_weight("480") == 480
    assert parse_body_weight("342") == 342
    assert parse_body_weight("998") == 998
    assert parse_body_weight("999") is None
    assert parse_body_weight("341") is None
    assert parse_body_weight("") is None
    assert parse_body_weight("000") is None
    assert parse_body_weight_diff("+", "4") == 4
    assert parse_body_weight_diff("-", "2") == -2
    assert parse_body_weight_diff("?", "4") is None
    assert parse_body_weight_diff("+", "0") == 0
    assert strip_fullwidth("テスト\u3000ホース") == "テストホース"
    assert passing_order("03", "03", "02", "02") == "3-3-2-2"
    assert passing_order("03", "", "00", "02") == "3-2"
    assert passing_order("3", "x") is None
    assert passing_order("", None, "00") is None
    assert parse_place("01") == 1
    assert parse_place("12") == 12
    assert parse_place("00") is None
    assert parse_place("") is None
    assert parse_place(None) is None
    assert parse_place("  ") is None


def test_confirmed_kubun_and_active_horses():
    assert is_confirmed_data_kubun("7") is True
    assert is_confirmed_data_kubun("07") is True
    assert is_confirmed_data_kubun("2") is False
    assert is_confirmed_data_kubun("A") is False
    assert is_confirmed_data_kubun(None) is False
    as_of = date(2026, 11, 30)
    assert is_active_horse("0", last_run=None, as_of=as_of) is True
    assert is_active_horse("1", last_run=None, as_of=as_of) is False
    assert is_active_horse("1", last_run=date(2025, 1, 1), as_of=as_of) is True
    assert is_active_horse("1", last_run=date(2020, 1, 1), as_of=as_of) is False


def test_workout_clocks_match_the_schema_samples_and_follow_provisional(monkeypatch):
    assert parse_workout_total("0494") == pytest.approx(49.4)
    assert parse_workout_lap("158") == pytest.approx(15.8)
    assert parse_workout_lap("170") == pytest.approx(17.0)
    assert parse_workout_lap("166") == pytest.approx(16.6)
    assert parse_workout_total("0336") == pytest.approx(33.6)
    assert parse_workout_total("0494") == pytest.approx(
        parse_workout_lap("158") + parse_workout_lap("170") + parse_workout_lap("166")
    )
    assert parse_workout_total("0336") == pytest.approx(
        parse_workout_lap("170") + parse_workout_lap("166")
    )
    assert parse_workout_total("0663") == pytest.approx(66.3)
    assert parse_workout_lap("183") == pytest.approx(18.3)
    assert parse_workout_total("0480") == pytest.approx(48.0)
    assert parse_workout_lap("162") == pytest.approx(16.2)
    assert parse_workout_total("0318") == pytest.approx(31.8)
    assert parse_workout_lap("158") == pytest.approx(15.8)
    assert parse_workout_lap("160") == pytest.approx(16.0)
    assert parse_workout_total("0663") == pytest.approx(
        parse_workout_lap("183")
        + parse_workout_lap("162")
        + parse_workout_lap("158")
        + parse_workout_lap("160")
    )
    assert parse_workout_total("0000") is None
    assert parse_workout_total("") is None
    assert parse_workout_total(None) is None
    assert parse_workout_total("494") is None
    assert parse_workout_lap("000") is None
    assert parse_workout_lap("15") is None
    assert workout_sum_is_missing(49.4, [15.8, 17.0, 16.6]) is False
    assert workout_sum_is_missing(49.4, [15.8, 17.0]) is True
    assert workout_sum_is_missing(49.4, [49.2]) is True
    assert workout_sum_is_missing(49.4, [49.3]) is False
    assert raw_clocks_all_zero(["0000", "000", ""]) is True
    assert raw_clocks_all_zero(["0494", "000"]) is False
    assert raw_clocks_all_zero(["", None]) is False
    assert parse_chokyo_date("20261120") == "2026-11-20"
    assert parse_chokyo_date("20261340") is None
    assert parse_chokyo_time("0830") == "08:30"
    assert parse_chokyo_time("2460") is None
    assert tracen_name("0") == "美浦"
    assert tracen_name("1") == "栗東"
    assert tracen_name("9") is None
    assert wood_course_name("3") == "Dコース"
    assert wood_course_name("9") is None
    assert wood_direction_name("0") == "右"
    assert wood_direction_name("1") == "左"
    assert wood_direction_name("2") is None
    assert is_valid_workout_kubun("1") is True
    assert is_valid_workout_kubun("0") is False
    assert is_valid_workout_kubun(None) is False
    assert is_valid_workout_kubun("   ") is False
    assert is_deleted_workout_kubun("0") is True
    assert is_deleted_workout_kubun("1") is False
    assert snapshot_workout_window_days() == 120
    assert workout_as_of_uses_fromtime() is False
    assert same_day_workouts_kept_together() is True
    assert workout_lookback_days() == 35
    assert gap_threshold_days() == 0
    assert egress_asns() == [4713]
    assert egress_country() == "JP"

    monkeypatch.setitem(
        provisional._OVERRIDES,
        "P14",
        {
            "lap_digits": 3,
            "lap_divisor": 100,
            "total_digits": 4,
            "total_divisor": 100,
            "unset_if_all_zero": False,
        },
    )
    assert parse_workout_total("0494") == pytest.approx(4.94)
    assert parse_workout_total("0000") == pytest.approx(0.0)
    assert raw_clocks_all_zero(["0000"]) is False
    monkeypatch.setitem(provisional._OVERRIDES, "P15", {"0": "栗東"})
    assert tracen_name("0") == "栗東"
    monkeypatch.setitem(provisional._OVERRIDES, "P17", {"deleted": ["1"], "valid": ["9"]})
    assert is_valid_workout_kubun("1") is False
    assert is_valid_workout_kubun("9") is True
    monkeypatch.setitem(
        provisional._OVERRIDES,
        "P18",
        {"per_horse_cap": None, "workouts_window_days": 30},
    )
    assert snapshot_workout_window_days() == 30
    monkeypatch.setitem(
        provisional._OVERRIDES,
        "P19",
        {"as_of": "max_valid_chokyo_nengappi", "use_fromtime": True},
    )
    assert workout_as_of_uses_fromtime() is True
    monkeypatch.setitem(provisional._OVERRIDES, "P20", {"same_horse_same_day": "drop_one"})
    assert same_day_workouts_kept_together() is False
    monkeypatch.setitem(
        provisional._OVERRIDES,
        "P21",
        {"gap_if_more_than_days": 2, "lookback_days": 14},
    )
    assert workout_lookback_days() == 14
    assert gap_threshold_days() == 2
    monkeypatch.setitem(provisional._OVERRIDES, "P22", {"asns": [999], "country": "US"})
    assert egress_asns() == [999]
    assert egress_country() == "US"


def test_race_code_round_trip_needs_kai_and_day():
    parts = parse_race_code(SAMPLE)
    assert parts is not None
    assert parts["race_date"] == date(1993, 6, 5)
    assert parts["venue_code"] == "05"
    assert parts["venue"] == "東京"
    assert parts["kai"] == 3
    assert parts["nichime"] == 5
    assert parts["race_no"] == 1
    assert netkeiba_id_from_race_code(SAMPLE) == "199305030501"
    assert project_id_from_race_code(SAMPLE) == "199306050501"
    assert race_code_from_netkeiba("199305030501", None) is None
    assert race_code_from_netkeiba("199305030501", date(1993, 6, 5)) == SAMPLE
    assert race_code_from_project("199306050501") is None
    assert parse_race_code("1993060505030501extra") is None
    assert parse_race_code("1993130505030501") is None
    assert normalize_registration("2019104308") == "2019104308"
    assert normalize_registration(" 123 ") == "0000000123"
    assert normalize_registration("１２３") is None
    assert normalize_registration("abc") is None
    assert normalize_registration(None) is None
