"""Collect past JRA flat races for an EV backtest.

One race, or a date span fetched one race at a time. Results come from JRA
accessS. Final odds come from the recent accessO menu only. Older odds are
``final_odds_unavailable``. Payouts stay on the result page.
"""

from __future__ import annotations

import csv
import json
import logging
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from backend.models.historical import (
    HISTORICAL_REQUEST_DELAY,
    HISTORICAL_START,
    PRIORITY_VENUES,
    HistoricalBatch,
    HistoricalExport,
    HistoricalRace,
)
from backend.models.odds import BetType, NonRunner, OddsQuote
from backend.models.race import Race, SettledRaceResult
from backend.scrapers.final_odds import (
    FINAL_ODDS_NOT_CONFIRMED,
    non_runners_from_finishers,
)
from backend.scrapers.jra_gate import raise_if_gate
from backend.scrapers.jra_headless import close_shared
from backend.scrapers.jra_odds import FINAL_ODDS_UNAVAILABLE, JRAOddsScraper
from backend.scrapers.jra_results import HISTORY_BEYOND_MENU, JRAResultScraper
from backend.scrapers.page_cache import CachingHTTPClient, default_page_cache_dir
from backend.scrapers.page_fallback import AccessBlocked
from backend.scrapers.runner_status import flag_quotes, join_warnings, merge_non_runners
from backend.utils.date_utils import tokyo_now

logger = logging.getLogger(__name__)

RESULT_URL = "https://www.jra.go.jp/JRADB/accessS.html"
_FLAT_SURFACES = frozenset({"芝", "ダート"})
_POST_BET_TYPES: tuple[BetType, ...] = ("win", "place", "wide", "umaren", "sanrenpuku")
_RUNNER_FIELDS = [
    "race_id",
    "race_date",
    "venue",
    "surface",
    "distance",
    "race_class",
    "field_size",
    "going",
    "horse_number",
    "horse_name",
    "rank",
    "status",
    "status_label",
    "final_win_odds",
    "popularity",
    "win_payout",
    "wide_payout",
    "umaren_payout",
    "sanrenpuku_payout",
    "odds_source",
    "odds_fetched_at",
    "result_source",
    "fetched_at",
]
_PAYOUT_NAMES = {
    "win": "単勝",
    "wide": "ワイド",
    "umaren": "馬連",
    "sanrenpuku": "3連複",
}


