"""確定結果の取得元を、``results_as_of`` で切り替える。

境界日以前はスナップショットだけを読み、HTTP はしない。
境界日より後は蓄積を先に見て、無いレースだけ公式 accessS を呼ぶ。
``as_of`` があるときは、その日以降の確定結果を返さない。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from backend.datalab.ids import race_key
from backend.datalab.post_d import PostDStore
from backend.datalab.results import (
    SOURCE_SNAPSHOT,
    find_snapshot_race,
    horse_names,
    race_date_from_id,
    read_snapshot_races,
    settled_from_snapshot,
    snapshot_race_ids,
)
from backend.datalab.snapshot import DatalabReader, DatalabUnavailable, open_snapshot
from backend.models.race import SettledRaceResult
from backend.scrapers.jra_gate import GATE_EXCEPTIONS, raise_if_gate
from backend.scrapers.race_ids import parse_project_race_id, parse_race_id
from backend.utils.date_utils import tokyo_now

SOURCE_POST_D = "post_d"
SOURCE_OFFICIAL = "jra_accessS"
LOOKAHEAD = "as_of lookahead blocked"
SNAPSHOT_MISSING = "datalab_unavailable"


class OfficialResults(Protocol):
    """公式 accessS。テストは偽の実装を渡す。"""

    def get_settled_race_result(self, race_id: str, **kwargs: object) -> SettledRaceResult: ...

    def list_races(self, meeting: date) -> list[object]: ...


@dataclass
class LookupOutcome:
    """1 レースの確定結果と、取得元。"""

    result: SettledRaceResult | None
    source: str | None
    results_as_of: date | None
    http_calls: int = 0
    reason: str | None = None


def lookup_settled_race(
    race_id: str,
    *,
    snapshot_path: str | None = None,
    post_d_path: str | None = None,
    as_of: date | None = None,
    official: OfficialResults | None = None,
    fetch_missing: bool = True,
    now: datetime | None = None,
) -> LookupOutcome:
    """境界日で取得元を選ぶ。ゲート例外は握りつぶさない。"""
    clock = now or tokyo_now()
    reader = _open_reader(snapshot_path)
    post = _open_post(post_d_path)
    try:
        results_as_of = None if reader is None else reader.results_as_of
        raced = _resolve_date(race_id, reader, post)
        if as_of is not None and raced is not None and raced >= as_of:
            return LookupOutcome(None, None, results_as_of, reason=LOOKAHEAD)
        if reader is not None and raced is not None and raced <= reader.results_as_of:
            found = find_snapshot_race(reader, race_id, as_of=as_of)
            if found is None:
                return LookupOutcome(
                    None, SOURCE_SNAPSHOT, results_as_of, reason="snapshot race missing"
                )
            settled = settled_from_snapshot(
                found, fetched_at=clock, horse_names=horse_names(reader)
            )
            return LookupOutcome(settled, SOURCE_SNAPSHOT, results_as_of)
        if reader is not None and raced is None:
            found = find_snapshot_race(reader, race_id, as_of=as_of)
            if found is not None:
                if as_of is not None and found.race_date >= as_of:
                    return LookupOutcome(None, None, results_as_of, reason=LOOKAHEAD)
                settled = settled_from_snapshot(
                    found, fetched_at=clock, horse_names=horse_names(reader)
                )
                return LookupOutcome(settled, SOURCE_SNAPSHOT, results_as_of)
            if raced is None:
                guessed = _date_from_snapshot_parts(reader, race_id)
                if guessed is not None and guessed <= reader.results_as_of:
                    return LookupOutcome(
                        None, SOURCE_SNAPSHOT, results_as_of, reason="snapshot race missing"
                    )
                raced = guessed
        stored = _from_post(post, race_id, raced)
        if stored is not None:
            if as_of is not None and stored.race_date is not None and stored.race_date >= as_of:
                return LookupOutcome(None, None, results_as_of, reason=LOOKAHEAD)
            return LookupOutcome(stored, SOURCE_POST_D, results_as_of)
        if not fetch_missing or official is None:
            reason = SNAPSHOT_MISSING if reader is None else "post_d missing"
            return LookupOutcome(None, None, results_as_of, reason=reason)
        if results_as_of is not None and raced is not None and raced <= results_as_of:
            return LookupOutcome(
                None, SOURCE_SNAPSHOT, results_as_of, reason="snapshot race missing"
            )
        try:
            settled = official.get_settled_race_result(race_id)
        except GATE_EXCEPTIONS:
            raise
        except Exception as exc:
            raise_if_gate(exc)
            return LookupOutcome(None, SOURCE_OFFICIAL, results_as_of, http_calls=1, reason=str(exc))
        if post is not None:
            post.record_settled(settled, None)
        return LookupOutcome(settled, SOURCE_OFFICIAL, results_as_of, http_calls=1)
    finally:
        if post is not None:
            post.close()
        if reader is not None:
            reader.close()


def list_local_race_ids(
    on: date,
    *,
    snapshot_path: str | None = None,
    post_d_path: str | None = None,
    as_of: date | None = None,
    venue: str | None = None,
) -> tuple[list[str], str | None, date | None]:
    """その日のレース ID。境界日以前はスナップショット、以後は蓄積。HTTP はしない。"""
    reader = _open_reader(snapshot_path)
    post = _open_post(post_d_path)
    try:
        results_as_of = None if reader is None else reader.results_as_of
        if as_of is not None and on >= as_of:
            return [], None, results_as_of
        if reader is not None and on <= reader.results_as_of:
            return snapshot_race_ids(reader, on, as_of=as_of, venue=venue), SOURCE_SNAPSHOT, results_as_of
        if post is None:
            return [], None, results_as_of
        ids = []
        for settled in post.settled_on(on):
            if venue and settled.venue and settled.venue != venue:
                continue
            ids.append(settled.race_id)
        return ids, SOURCE_POST_D if ids else None, results_as_of
    finally:
        if post is not None:
            post.close()
        if reader is not None:
            reader.close()


def snapshot_results_as_of(snapshot_path: str | None = None) -> date | None:
    reader = _open_reader(snapshot_path)
    if reader is None:
        return None
    try:
        return reader.results_as_of
    finally:
        reader.close()


def _open_reader(path: str | None) -> DatalabReader | None:
    try:
        return open_snapshot(path)
    except DatalabUnavailable:
        return None


def _open_post(path: str | None) -> PostDStore | None:
    try:
        return PostDStore(path)
    except OSError:
        return None


def _resolve_date(
    race_id: str, reader: DatalabReader | None, post: PostDStore | None
) -> date | None:
    project = parse_project_race_id(race_id)
    if project is not None and project.race_date is not None:
        return project.race_date
    known = race_date_from_id(race_id)
    if known is not None:
        return known
    if reader is not None:
        found = find_snapshot_race(reader, race_id)
        if found is not None:
            return found.race_date
    if post is not None:
        parsed = parse_race_id(race_id)
        if parsed.race_date is not None:
            return parsed.race_date
        key = race_key(parsed.race_date, parsed.venue_code, parsed.race_number)
        if key is not None:
            stored = post.settled_for(key)
            if stored is not None:
                return stored.race_date
        for day in sorted(post.meeting_dates()):
            for settled in post.settled_on(day):
                if settled.race_id == race_id or _same_meeting(settled, parsed):
                    return settled.race_date
    return None


def _date_from_snapshot_parts(reader: DatalabReader, race_id: str) -> date | None:
    parsed = parse_race_id(race_id)
    if parsed.kind != "netkeiba":
        return None
    for race in read_snapshot_races(reader):
        if (
            race.venue_code == parsed.venue_code
            and race.kai == parsed.kai
            and race.nichime == parsed.day_number
            and race.race_no == parsed.race_number
        ):
            return race.race_date
    return None


def _from_post(post: PostDStore | None, race_id: str, raced: date | None) -> SettledRaceResult | None:
    if post is None:
        return None
    parsed = parse_race_id(race_id)
    project = parse_project_race_id(race_id)
    key = race_id[:12] if project is not None else None
    if key is None and parsed.kind == "project":
        key = race_key(parsed.race_date, parsed.venue_code, parsed.race_number)
    elif key is None and raced is not None:
        key = race_key(raced, parsed.venue_code, parsed.race_number)
    if key is not None:
        found = post.settled_for(key)
        if found is not None:
            return found
    if raced is not None:
        for settled in post.settled_on(raced):
            if settled.race_id == race_id or _same_meeting(settled, parsed):
                return settled
    return None


def _same_meeting(settled: SettledRaceResult, parsed) -> bool:
    if parsed.venue and settled.venue and parsed.venue != settled.venue:
        return False
    if parsed.race_number is None:
        return False
    return settled.race_id.endswith(f"{parsed.race_number:02d}")
