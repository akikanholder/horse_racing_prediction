"""Resolve JRA race ids from the official result or shutuba list.

Kai and day numbers are copied from the list page. They are not guessed from
the calendar date. A refusal stops the list and is not swallowed.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from backend.models.race import Race
from backend.scrapers.jra_gate import raise_if_gate
from backend.scrapers.jra_results import JRAResultScraper
from backend.scrapers.page_fallback import AccessBlocked
from backend.scrapers.race_ids import jra_race_id, list_mismatch_warning, parse_race_id
from backend.utils.date_utils import tokyo_now


class RaceIdRow(BaseModel):
    """One race on a meeting day. Ids that the list did not print are null."""

    netkeiba_race_id: str | None = Field(
        None, description="使わない。netkeiba の開催一覧は取らないので null"
    )
    jra_race_id: str | None = Field(
        None,
        description="YYYYMMDD + 場コード + レース番号。場かレース番号がページに無いときは null",
    )
    race_date: date = Field(..., description="依頼した開催日")
    venue: str | None = Field(None, description="開催一覧の競馬場")
    venue_code: str | None = Field(None, description="場コード。ページに無いときは null")
    race_number: int | None = Field(None, description="レース番号")
    round_number: int | None = Field(None, description="回。一覧の印字。推測しない")
    day_number: int | None = Field(None, description="日目。一覧の印字。推測しない")
    race_name: str | None = Field(None, description="レース名")
    source: str | None = Field(None, description="jra_html。取れないときは null")
    fetched_at: datetime = Field(..., description="一覧を読んだ時刻。+09:00")
    warning: str | None = Field(None, description="その行を特定できなかった理由")


class RaceIdList(BaseModel):
    """Races for one date, optionally one venue and one race number."""

    race_date: date
    venue: str | None = None
    race_number: int | None = None
    races: list[RaceIdRow] = Field(default_factory=list)
    source: str | None = None
    fetched_at: datetime
    warning: str | None = None


def _block_warning(exc: AccessBlocked) -> str:
    if exc.reason == "captcha":
        return "race list returned a captcha"
    if exc.reason == "challenge":
        return "race list returned a challenge"
    if exc.reason == "http_403" or exc.status == 403:
        return "race list returned 403"
    return "race list requires login"


def _row(race: Race, meeting: date, fetched_at: datetime) -> RaceIdRow:
    parsed = parse_race_id(race.race_id)
    venue_code = race.venue_code or parsed.venue_code
    number = race.race_number if race.race_number else None
    project = race.race_id if parsed.kind == "project" else jra_race_id(meeting, venue_code, number)
    return RaceIdRow(
        netkeiba_race_id=None,
        jra_race_id=project,
        race_date=meeting,
        venue=race.venue if race.venue != "不明" else None,
        venue_code=venue_code,
        race_number=number,
        round_number=race.round_number if race.round_number is not None else parsed.kai,
        day_number=race.day_number if race.day_number is not None else parsed.day_number,
        race_name=race.race_name or None,
        source="jra_html",
        fetched_at=fetched_at,
        warning=None,
    )


class RaceIdService:
    """List race ids for a date from the JRA result menu."""

    def __init__(self, results: JRAResultScraper | None = None):
        self._owns = results is None
        self.results = results or JRAResultScraper()

    def close(self) -> None:
        if self._owns:
            self.results.close()

    def __enter__(self) -> RaceIdService:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False

    def resolve(
        self,
        meeting: date,
        venue: str | None = None,
        race_number: int | None = None,
        *,
        fetched_at: datetime | None = None,
    ) -> RaceIdList:
        """Ids for ``meeting``. Venue and race number narrow the list.

        The list is fetched once. A refusal is returned as ``warning`` and an
        empty ``races``. Ids are not guessed, and the list is not requested again.
        """
        fetched = fetched_at or tokyo_now()
        listed: list[Race] = []
        try:
            listed = self.results.list_races(meeting)
        except AccessBlocked as exc:
            warning = _block_warning(exc)
        except Exception as exc:
            raise_if_gate(exc)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 403:
                warning = "race list returned 403"
            elif status == 401:
                warning = "race list requires login"
            else:
                warning = "race list fetch failed"
        else:
            warning = None
        if warning is not None:
            return RaceIdList(
                race_date=meeting,
                venue=venue,
                race_number=race_number,
                races=[],
                source=None,
                fetched_at=fetched,
                warning=warning,
            )
        rows = [
            _row(race, meeting, fetched)
            for race in listed
            if (venue is None or race.venue == venue)
            and (race_number is None or race.race_number == race_number)
        ]
        warning = None
        if not rows:
            if not listed:
                warning = f"no meeting on {meeting.isoformat()}"
            else:
                warning = "no race matched the venue and race number"
        return RaceIdList(
            race_date=meeting,
            venue=venue,
            race_number=race_number,
            races=rows,
            source="jra_html" if rows else None,
            fetched_at=fetched,
            warning=warning,
        )

    def mismatch(
        self,
        race_id: str,
        meeting: date | None,
        venue: str | None,
    ) -> str | None:
        """Compare ``race_id`` with that day's list. A block is not retried."""
        if meeting is None and not venue:
            parsed = parse_race_id(race_id)
            if parsed.kind is None:
                return "race id was not a JRA id"
            return None
        if meeting is None:
            return "race id check needs a date"
        found = self.resolve(meeting, venue)
        if found.warning and not found.races:
            return found.warning
        ids = {
            row.netkeiba_race_id
            for row in found.races
            if row.netkeiba_race_id
        }
        ids.update(row.jra_race_id for row in found.races if row.jra_race_id)
        return list_mismatch_warning(race_id, meeting=meeting, venue=venue, race_ids=ids)
