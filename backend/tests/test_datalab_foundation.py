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
    running_style_name,
    sex_name,
    track_parts,
    weather_name,
)
from backend.datalab.convert import (
    parse_body_weight,
    parse_body_weight_diff,
    parse_last_3f,
    parse_place,
    parse_time,
    parse_time_sa,
    parse_weight_carried,
    parse_win_odds,
    passing_order,
    strip_fullwidth,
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
    assert flags["P5"] is True
    assert flags["P10"] is True
    assert unconfirmed_ids() == [item.id for item in items() if not item.confirmed]
    assert "P2" in unconfirmed_ids()
    assert "P7" in unconfirmed_ids()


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
    assert going_for_surface("障害", "1", "3") is None
    assert going_for_surface("障害", "0", "3") == "重"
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
    assert parse_weight_carried("000") is None
    assert parse_body_weight("480") == 480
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
