"""Pedigree, running style, and track bias. Missing data stays null."""

import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from backend.cli import _print_pedigree, _print_running_style, _print_track_bias
from backend.models.horse import (
    PEDIGREE_ABSENT,
    Horse,
    HorsePerformance,
)
from backend.models.race import (
    TRACK_BIAS_NOT_LOADED,
    TRACK_BIAS_UNAVAILABLE,
    Race,
    RaceCard,
)
from backend.models.running_style import (
    STYLE_FIELD_SIZE_UNAVAILABLE,
    STYLE_PASSING_UNAVAILABLE,
    STYLE_SAMPLE_TOO_SMALL,
    STYLE_TIE,
    classify_early_call,
    derive_running_style,
)

FIXTURES = Path(__file__).parent / "fixtures"
HORSE_ID = "2019105283"
FETCHED_AT = datetime(2026, 9, 28, 9, 0, 0)


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class _Pages:
    def __init__(self, profile: str | Exception, result: str | Exception, ped: str | Exception):
        self.profile = profile
        self.result = result
        self.ped = ped
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.calls.append((url, headers or {}))
        if "/horse/ped/" in url:
            return self._unwrap(self.ped)
        if "/horse/result/" in url:
            return self._unwrap(self.result)
        if "/horse/" in url:
            return self._unwrap(self.profile)
        raise AssertionError(url)

    def close(self) -> None:
        return None

    @staticmethod
    def _unwrap(page: str | Exception) -> str:
        if isinstance(page, Exception):
            raise page
        return page




def _run(
    passing: str | None,
    entry: int | None,
    distance: int | None,
    surface: str | None = "芝",
    **overrides,
) -> HorsePerformance:
    values = {
        "race_date": date(2024, 1, 1),
        "race_name": "未勝利",
        "venue": "東京",
        "passing_order": passing,
        "entry_count": entry,
        "distance": distance,
        "track_type": surface,
    }
    values.update(overrides)
    return HorsePerformance(**values)


def _repeat(run: HorsePerformance, count: int) -> list[HorsePerformance]:
    return [run.model_copy() for _ in range(count)]






















@pytest.mark.parametrize(
    ("position", "field_size", "expected"),
    [
        (1, 14, "逃げ"),
        (1, 1, "逃げ"),
        (2, 14, "先行"),
        (5, 14, "先行"),
        (6, 14, "差し"),
        (10, 14, "差し"),
        (11, 14, "追込"),
        (13, 14, "追込"),
        (11, 13, "追込"),
        (2, 5, "先行"),
        (3, 5, "差し"),
        (5, 5, "追込"),
        (2, 2, "差し"),
        (2, 3, "差し"),
        (3, 3, "追込"),
        (8, 18, "差し"),
        (13, 18, "追込"),
        (5, 4, None),
        (0, 10, None),
        (1, 0, None),
    ],
)
def test_early_call_thirds(position, field_size, expected):
    assert classify_early_call(position, field_size) == expected


def test_running_style_ignores_odds_popularity_and_race_name():
    front = _repeat(
        _run("1-1-1-1", 16, 1200, race_name="逃げ馬ステークス", odds=1.2, popularity=1), 5
    )
    closer = _repeat(
        _run("13-12-12-7", 14, 2400, race_name="逃げ馬ステークス", odds=99.9, popularity=14),
        5,
    )
    front_style = derive_running_style(front)
    closer_style = derive_running_style(closer)
    assert front_style.label == "逃げ"
    assert front_style.data_sufficiency == "sufficient"
    assert front_style.confidence == 1.0
    assert front_style.short_distance_front_runs == 5
    assert front_style.short_distance_front_under_specified is False
    assert closer_style.label == "追込"
    assert closer_style.basis == "passing_order_first_call"
    renamed = derive_running_style(
        _repeat(_run("1-1-1-1", 16, 1200, race_name="追込特別", odds=80.0, popularity=12), 5)
    )
    assert renamed.label == front_style.label
    assert renamed.counts == front_style.counts


def test_short_front_flag_does_not_clear_a_closer_label():
    runs = _repeat(_run("8-8-7", 14, 2000), 4)
    runs.append(_run("1-1", 14, 1200, "ダート"))
    style = derive_running_style(runs)
    assert style.label == "差し"
    assert style.sample_size == 5
    assert style.confidence == 0.8
    assert style.data_sufficiency == "sufficient"
    assert style.short_distance_runs == 1
    assert style.short_distance_front_runs == 1
    assert style.short_distance_front_under_specified is True
    assert style.warning is None


def test_one_or_two_runs_do_not_publish_a_label():
    style = derive_running_style(_repeat(_run("1-1", 12, 1200), 2))
    assert style.label is None
    assert style.counts["逃げ"] == 2
    assert style.sample_size == 2
    assert style.confidence is None
    assert style.data_sufficiency == "insufficient"
    assert style.warning == STYLE_SAMPLE_TOO_SMALL
    assert style.short_distance_front_under_specified is True


def test_tie_stays_null():
    runs = _repeat(_run("1-1", 16, 1800), 3) + _repeat(_run("12-12", 16, 1800), 3)
    style = derive_running_style(runs)
    assert style.label is None
    assert style.counts["逃げ"] == 3
    assert style.counts["追込"] == 3
    assert style.warning == STYLE_TIE
    assert style.data_sufficiency == "thin"
    assert style.confidence is None


