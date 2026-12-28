"""``results_as_of`` より後の確定結果を、日単位で遡って蓄積する。

既に蓄積済みの日は飛ばす。1 回の実行は ``max_days`` 日まで。
ゲート例外とクールダウンは握りつぶさず、その時点で止める。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from backend.datalab.post_d import PostDStore
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
from backend.scrapers.jra_gate import GATE_EXCEPTIONS, raise_if_gate
from backend.scrapers.race_ids import parse_project_race_id, parse_race_id
from backend.services.settled_lookup import OfficialResults
from backend.utils.date_utils import tokyo_now

DEFAULT_MAX_DAYS = 1


@dataclass
class BackfillReport:
    """1 回の遡及取得。"""

    results_as_of: date | None
    until: date
    max_days: int
    fetched_days: list[date] = field(default_factory=list)
    skipped_days: list[date] = field(default_factory=list)
    remaining_days: list[date] = field(default_factory=list)
    fetched_races: list[str] = field(default_factory=list)
    skipped_races: list[str] = field(default_factory=list)
    http_calls: int = 0
    warning: str | None = None
    stopped: bool = False


def backfill_settled_results(
    *,
    until: date,
    max_days: int = DEFAULT_MAX_DAYS,
    snapshot_path: str | None = None,
    post_d_path: str | None = None,
    as_of: date | None = None,
    official: OfficialResults | None = None,
    meeting_days: list[date] | None = None,
) -> BackfillReport:
    """``results_as_of`` の翌日から ``until`` まで。``as_of`` 以降は取らない。"""
    if max_days < 1:
        raise ValueError("max_days must be >= 1")
    results_as_of, calendar = _snapshot_bounds(snapshot_path)
    report = BackfillReport(results_as_of=results_as_of, until=until, max_days=max_days)
    if results_as_of is None:
        report.warning = "datalab_unavailable"
        return report
    last = until
    if as_of is not None:
        last = min(last, as_of - timedelta(days=1))
    days = _candidate_days(results_as_of, last, meeting_days or calendar)
    post = PostDStore(post_d_path)
    try:
        pending = [day for day in days if not post.day_complete(day)]
        report.skipped_days = [day for day in days if post.day_complete(day)]
        batch = pending[:max_days]
        report.remaining_days = pending[max_days:]
        if official is None:
            report.warning = "official results source is missing"
            report.remaining_days = pending
            return report
        for day in batch:
            try:
                _fill_day(day, post, official, report)
            except GATE_EXCEPTIONS:
                report.stopped = True
                report.remaining_days = [day, *[item for item in pending if item > day]]
                raise
            except Exception as exc:
                raise_if_gate(exc)
                report.stopped = True
                report.warning = str(exc)
                report.remaining_days = [day, *[item for item in pending if item > day]]
                return report
        return report
    finally:
        post.close()


def _fill_day(
    day: date,
    post: PostDStore,
    official: OfficialResults,
    report: BackfillReport,
) -> None:
    listed = official.list_races(day)
    report.http_calls += 1
    race_ids = [_race_id(item) for item in listed]
    race_ids = [item for item in race_ids if item]
    if not race_ids:
        report.warning = f"no races listed for {day.isoformat()}"
        report.remaining_days = [day, *report.remaining_days]
        return
    complete = True
    for race_id in race_ids:
        key = _store_key(race_id, day)
        if key is not None and post.has_race(key):
            report.skipped_races.append(race_id)
            continue
        settled = official.get_settled_race_result(race_id)
        report.http_calls += 1
        outcome = post.record_settled(settled, None)
        if outcome.recorded:
            report.fetched_races.append(race_id)
        else:
            complete = False
    if complete:
        post.mark_day_complete(day, fetched_at=tokyo_now().isoformat())
        report.fetched_days.append(day)
    else:
        report.warning = f"day {day.isoformat()} is not complete"
        report.remaining_days = [day, *report.remaining_days]


def _snapshot_bounds(snapshot_path: str | None) -> tuple[date | None, list[date] | None]:
    try:
        reader = open_snapshot(snapshot_path)
    except DatalabUnavailable:
        return None, None
    try:
        return reader.results_as_of, reader.meeting_days()
    finally:
        reader.close()


def _candidate_days(
    results_as_of: date, until: date, calendar: list[date] | None
) -> list[date]:
    if until <= results_as_of:
        return []
    if calendar:
        return [day for day in calendar if results_as_of < day <= until]
    days: list[date] = []
    current = results_as_of + timedelta(days=1)
    while current <= until:
        days.append(current)
        current += timedelta(days=1)
    return days


def _race_id(item: object) -> str | None:
    if isinstance(item, str):
        return item
    race_id = getattr(item, "race_id", None)
    return str(race_id) if race_id else None


def _store_key(race_id: str, day: date) -> str | None:
    from backend.datalab.ids import race_key

    project = parse_project_race_id(race_id)
    if project is not None:
        return race_key(project.race_date or day, project.venue_code, project.race_number)
    parsed = parse_race_id(race_id)
    raced = parsed.race_date or day
    return race_key(raced, parsed.venue_code, parsed.race_number)