class HistoricalService:
    """Read historical races from JRA accessS and recent accessO pages."""

    def __init__(
        self,
        *,
        results: JRAResultScraper | None = None,
        odds: JRAOddsScraper | None = None,
        cache_dir: Path | None = None,
        delay_seconds: float = HISTORICAL_REQUEST_DELAY,
        sleeper: Callable[[float], None] = time.sleep,
        headless_render: Literal["auto", "off"] = "auto",
        fetch_mode: Literal["html", "headless", "auto"] = "html",
        snapshot_path: str | None = None,
        post_d_path: str | None = None,
        as_of: date | None = None,
    ):
        del headless_render, fetch_mode
        self.snapshot_path = snapshot_path
        self.post_d_path = post_d_path
        self.as_of = as_of
        self.delay_seconds = delay_seconds
        self._sleeper = sleeper
        self._race_retries = 0
        self._keep_partial = False
        self._concurrency = 1
        self._owns_clients = results is None and odds is None
        self.http: CachingHTTPClient | None = None
        if self._owns_clients:
            self.http = CachingHTTPClient(
                cache_dir or default_page_cache_dir(),
                min_request_interval=delay_seconds,
            )
            self.results = JRAResultScraper(self.http)
            self.odds = JRAOddsScraper(self.http)
        else:
            if results is None or odds is None:
                raise ValueError("results and odds are passed together")
            self.results = results
            self.odds = odds

    def close(self) -> None:
        """Close clients this service constructed."""
        if not self._owns_clients:
            return
        self.results.close()
        self.odds.close()
        if self.http is not None:
            self.http.close()
        close_shared()

    def __enter__(self) -> HistoricalService:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> Literal[False]:
        self.close()
        return False

    def get(
        self,
        *,
        race_id: str | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        venues: Sequence[str] | None = None,
        flat_only: bool = True,
        priority_venues: bool = False,
        resume_from: str | None = None,
        request_timeout: float | None = None,
        retries: int = 0,
        concurrency: int = 1,
        time_budget: float | None = None,
    ) -> HistoricalBatch:
        """One race, one day, or an inclusive date range.

        Dates before 2025 are not requested. Races are fetched one after another
        with ``delay_seconds`` between them. A direct ``race_id`` is returned
        even when it is out of scope, with ``in_scope`` false.

        A 403, a 429, or a login wall on the race list or the result page
        stops the range. That request is not retried, and later races are not
        opened. 429 is a rate limit: the warning is ``http_429``.
        A confirmed and complete result page already stored in the cache is
        not requested again. A result page that is not final is not a cache
        hit, so a later run can read the settled page. ``resume_from`` loads
        earlier races from the cache only. ``progress.json`` is written on
        export and is not a cursor this method reads.

        ``request_timeout`` is the per-request limit in seconds. ``retries``
        repeats a race only after a timeout, a 5xx, or a connection reset.
        403, 429, captcha, a challenge, and a login wall are not retried and
        still stop the range. ``concurrency`` is accepted in 1..4. The shared
        session fetches one race at a time, so a higher cap does not open
        extra connections. ``time_budget`` stops before the next race once
        that many seconds have passed and returns the races already read,
        with the rest listed and a warning. It does not drop those races.
        """
        if concurrency < 1 or concurrency > 4:
            raise ValueError("concurrency must be from 1 to 4")
        self._concurrency = concurrency
        if request_timeout is not None:
            self._apply_timeout(request_timeout)
        self._race_retries = max(0, retries)
        self._keep_partial = self._race_retries > 0 or time_budget is not None
        fetched_at = tokyo_now()
        selected = _venue_filter(venues, priority_venues)
        if race_id:
            record, blocked, transient = self._one_with_retry(race_id, fetched_at)
            if transient:
                return HistoricalBatch(
                    races=[record],
                    skipped=0,
                    flat_only=flat_only,
                    venues=list(selected),
                    date_from=None,
                    date_to=None,
                    stopped_at_race_id=None,
                    completed_race_ids=[],
                    remaining_race_ids=[],
                    fetched_at=fetched_at,
                    warning=record.warning,
                )
            record = _apply_scope(record, venues=selected, flat_only=flat_only)
            if blocked:
                return HistoricalBatch(
                    races=[record],
                    skipped=0,
                    flat_only=flat_only,
                    venues=list(selected),
                    date_from=None,
                    date_to=None,
                    stopped_at_race_id=race_id,
                    completed_race_ids=[],
                    remaining_race_ids=[race_id],
                    fetched_at=fetched_at,
                    warning=_stop_line(race_id, record.result.warning),
                )
            return HistoricalBatch(
                races=[record],
                skipped=0,
                flat_only=flat_only,
                venues=list(selected),
                date_from=None,
                date_to=None,
                stopped_at_race_id=None,
                completed_race_ids=[race_id] if record.in_scope else [],
                remaining_race_ids=[],
                fetched_at=fetched_at,
                warning=None if record.in_scope else record.warning,
            )

        # The span is inclusive. ``date_to`` is the last meeting day, including
        # today in Asia/Tokyo. There is no past-only cut.
        start, end, range_warning = _resolve_span(on_date, date_from, date_to)
        if start is None or end is None:
            return HistoricalBatch(
                races=[],
                skipped=0,
                flat_only=flat_only,
                venues=list(selected),
                date_from=None,
                date_to=None,
                stopped_at_race_id=None,
                completed_race_ids=[],
                remaining_race_ids=[],
                fetched_at=fetched_at,
                warning=range_warning or "historical races start in 2025",
            )
        races: list[HistoricalRace] = []
        skipped = 0
        notes: list[str | None] = [range_warning]
        planned: list[str] = []
        day = start
        while day <= end:
            try:
                listed = self._list_day(day)
            except Exception as exc:
                raise_if_gate(exc)
                if _rate_limited(exc):
                    logger.warning("Race list rate limited for %s: %s", day, exc)
                    notes.append("race list returned 429")
                    break
                block = _list_block_warning(exc)
                if block is not None:
                    logger.warning("Race list blocked for %s: %s", day, exc)
                    notes.append(block)
                    break
                logger.warning("Race list failed for %s: %s", day, exc)
                notes.append(f"race list failed for {day.isoformat()}")
                listed = []
            else:
                if not listed:
                    notes.append(f"no meeting on {day.isoformat()}")
            for race in listed:
                if not _list_row_in_play(race, selected, flat_only):
                    skipped += 1
                    continue
                if race.race_id not in planned:
                    planned.append(race.race_id)
            day += timedelta(days=1)
        start_at = 0
        if resume_from:
            if resume_from not in planned:
                notes.append(f"resume-from race was not in the range: {resume_from}")
                return self._batch(
                    races=[],
                    skipped=skipped,
                    flat_only=flat_only,
                    selected=selected,
                    start=start,
                    end=end,
                    fetched_at=fetched_at,
                    notes=notes,
                    stopped_at=None,
                    completed=[],
                    remaining=list(planned),
                )
            start_at = planned.index(resume_from)
            missed = [
                planned_id
                for planned_id in planned[:start_at]
                if not self._result_cached(planned_id)
            ]
            if missed:
                notes.append("resume left uncached races: " + ", ".join(missed))
        completed: list[str] = []
        stopped_at: str | None = None
        remaining: list[str] = []
        network_started = False
        started = time.monotonic()
        if time_budget is not None and time_budget < 0:
            raise ValueError("time_budget must be a finite number >= 0")
        for index, planned_id in enumerate(planned):
            if time_budget is not None and time.monotonic() - started >= time_budget:
                notes.append(f"trend time budget exhausted after {time_budget:g}s")
                remaining = planned[index:]
                break
            cached = self._result_cached(planned_id)
            if index < start_at and not cached:
                continue
            if not cached:
                if network_started and self.delay_seconds > 0:
                    self._sleeper(self.delay_seconds)
                network_started = True
            record, blocked, transient = self._one_with_retry(planned_id, tokyo_now())
            if transient:
                notes.append(f"{planned_id}: transient fetch failed")
                races.append(record)
                continue
            record = _apply_scope(record, venues=selected, flat_only=flat_only)
            if blocked:
                notes.append(_stop_line(planned_id, record.result.warning))
                stopped_at = planned_id
                remaining = planned[index:]
                break
            if record.in_scope:
                races.append(record)
                completed.append(planned_id)
            else:
                skipped += 1
        if skipped:
            notes.append(f"excluded {skipped} races outside the flat 2025 venue filter")
        return self._batch(
            races=races,
            skipped=skipped,
            flat_only=flat_only,
            selected=selected,
            start=start,
            end=end,
            fetched_at=fetched_at,
            notes=notes,
            stopped_at=stopped_at,
            completed=completed,
            remaining=remaining,
        )

    @staticmethod
    def export(
        batch: HistoricalBatch,
        directory: Path,
        fmt: str,
    ) -> HistoricalExport:
        """Write in-scope races as JSONL or as CSV split by surface."""
        directory.mkdir(parents=True, exist_ok=True)
        chosen = [race for race in batch.races if race.in_scope]
        present = {race.surface for race in chosen if race.surface}
        surfaces: list[str] = []
        for surface in ("芝", "ダート"):
            if surface in present:
                surfaces.append(surface)
        progress = _write_progress(directory / "progress.json", batch)
        if fmt == "jsonl":
            path = directory / "historical.jsonl"
            with path.open("w", encoding="utf-8") as handle:
                for race in chosen:
                    handle.write(json.dumps(race.model_dump(mode="json"), ensure_ascii=False))
                    handle.write("\n")
            return _export_result(
                batch,
                fmt="jsonl",
                directory=directory,
                paths=[str(path), progress],
                race_count=len(chosen),
                row_count=len(chosen),
                surfaces=surfaces,
            )
        rows = [_runner_row(race) for race in chosen]
        flat_rows = [row for group in rows for row in group]
        paths = [_write_csv(directory / "runners.csv", flat_rows)]
        for surface in surfaces:
            surface_rows = [row for row in flat_rows if row["surface"] == surface]
            paths.append(_write_csv(directory / f"runners_{surface}.csv", surface_rows))
        paths.append(progress)
        return _export_result(
            batch,
            fmt="csv",
            directory=directory,
            paths=paths,
            race_count=len(chosen),
            row_count=len(flat_rows),
            surfaces=surfaces,
        )

    def _batch(
        self,
        *,
        races: list[HistoricalRace],
        skipped: int,
        flat_only: bool,
        selected: list[str],
        start: date,
        end: date,
        fetched_at: datetime,
        notes: list[str | None],
        stopped_at: str | None,
        completed: list[str],
        remaining: list[str],
    ) -> HistoricalBatch:
        return HistoricalBatch(
            races=races,
            skipped=skipped,
            flat_only=flat_only,
            venues=list(selected),
            date_from=start,
            date_to=end,
            stopped_at_race_id=stopped_at,
            completed_race_ids=completed,
            remaining_race_ids=remaining,
            fetched_at=fetched_at,
            warning=join_warnings(*notes),
        )

    def _apply_timeout(self, seconds: float) -> None:
        """Set the per-request timeout on the clients this service owns."""
        from backend.scrapers.track_freshness import require_finite_seconds

        limit = require_finite_seconds(seconds, "timeout")
        clients = [self.http]
        for scraper in (self.results, self.odds):
            clients.append(getattr(scraper, "http_client", None))
        for client in clients:
            if client is not None and hasattr(client, "timeout"):
                client.timeout = limit

    def _one_with_retry(self, race_id: str, fetched_at: datetime) -> tuple[HistoricalRace, bool, bool]:
        """One race. Transient errors retry. A refusal does not.

        The third value is true when the race was given up after a timeout,
        a 5xx, or a connection reset. The record stays in the batch.
        """
        attempts = self._race_retries + 1
        last: BaseException | None = None
        for attempt in range(attempts):
            try:
                record, blocked = self._one(race_id, fetched_at)
                return record, blocked, False
            except Exception as exc:
                raise_if_gate(exc)
                if _rate_limited(exc):
                    return _failed_race(race_id, fetched_at, "http_429"), True, False
                if not _transient_failure(exc):
                    raise
                last = exc
                if attempt + 1 >= attempts:
                    if not self._keep_partial:
                        raise
                    break
                self._sleeper(min(8.0, 0.5 * (2**attempt)))
        warning = "transient fetch failed"
        logger.warning("Transient fetch failed for %s: %s", race_id, last)
        return _failed_race(race_id, fetched_at, warning), False, True

    def _one(self, race_id: str, fetched_at: datetime) -> tuple[HistoricalRace, bool]:
        stamped = self._cached_stamp(race_id) or fetched_at
        settled = self._settled_for_history(race_id, stamped)
        blocked = _is_result_block(settled.warning)
        if blocked:
            final_quotes = None
            odds_runners = None
            odds_source = None
            odds_warning = None
            odds_final = False
        else:
            final_quotes, odds_runners, odds_source, odds_warning, odds_final = self._final_odds(
                race_id, settled
            )
        runners = merge_non_runners(
            [
                None
                if settled.warning
                in {
                    "race result fetch failed",
                    "race result not found",
                }
                and not settled.results
                else non_runners_from_finishers(settled.results),
                odds_runners,
            ]
        )
        if runners is None and settled.results:
            runners = []
        if final_quotes is not None and runners is not None:
            final_quotes = flag_quotes(final_quotes, runners, set(), prefer_runners=True)
        surface = settled.track_type if settled.track_type in _FLAT_SURFACES else None
        flat: bool | None
        if settled.track_type == "障害":
            flat = False
        elif surface is not None:
            flat = True
        else:
            flat = None
        field_size = settled.entry_count
        if field_size is None and settled.results:
            field_size = len(settled.results)
        warning = join_warnings(
            settled.warning,
            odds_warning,
            None if settled.race_class else "race class was not on the page",
            None if field_size is not None else "field size was not on the page",
            None if settled.track_condition else "going was not on the page",
            None if settled.track_type else "surface was not on the page",
        )
        return HistoricalRace(
            race_id=race_id,
            surface=surface,  # type: ignore[arg-type]
            distance=settled.distance,
            race_class=settled.race_class,
            field_size=field_size,
            going=settled.track_condition,
            flat=flat,
            in_scope=False,
            result=settled,
            final_odds=final_quotes,
            non_runners=runners,
            odds_final=odds_final and final_quotes is not None,
            source=_join_source(settled.source, odds_source),
            fetched_at=stamped,
            warning=warning,
        ), blocked

    def _list_day(self, day: date) -> list[Race]:
        """境界日以前はスナップショットの確定レース。以後は蓄積、足りなければ公式。"""
        from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
        from backend.models.race import Race
        from backend.services.settled_lookup import list_local_race_ids, snapshot_results_as_of

        results_as_of = snapshot_results_as_of(self.snapshot_path)
        if self.as_of is not None and day >= self.as_of:
            return []
        if results_as_of is not None and day <= results_as_of:
            try:
                reader = open_snapshot(self.snapshot_path)
            except DatalabUnavailable:
                return []
            try:
                from backend.datalab.results import read_snapshot_races

                races = []
                for item in read_snapshot_races(reader, as_of=self.as_of, on=day):
                    first = item.runs[0] if item.runs else {}
                    races.append(
                        Race(
                            race_id=item.race_id,
                            race_name=str(first.get("race_name") or item.race_id),
                            race_number=item.race_no or 1,
                            race_date=item.race_date,
                            venue=item.venue or "",
                            venue_code=item.venue_code,
                            track_type=first.get("track_type")
                            if isinstance(first.get("track_type"), str)
                            else None,
                        )
                    )
                return races
            finally:
                reader.close()
        ids, _source, _as_of = list_local_race_ids(
            day,
            snapshot_path=self.snapshot_path,
            post_d_path=self.post_d_path,
            as_of=self.as_of,
        )
        if ids and results_as_of is not None and day > results_as_of:
            from backend.datalab.post_d import PostDStore

            store = PostDStore(self.post_d_path)
            try:
                if store.day_complete(day):
                    races = []
                    for settled in store.settled_on(day):
                        parsed_no = int(settled.race_id[-2:]) if settled.race_id[-2:].isdigit() else 0
                        races.append(
                            Race(
                                race_id=settled.race_id,
                                race_name=settled.race_name or settled.race_id,
                                race_number=parsed_no,
                                race_date=settled.race_date or day,
                                venue=settled.venue or "",
                                track_type=settled.track_type,
                            )
                        )
                    return races
            finally:
                store.close()
        return self.results.list_races(day)

    def _settled_for_history(self, race_id: str, stamped: datetime) -> SettledRaceResult:
        from backend.services.settled_lookup import lookup_settled_race

        outcome = lookup_settled_race(
            race_id,
            snapshot_path=self.snapshot_path,
            post_d_path=self.post_d_path,
            as_of=self.as_of,
            official=None,
            fetch_missing=False,
            now=stamped,
        )
        if outcome.result is not None:
            return outcome.result
        if outcome.reason in {"snapshot race missing", "as_of lookahead blocked"}:
            return SettledRaceResult(
                race_id=race_id,
                fetched_at=stamped,
                source=outcome.source,
                warning=outcome.reason,
            )
        settled = self.results.get_settled_race_result(race_id, fetched_at=stamped)
        if settled.result_phase == "confirmed" and settled.complete:
            from backend.datalab.post_d import PostDStore

            try:
                store = PostDStore(self.post_d_path)
                try:
                    store.record_settled(settled, None)
                finally:
                    store.close()
            except Exception as exc:
                from backend.scrapers.jra_gate import raise_if_gate

                raise_if_gate(exc)
        return settled

    def _result_cached(self, race_id: str) -> bool:
        """True when a final result page is already on disk.

        A 403 is not cached. An unsettled, provisional, or incomplete
        ``result.html`` is not a hit, so the next run fetches it again.
        """
        return False

    def _final_odds(
        self,
        race_id: str,
        settled: SettledRaceResult,
    ) -> tuple[list[OddsQuote] | None, list[NonRunner] | None, str | None, str | None, bool]:
        if settled.result_phase != "confirmed" or not settled.complete:
            return None, None, None, FINAL_ODDS_NOT_CONFIRMED, False
        if settled.warning and HISTORY_BEYOND_MENU in settled.warning:
            return None, None, None, FINAL_ODDS_UNAVAILABLE, False
        if settled.source in {"datalab", "post_d"}:
            quotes = _quotes_from_finishers(race_id, settled)
            if quotes:
                return quotes, None, settled.source, None, True
            return None, None, None, "final odds were not on the page", False
        snapshot = self.odds.get_race_odds(
            race_id,
            ["win", "place", "wide", "umaren", "sanrenpuku"],
            fetched_at=settled.fetched_at,
            final_only=True,
        )
        if snapshot.status == "unavailable" or not snapshot.quotes:
            return None, snapshot.non_runners, None, snapshot.reason or FINAL_ODDS_UNAVAILABLE, False
        return snapshot.quotes, snapshot.non_runners, "jra_html", snapshot.warning, True

    def _cached_stamp(self, race_id: str) -> datetime | None:
        if self.http is None:
            return None
        return self.http.cached_fetched_at("GET", RESULT_URL, {"race_id": race_id})