def test_missing_passing_order_and_field_size_stay_unlabeled():
    empty = derive_running_style(
        [_run(None, 16, 1600), _run("**", 16, 1600), _run("13-12-x", 16, 1600)]
    )
    assert empty.label is None
    assert empty.sample_size == 0
    assert empty.warning == STYLE_PASSING_UNAVAILABLE
    assert empty.basis is None
    assert empty.counts == {"逃げ": 0, "先行": 0, "差し": 0, "追込": 0}

    no_field = derive_running_style([_run("4-4-4", None, 1600), _run("1", 0, 1400)])
    assert no_field.label is None
    assert no_field.warning == STYLE_FIELD_SIZE_UNAVAILABLE
    assert no_field.sample_size == 0


def test_obstacle_and_distance_edges_are_not_short_front():
    jumps = derive_running_style(_repeat(_run("1-1", 10, 1200, "障害"), 3))
    assert jumps.label == "逃げ"
    assert jumps.short_distance_runs == 0
    assert jumps.short_distance_front_runs == 0
    assert jumps.short_distance_front_under_specified is False

    mile = derive_running_style(_repeat(_run("1-1", 16, 1401), 3))
    assert mile.short_distance_front_runs == 0
    sprint = derive_running_style(_repeat(_run("2-2", 14, 1400), 3))
    assert sprint.label == "先行"
    assert sprint.short_distance_front_runs == 3
    assert sprint.data_sufficiency == "thin"
    unknown_distance = derive_running_style(_repeat(_run("1-1", 12, None), 3))
    assert unknown_distance.label == "逃げ"
    assert unknown_distance.short_distance_front_runs == 0


def test_three_runs_are_thin_and_five_clear_runs_are_sufficient():
    thin = derive_running_style(_repeat(_run("3-3", 14, 2000), 3))
    assert thin.label == "先行"
    assert thin.confidence == 1.0
    assert thin.data_sufficiency == "thin"
    mixed = derive_running_style(
        _repeat(_run("3-3", 14, 2000), 3) + _repeat(_run("12-12", 14, 2000), 2)
    )
    assert mixed.label == "先行"
    assert mixed.sample_size == 5
    assert mixed.confidence == 0.6
    assert mixed.data_sufficiency == "sufficient"


def test_horse_text_view_prints_nulls_and_warnings(capsys):
    horse = Horse(
        horse_id="1",
        horse_name="無名",
        sex="牡",
        fetched_at=FETCHED_AT,
        performances=[_run(None, 10, 1600, race_name="逃げ特別")],
    )
    assert horse.pedigree is not None
    assert horse.pedigree.warning == PEDIGREE_ABSENT
    assert horse.running_style is not None
    assert horse.running_style.label is None
    assert horse.running_style.warning == STYLE_PASSING_UNAVAILABLE
    _print_pedigree(horse)
    _print_running_style(horse.running_style)
    _print_track_bias(horse.track_bias)
    out = capsys.readouterr().out
    assert "父 不明" in out
    assert PEDIGREE_ABSENT in out
    assert "脚質: 不明" in out
    assert STYLE_PASSING_UNAVAILABLE in out
    assert TRACK_BIAS_UNAVAILABLE in out
    assert "逃げ特別" not in out


def test_race_card_copies_conditions_and_leaves_bias_null():
    card = RaceCard(
        race=Race(
            race_id="202609280605",
            race_name="短距離S",
            race_number=5,
            race_date=date(2026, 9, 28),
            venue="中山",
            distance=1200,
            track_type="ダート",
            track_condition="稍重",
        ),
        entries=[],
    )
    bias = card.race.track_bias
    assert bias is not None
    assert bias.venue == "中山"
    assert bias.surface == "ダート"
    assert bias.distance == 1200
    assert bias.going == "稍重"
    assert bias.inside_outside is None
    assert bias.pace_bias is None
    assert bias.source is None
    assert bias.data_sufficiency == "unavailable"
    assert bias.warning == TRACK_BIAS_NOT_LOADED

    blank = RaceCard(
        race=Race(
            race_id="x",
            race_name="不明",
            race_number=1,
            race_date=date(2026, 9, 28),
            venue="不明",
            distance=0,
            track_type="不明",
            track_condition="稍",
        ),
        entries=[],
    )
    assert blank.race.track_bias is not None
    assert blank.race.track_bias.venue is None
    assert blank.race.track_bias.surface is None
    assert blank.race.track_bias.distance is None
    assert blank.race.track_bias.going is None
    assert blank.race.track_bias.warning == TRACK_BIAS_NOT_LOADED
    assert blank.race.track_bias.data_sufficiency == "unavailable"


def test_schedule_race_does_not_invent_track_bias():
    race = Race(
        race_id="202609280611",
        race_name="未定",
        race_number=11,
        race_date=date(2026, 9, 28),
        venue="東京",
        distance=1600,
        track_type="芝",
    )
    assert race.track_bias is None




def test_cli_help_documents_pedigree_style_and_bias():
    horse_help = subprocess.run(
        [sys.executable, "-m", "backend.cli", "horse", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "血統" in horse_help.stdout
    assert "脚質" in horse_help.stdout
    assert "調教" in horse_help.stdout
    assert "accessD/JRADB" in horse_help.stdout
    card_help = subprocess.run(
        [sys.executable, "-m", "backend.cli", "card", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "track_bias" in card_help.stdout
    assert "accessD/JRADB" in card_help.stdout


