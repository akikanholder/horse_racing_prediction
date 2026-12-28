"""調教をスナップショットの行から組む。評価ルールには触れない。

DB はタイムだけを持つ。コメント、脚色、併せ馬、本追切は作らない。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from backend.datalab.convert import (
    gap_threshold_days,
    parse_workout_lap,
    parse_workout_total,
    same_day_workouts_kept_together,
    workout_sum_is_missing,
)
from backend.datalab.snapshot import DatalabReader, WorkoutRead
from backend.models.training import (
    Training,
    TrainingCoverage,
    TrainingSplit,
    Workout,
    build_training,
    gap_warning,
)

_SLOP = "坂路"
_WOOD = "ウッド"
_SLOP_FURLONGS = (4, 3, 2, 1)
_WOOD_FURLONGS = (10, 9, 8, 7, 6, 5, 4, 3, 2, 1)


@dataclass(frozen=True)
class CoverageDecision:
    """``covered`` / ``gap`` / ``unavailable``。"""

    state: str
    through: date | None
    gap_from: date | None
    gap_to: date | None
    reason: str | None = None


def workout_coverage(target_date: date, reader: DatalabReader | None) -> CoverageDecision:
    """対象日 D の調教を、DB がどこまで賄うか。

    ``through`` は坂路とウッドの as_of の早い方。どちらかが無ければ、その側は空で
    ``through`` は決まらない。``(through, D-1]`` の日数が 0 なら ``covered``。
    """
    if reader is None or reader.schema_version != "2":
        reason = "snapshot_v1_no_workouts" if reader is not None else "not_found"
        return CoverageDecision("unavailable", None, None, None, reason)
    slop_as_of, wood_as_of = reader.workouts_as_of()
    gap_to = target_date - timedelta(days=1)
    if slop_as_of is None or wood_as_of is None:
        return CoverageDecision("gap", None, None, gap_to, "workout_as_of_missing")
    through = min(slop_as_of, wood_as_of)
    if gap_to <= through:
        return CoverageDecision("covered", through, None, None, None)
    if (gap_to - through).days > gap_threshold_days():
        return CoverageDecision("gap", through, through + timedelta(days=1), gap_to, None)
    return CoverageDecision("covered", through, None, None, None)


def assemble_horse_training(
    *,
    target_date: date,
    reader: DatalabReader | None,
    ketto: str,
    netkeiba_workouts: list[Workout] | None = None,
    netkeiba_status: str = "not_collected",
) -> Training:
    """1 頭の調教。先の日は混ぜない。同じ日・同じコースは DB を採る。"""
    decision = workout_coverage(target_date, reader)
    db_rows: list[Workout] = []
    if reader is not None and decision.state != "unavailable":
        page = reader.workouts(
            [ketto],
            before=target_date,
            window_days=_lookback(),
        )
        db_rows = _rows_to_workouts(page, ketto)
    net_rows = list(netkeiba_workouts or [])
    if decision.state == "covered":
        net_rows = []
        netkeiba_status = "not_needed"
    kept_net = _drop_netkeiba_duplicates(db_rows, net_rows)
    workouts = _sorted(db_rows + kept_net)
    source = _source_label(db_rows, kept_net)
    warning = (
        gap_warning(decision.through) if decision.state == "gap" and decision.through else None
    )
    if decision.state == "gap" and decision.through is None:
        warning = "datalab_gap: workouts are not in the snapshot"
    built = build_training(
        workouts=workouts,
        summary=None,
        source=source,
        warning=warning,
    )
    coverage = TrainingCoverage(
        datalab_through=decision.through,
        gap_from=decision.gap_from,
        gap_to=decision.gap_to,
        netkeiba=netkeiba_status,
    )
    return built.model_copy(
        update={
            "sources": _sources(workouts),
            "coverage": coverage,
        }
    )


def _lookback() -> int:
    from backend.datalab.convert import workout_lookback_days

    return workout_lookback_days()


def _rows_to_workouts(page: WorkoutRead, ketto: str) -> list[Workout]:
    slop = [
        _from_row(row, "datalab_slop", _SLOP, _SLOP_FURLONGS) for row in page.slop.get(ketto, [])
    ]
    wood = [
        _from_row(row, "datalab_wood", _WOOD, _WOOD_FURLONGS) for row in page.wood.get(ketto, [])
    ]
    slop_rows = [row for row in slop if row is not None]
    wood_rows = [row for row in wood if row is not None]
    if same_day_workouts_kept_together():
        return slop_rows + wood_rows
    slop_days = {row.date for row in slop_rows}
    return slop_rows + [row for row in wood_rows if row.date not in slop_days]


def _from_row(
    row: dict[str, object],
    source: str,
    surface: str,
    furlongs: tuple[int, ...],
) -> Workout | None:
    chosen, splits = _clocks(row, furlongs)
    if chosen is None:
        return None
    distance, clock = chosen
    raced = row.get("workout_date")
    tracen = row.get("tracen")
    center = tracen if isinstance(tracen, str) and tracen else None
    course = f"{center} {surface}" if center else surface
    return Workout(
        date=raced if isinstance(raced, date) else None,
        course=course,
        distance=distance,
        time=clock,
        splits=splits,
        comment=None,
        rider=None,
        gait=None,
        partner_note=None,
        final_workout=None,
        source=source,
    )


def _clocks(
    row: dict[str, object],
    furlongs: tuple[int, ...],
) -> tuple[tuple[str, str] | None, list[TrainingSplit]]:
    chosen: tuple[str, str] | None = None
    splits: list[TrainingSplit] = []
    saw_total = False
    saw_mismatch = False
    for furlong in furlongs:
        total = _total_seconds(row.get(f"total_{furlong}f"))
        lap = _lap_seconds(row.get(f"lap_{furlong}f"))
        if lap is not None:
            splits.append(TrainingSplit(label=f"{furlong}F", time=_seconds(lap)))
        if total is None:
            continue
        saw_total = True
        interval = _interval_laps(row, furlong)
        if interval and workout_sum_is_missing(total, interval):
            saw_mismatch = True
            continue
        if chosen is None:
            chosen = (f"{furlong}F", _seconds(total))
    if chosen is None and not (saw_mismatch and saw_total):
        for split in splits:
            chosen = (split.label, split.time)
            break
    return chosen, splits


def _total_seconds(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    return parse_workout_total(raw)


def _lap_seconds(raw: object) -> float | None:
    if isinstance(raw, bool) or raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    return parse_workout_lap(raw)


def _interval_laps(row: dict[str, object], furlong: int) -> list[float]:
    laps: list[float] = []
    for step in range(furlong, 0, -1):
        lap = _lap_seconds(row.get(f"lap_{step}f"))
        if lap is None:
            return []
        laps.append(lap)
    return laps


def _seconds(value: float) -> str:
    return f"{value:.1f}"


def _drop_netkeiba_duplicates(db_rows: list[Workout], net_rows: list[Workout]) -> list[Workout]:
    owned = {(row.date, row.course) for row in db_rows}
    return [row for row in net_rows if (row.date, row.course) not in owned]


def _sorted(rows: list[Workout]) -> list[Workout]:
    return sorted(rows, key=lambda row: (row.date or date.min, row.course or ""), reverse=True)


def _source_label(db_rows: list[Workout], net_rows: list[Workout]) -> str | None:
    if db_rows and net_rows:
        return "datalab+netkeiba"
    if db_rows:
        return "datalab"
    if net_rows:
        return "netkeiba"
    return None


def _sources(rows: list[Workout]) -> list[str]:
    found: list[str] = []
    for row in rows:
        if row.source and row.source not in found:
            found.append(row.source)
    return found