def _quotes_from_finishers(race_id: str, settled: SettledRaceResult) -> list[OddsQuote]:
    quotes: list[OddsQuote] = []
    source = settled.source if settled.source in {"datalab", "post_d"} else "datalab"
    for row in settled.results:
        if row.horse_number is None or row.odds is None or row.odds <= 0:
            continue
        quotes.append(
            OddsQuote(
                race_id=race_id,
                bet_type="win",
                combination=str(row.horse_number),
                odds=row.odds,
                source=source,  # type: ignore[arg-type]
                kind="live",
                fetched_at=settled.fetched_at,
                popularity=row.popularity,
            )
        )
    return quotes


def _failed_race(race_id: str, fetched_at: datetime, warning: str) -> HistoricalRace:
    """A race the network gave up on. No finishers are invented."""
    settled = SettledRaceResult(
        race_id=race_id,
        fetched_at=fetched_at,
        complete=False,
        results=[],
        payouts=[],
        warning=warning,
    )
    return HistoricalRace(
        race_id=race_id,
        in_scope=True,
        result=settled,
        fetched_at=fetched_at,
        warning=warning,
    )


def _rate_limited(exc: BaseException) -> bool:
    """HTTP 429 is a rate limit. Do not retry it and do not keep fetching."""
    if getattr(exc, "reason", None) == "http_429":
        return True
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status == 429


def _transient_failure(exc: BaseException) -> bool:
    """Timeouts, 5xx, and connection resets. A refusal or a 429 is not transient."""
    if isinstance(exc, AccessBlocked) or _rate_limited(exc):
        return False
    reason = getattr(exc, "reason", None)
    if reason in {"captcha", "challenge", "login", "http_403", "http_429"}:
        return False
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in {401, 403, 429}:
        return False
    if status in {500, 502, 503, 504}:
        return True
    if type(exc).__name__ in {"Timeout", "ConnectTimeout", "ReadTimeout", "ConnectionError"}:
        return True
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text or "connection reset" in text


def _is_result_block(warning: str | None) -> bool:
    """A refused result page stops the range. Odds gaps do not."""
    if not warning:
        return False
    return "race result returned 403" in warning or "race result requires login" in warning


def _stop_line(race_id: str, warning: str | None) -> str:
    if warning and "http_429" in warning:
        reason = "http_429"
    elif warning and "race result requires login" in warning:
        reason = "race result requires login"
    else:
        reason = "race result returned 403"
    return f"stopped at {race_id}: {reason}"


def _list_block_warning(exc: Exception) -> str | None:
    """403, captcha, a challenge, and a login wall stop the date list."""
    if isinstance(exc, AccessBlocked):
        if exc.reason == "captcha":
            return "race list returned a captcha"
        if exc.reason == "challenge":
            return "race list returned a challenge"
        if exc.reason == "http_403" or exc.status == 403:
            return "race list returned 403"
        return "race list requires login"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status == 403:
        return "race list returned 403"
    if status == 401:
        return "race list requires login"
    return None


def _write_progress(path: Path, batch: HistoricalBatch) -> str:
    payload = {
        "stopped_at_race_id": batch.stopped_at_race_id,
        "completed_race_ids": batch.completed_race_ids,
        "remaining_race_ids": batch.remaining_race_ids,
        "warning": batch.warning,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return str(path)


def _export_result(
    batch: HistoricalBatch,
    *,
    fmt: Literal["jsonl", "csv"],
    directory: Path,
    paths: list[str],
    race_count: int,
    row_count: int,
    surfaces: list[str],
) -> HistoricalExport:
    return HistoricalExport(
        format=fmt,
        directory=str(directory),
        paths=paths,
        race_count=race_count,
        row_count=row_count,
        surfaces=surfaces,
        stopped_at_race_id=batch.stopped_at_race_id,
        completed_race_ids=list(batch.completed_race_ids),
        remaining_race_ids=list(batch.remaining_race_ids),
        warning=batch.warning,
    )


def _venue_filter(venues: Sequence[str] | None, priority: bool) -> list[str]:
    if priority and not venues:
        return list(PRIORITY_VENUES)
    if priority and venues:
        allowed = set(PRIORITY_VENUES)
        return [venue for venue in venues if venue in allowed]
    return [venue for venue in venues or [] if venue]


def _resolve_span(
    on_date: date | None,
    date_from: date | None,
    date_to: date | None,
) -> tuple[date | None, date | None, str | None]:
    start: date | None
    end: date | None
    if on_date is not None:
        start = end = on_date
    else:
        start = date_from
        end = date_to or date_from
    if start is None or end is None:
        return None, None, "a date or date range is required"
    if end < start:
        return None, None, "date range ends before it starts"
    note = None
    if end < HISTORICAL_START:
        return None, None, "historical races start in 2025"
    if start < HISTORICAL_START:
        start = HISTORICAL_START
        note = "historical races start in 2025"
    return start, end, note


def _list_row_in_play(race: Race, venues: list[str], flat_only: bool) -> bool:
    if venues and race.venue not in venues:
        return False
    if flat_only and race.track_type == "障害":
        return False
    return True


def _apply_scope(
    race: HistoricalRace,
    *,
    venues: list[str],
    flat_only: bool,
) -> HistoricalRace:
    notes: list[str | None] = []
    in_scope = True
    race_date = race.result.race_date
    if race_date is None:
        in_scope = False
        notes.append("race date was not on the page")
    elif race_date < HISTORICAL_START:
        in_scope = False
        notes.append("historical races start in 2025")
    if flat_only and race.flat is False:
        in_scope = False
        notes.append("jump races are excluded")
    elif flat_only and race.flat is None:
        in_scope = False
        notes.append("surface was not on the page")
    venue = race.result.venue
    if venues and venue not in venues:
        in_scope = False
        notes.append("venue is outside the filter")
    warning = join_warnings(race.warning, *notes)
    if warning == race.warning and in_scope == race.in_scope:
        return race
    return race.model_copy(update={"in_scope": in_scope, "warning": warning})


def _has_win(quotes: list[OddsQuote]) -> bool:
    return any(quote.bet_type == "win" for quote in quotes)


def _fill_missing(primary: list[OddsQuote], extra: list[OddsQuote]) -> list[OddsQuote]:
    seen = {(quote.bet_type, quote.combination) for quote in primary}
    merged = list(primary)
    for quote in extra:
        key = (quote.bet_type, quote.combination)
        if key in seen:
            continue
        seen.add(key)
        merged.append(quote)
    return merged


def _merge_runner_lists(primary: list[NonRunner], extra: list[NonRunner]) -> list[NonRunner]:
    merged = merge_non_runners([primary, extra])
    return merged or []


def _join_source(*parts: str | None) -> str | None:
    found: list[str] = []
    for part in parts:
        if not part:
            continue
        for piece in part.split("+"):
            if piece and piece not in found:
                found.append(piece)
    if not found:
        return None
    return "+".join(found)


def _runner_row(race: HistoricalRace) -> list[dict[str, str]]:
    win_quotes = {
        quote.combination: quote for quote in race.final_odds or [] if quote.bet_type == "win"
    }
    payouts = race.result.payouts
    rows: list[dict[str, str]] = []
    for finisher in race.result.results:
        number = "" if finisher.horse_number is None else str(finisher.horse_number)
        quote = win_quotes.get(number)
        odds = ""
        odds_source = ""
        odds_fetched = ""
        if quote is not None and quote.odds is not None:
            odds = _num(quote.odds)
            odds_source = quote.source
            odds_fetched = quote.fetched_at.isoformat(timespec="seconds")
        rows.append(
            {
                "race_id": race.race_id,
                "race_date": race.result.race_date.isoformat() if race.result.race_date else "",
                "venue": race.result.venue or "",
                "surface": race.surface or "",
                "distance": "" if race.distance is None else str(race.distance),
                "race_class": race.race_class or "",
                "field_size": "" if race.field_size is None else str(race.field_size),
                "going": race.going or "",
                "horse_number": number,
                "horse_name": finisher.horse_name or "",
                "rank": "" if finisher.rank is None else str(finisher.rank),
                "status": finisher.status or "",
                "status_label": finisher.status_label or "",
                "final_win_odds": odds,
                "popularity": "" if finisher.popularity is None else str(finisher.popularity),
                "win_payout": _payout_text(payouts, "win"),
                "wide_payout": _payout_text(payouts, "wide"),
                "umaren_payout": _payout_text(payouts, "umaren"),
                "sanrenpuku_payout": _payout_text(payouts, "sanrenpuku"),
                "odds_source": odds_source,
                "odds_fetched_at": odds_fetched,
                "result_source": finisher.source or "",
                "fetched_at": race.fetched_at.isoformat(timespec="seconds"),
            }
        )
    return rows


def _payout_text(payouts: list, bet: str) -> str:
    label = _PAYOUT_NAMES[bet]
    parts = [f"{row.combination}:{row.payout}" for row in payouts if row.bet_type == label]
    return ";".join(parts)


def _write_csv(path: Path, rows: list[dict[str, str]]) -> str:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_RUNNER_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


def _num(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return str(value)
