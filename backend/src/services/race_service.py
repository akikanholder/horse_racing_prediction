"""Race service for aggregating data from multiple sources."""

import logging
import re
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from backend.models.course import Course, CourseCondition, WeeklyVenueSchedule
from backend.models.historical import HistoricalBatch, HistoricalExport
from backend.models.horse import Horse, HorseBasicInfo, HorsePerformance, Pedigree, PedigreeHorse
from backend.models.odds import (
    ODDS_ENCODING,
    BetType,
    FinalRaceOdds,
    OddsPrefer,
    OddsStatus,
    RaceOdds,
    RacePhase,
)
from backend.models.race import (
    Race,
    RaceCard,
    RaceEntry,
    RaceResult,
    RaceSchedule,
    RaceWithResults,
    SettledRaceResult,
    horse_track_bias,
    track_bias_from_race,
)
from backend.models.race_trends import RaceTrendReport
from backend.models.training import TRAINING_FETCH_FAILED, unavailable_training
from backend.scrapers.day_of_bias import DayOfBiasClient, fetch_failed_publication
from backend.scrapers.jra_gate import GATE_EXCEPTIONS, gate_reason, raise_if_gate
from backend.scrapers.jra_headless import close_shared
from backend.scrapers.jra_odds import ODDS_SKIP_WARNING, JRAOddsScraper
from backend.scrapers.jra_scraper import JRAScraper
from backend.scrapers.race_ids import (
    jra_only_command_block,
)
from backend.scrapers.race_ids import (
    parse_race_id as parse_meeting_race_id,
)
from backend.scrapers.runner_status import (
    join_warnings,
    merge_non_runners,
)
from backend.scrapers.training_scraper import TrainingScraper
from backend.services.final_odds_service import FinalOddsService
from backend.services.historical_service import HistoricalService
from backend.services.race_trend_service import RaceTrendService

logger = logging.getLogger(__name__)

HORSE_PAGE_UNSUPPORTED = "horse page is not supported until the JRA horse page is added"
RUNS_BEYOND_CARD = "runs 5-20 are not on the JRA race card until the horse page is added"
CARD_UNAVAILABLE = "card_unavailable"
NAR_UNSUPPORTED = "unsupported: NAR is not available; netkeiba is training-only"

_ModelT = TypeVar("_ModelT")


class RaceService:
    """Service for aggregating race data from multiple sources."""

    def __init__(
        self,
        fetch_mode: str = "html",
        *,
        snapshot_path: str | None = None,
        post_d_path: str | None = None,
    ):
        """Initialize race service.

        ``fetch_mode`` is ``html`` (the HTTP path), ``headless``, or ``auto``.
        It applies to JRA official pages.
        ``snapshot_path`` が空のときは探索順（引数、環境変数、state_dir）でスナップショットを探す。
        """
        if fetch_mode not in {"html", "headless", "auto"}:
            fetch_mode = "html"
        self.fetch_mode = fetch_mode
        self.snapshot_path = snapshot_path
        self.post_d_path = post_d_path
        self._datalab_reason = "not_found"
        self._jra_scraper: JRAScraper | None = None
        self._results: object | None = None
        self._odds_scraper: JRAOddsScraper | None = None
        self._training_scraper: TrainingScraper | None = None
        self._day_of_bias: DayOfBiasClient | None = None

    @property
    def datalab_unavailable_reason(self) -> str:
        """最後にスナップショットを開けなかった理由。``not_found`` / ``schema_mismatch`` / ``unreadable``。"""
        return self._datalab_reason

    @property
    def jra_scraper(self) -> JRAScraper:
        """Get or create JRA scraper."""
        if self._jra_scraper is None:
            self._jra_scraper = JRAScraper(fetch_mode=self.fetch_mode)  # type: ignore[arg-type]
        return self._jra_scraper

    @property
    def result_scraper(self):
        """JRA accessS client. Created on first use and shares no netkeiba session."""
        if self._results is None:
            from backend.scrapers.jra_results import JRAResultScraper

            self._results = JRAResultScraper()
        return self._results

    @property
    def odds_scraper(self) -> JRAOddsScraper:
        """JRA accessO client."""
        if self._odds_scraper is None:
            self._odds_scraper = JRAOddsScraper()
        return self._odds_scraper

    def get_weekly_races(self, *, fetch_mode: str | None = None) -> RaceSchedule:
        """Get this week's race schedule from all sources."""
        with self._using(fetch_mode):
            return self._weekly_races()

    def _weekly_races(self) -> RaceSchedule:
        """Get this week's race schedule from all sources.

        The list is the JRA shutuba menu. Gate failures propagate.

        Returns:
            RaceSchedule with all available races
        """
        all_races: dict[str, Race] = {}

        try:
            jra_schedule = self.jra_scraper.get_weekly_race_schedule()
            for race in jra_schedule.races:
                all_races[race.race_id] = race
            logger.info(f"Fetched {len(jra_schedule.races)} races from JRA")
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to fetch from JRA: {e}")

        from backend.utils.date_utils import get_current_week_dates

        week_start, week_end = get_current_week_dates()

        return RaceSchedule(
            week_start=week_start,
            week_end=week_end,
            races=sorted(all_races.values(), key=lambda r: (r.race_date, r.venue, r.race_number)),
            fetched_at=datetime.now(),
        )

    def get_races_for_date(self, target_date: date) -> list[Race]:
        """Get every race held on the given date.

        Uses the weekly shutuba list, then the accessS menu when that day is not on it.

        Args:
            target_date: Date to collect races for

        Returns:
            Races sorted by venue and race number
        """
        all_races: dict[str, Race] = {}

        try:
            schedule = self.get_weekly_races()
            for race in schedule.races:
                if race.race_date == target_date:
                    all_races[race.race_id] = race
            logger.info(
                "Found %s weekly races on %s",
                sum(1 for race in schedule.races if race.race_date == target_date),
                target_date,
            )
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to filter weekly races for {target_date}: {e}")

        if not all_races:
            try:
                for race in self.result_scraper.list_races(target_date):
                    all_races[race.race_id] = race
            except Exception as e:
                raise_if_gate(e)
                logger.error(f"Failed to fetch races for {target_date}: {e}")

        return sorted(all_races.values(), key=lambda race: (race.venue, race.race_number))

    def get_race_card(
        self,
        race_id: str,
        *,
        fetch_mode: str | None = None,
        expect_date: date | None = None,
        expect_venue: str | None = None,
        circuit: str | None = None,
    ) -> RaceCard | None:
        """Get race card with all entries."""
        with self._using(fetch_mode):
            if _nar_request(race_id, circuit):
                return _unsupported_nar_card(race_id)
            card = self._race_card(race_id)
        if card is None:
            return None
        return self._annotate_race_id(
            card, race_id, expect_date=expect_date, expect_venue=expect_venue
        )

    def _race_card(self, race_id: str) -> RaceCard | None:
        """Get race card with all entries.

        The card is accessD only. A miss is ``card_unavailable``. Gate failures propagate.

        Args:
            race_id: Race ID

        Returns:
            RaceCard with entries or None
        """
        try:
            jra_card = self.jra_scraper.get_race_card(race_id)
        except Exception as e:
            raise_if_gate(e)
            logger.warning("JRA accessD card unavailable for %s (%s)", race_id, e)
            jra_card = None
        if jra_card is None:
            return _unavailable_card(race_id, CARD_UNAVAILABLE)
        return self._attach_day_of_bias(jra_card)

    def get_race_export_bundle(self, race_id: str) -> tuple[RaceCard | None, list[RaceResult]]:
        """Load a race card and its results without fetching the card twice.

        Args:
            race_id: Race ID

        Returns:
            Race card (if available) and result rows
        """
        race_card = self.get_race_card(race_id)
        results: list[RaceResult] = []
        try:
            settled = self.result_scraper.get_settled_race_result(race_id)
            results = _results_from_settled(settled)
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to get race result for {race_id}: {e}")
        return race_card, results

    def get_race_result(self, race_id: str) -> RaceWithResults | None:
        """Get race with results.

        Args:
            race_id: Race ID

        Returns:
            RaceWithResults or None
        """
        try:
            race_card = self.get_race_card(race_id)
            if not race_card:
                return None

            settled = self.result_scraper.get_settled_race_result(race_id)
            results = _results_from_settled(settled)
            if not results:
                return None
            return RaceWithResults(race=race_card.race, results=results)
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to get race result for {race_id}: {e}")
            return None

    def get_settled_race_result(
        self,
        race_id: str,
        *,
        fetch_mode: str | None = None,
        wait_complete: bool = False,
        retry_interval: float = 60,
        max_wait: float = 600,
        sleeper: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
        expect_date: date | None = None,
        expect_venue: str | None = None,
        circuit: str | None = None,
        as_of: date | None = None,
    ) -> SettledRaceResult:
        """Settled finish order and payouts for one race."""
        with self._using(fetch_mode):
            if _nar_request(race_id, circuit):
                return _unsupported_nar_result(race_id)
            local = self._local_settled(race_id, as_of=as_of)
            if local is not None:
                settled = self._annotate_race_id(
                    local, race_id, expect_date=expect_date, expect_venue=expect_venue
                )
                if local.source == "datalab" or not local.results:
                    return settled
                return self._record_settled(settled)
            settled = self._settled_race_result(
                race_id,
                wait_complete=wait_complete,
                retry_interval=retry_interval,
                max_wait=max_wait,
                sleeper=sleeper,
                clock=clock,
                now=now,
            )
        settled = self._annotate_race_id(
            settled, race_id, expect_date=expect_date, expect_venue=expect_venue
        )
        return self._record_settled(settled)

    def _annotate_race_id(
        self,
        model: _ModelT,
        race_id: str,
        *,
        expect_date: date | None,
        expect_venue: str | None,
    ) -> _ModelT:
        """Attach a list or shape mismatch. A blocked list is not retried."""
        note = _race_id_note(self.result_scraper, race_id, expect_date, expect_venue)
        if not note or not hasattr(model, "model_copy"):
            return model
        current = getattr(model, "warning", None)
        return model.model_copy(update={"warning": join_warnings(current, note)})  # type: ignore[attr-defined, no-any-return]

    def _settled_race_result(
        self,
        race_id: str,
        *,
        wait_complete: bool = False,
        retry_interval: float = 60,
        max_wait: float = 600,
        sleeper: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> SettledRaceResult:
        """Settled finish order and payouts for one race.

        This is the post-race settlement used for mark × finish logs.
        It is not the horse near-run history from ``cli horse``.
        Do not feed it into pre-race EV. A miss returns empty rows and warning.

        Args:
            race_id: Race ID

        Returns:
            Settled race result from the JRA accessS page
        """
        kwargs: dict[str, object] = {
            "wait_complete": wait_complete,
            "retry_interval": retry_interval,
            "max_wait": max_wait,
        }
        if sleeper is not None:
            kwargs["sleeper"] = sleeper
        if clock is not None:
            kwargs["clock"] = clock
        if now is not None:
            kwargs["now"] = now
        return self.result_scraper.get_settled_race_result(race_id, **kwargs)

    def get_historical_races(
        self,
        *,
        race_id: str | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        venues: list[str] | None = None,
        flat_only: bool = True,
        priority_venues: bool = False,
        delay_seconds: float = 1.5,
        resume_from: str | None = None,
        fetch_mode: str | None = None,
        as_of: date | None = None,
    ) -> HistoricalBatch:
        """Past flat races for an EV backtest.

        ``race_id`` loads one race. ``on_date`` or ``date_from``/``date_to``
        loads each race in order, with a delay, from 2025 onward. Final odds
        are kept only when the page says 確定オッズ or the page is post-race.
        Live odds are not copied.
        """
        if race_id and (note := jra_only_command_block(race_id)):
            return _nar_history_block(note)
        mode = fetch_mode if fetch_mode in {"html", "headless", "auto"} else self.fetch_mode
        with HistoricalService(
            delay_seconds=delay_seconds,
            fetch_mode=mode,
            snapshot_path=self.snapshot_path,
            post_d_path=self.post_d_path,
            as_of=as_of,
        ) as service:
            return service.get(
                race_id=race_id,
                on_date=on_date,
                date_from=date_from,
                date_to=date_to,
                venues=venues,
                flat_only=flat_only,
                priority_venues=priority_venues,
                resume_from=resume_from,
            )

    @staticmethod
    def export_historical_races(
        batch: HistoricalBatch,
        directory: str,
        fmt: str,
    ) -> HistoricalExport:
        """Write JSONL or per-surface CSV. Out-of-scope races are left out."""
        return HistoricalService.export(batch, Path(directory), fmt)

    def get_race_trends(
        self,
        *,
        venues: list[str] | None = None,
        surface: str | None = None,
        distance: int | None = None,
        race_class: str | None = None,
        going: str | None = None,
        on_date: date | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        recent_meeting: bool = False,
        as_of: date | None = None,
        today: bool = False,
        fetch_mode: str | None = None,
        request_timeout: float | None = None,
        retries: int = 0,
        concurrency: int = 1,
        time_budget: float | None = None,
    ) -> RaceTrendReport:
        """Win, top-2, top-3, and ROI tables over settled history.

        The rows come from ``history`` and the local page cache. ``today`` is
        one meeting day in Asia/Tokyo. Only a confirmed and complete result
        is counted. A missing price or sire stays null. A 403 or a login wall
        is not retried. A non-final result page is fetched again on the next run.
        """
        mode = fetch_mode if fetch_mode in {"html", "headless", "auto"} else self.fetch_mode
        with RaceTrendService(fetch_mode=mode) as service:
            return service.get(
                venues=venues,
                surface=surface,
                distance=distance,
                race_class=race_class,
                going=going,
                on_date=on_date,
                date_from=date_from,
                date_to=date_to,
                recent_meeting=recent_meeting,
                as_of=as_of,
                today=today,
                request_timeout=request_timeout,
                retries=retries,
                concurrency=concurrency,
                time_budget=time_budget,
            )

    def get_final_combination_odds(
        self,
        race_id: str,
        bet_types: str | list[str] | None = None,
        *,
        fetch_mode: str | None = None,
        expect_date: date | None = None,
        expect_venue: str | None = None,
    ) -> FinalRaceOdds:
        """Final wide, umaren, and sanrenpuku odds for a past race.

        Prices stay null unless the result is confirmed and complete.
        ``html`` does not open a browser. ``headless`` and ``auto`` may.
        A 403 or a login wall stops the page chain.
        """
        if note := jra_only_command_block(race_id):
            return _nar_final_odds_block(race_id, note)
        chosen = fetch_mode if fetch_mode in {"html", "headless", "auto"} else self.fetch_mode
        mode = cast(Literal["html", "headless", "auto"], chosen)
        headless: Literal["auto", "off"] = "off" if mode == "html" else "auto"
        with FinalOddsService(fetch_mode=mode, headless_render=headless) as service:
            snapshot = service.get(race_id, bet_types)
        return self._annotate_race_id(
            snapshot, race_id, expect_date=expect_date, expect_venue=expect_venue
        )

    def get_race_odds(
        self,
        race_id: str,
        bet_types: str | list[str] | None = "win",
        prefer: str = "live",
        *,
        fetch_mode: str | None = None,
        expect_date: date | None = None,
        expect_venue: str | None = None,
    ) -> RaceOdds:
        """Get win, wide, umaren, and sanrenpuku odds quotes for EV."""
        if note := jra_only_command_block(race_id):
            return _nar_odds_block(race_id, note, prefer)
        with self._using(fetch_mode):
            snapshot = self._race_odds(race_id, bet_types, prefer)
        return self._annotate_race_id(
            snapshot, race_id, expect_date=expect_date, expect_venue=expect_venue
        )

    def _race_odds(
        self,
        race_id: str,
        bet_types: str | list[str] | None = "win",
        prefer: str = "live",
    ) -> RaceOdds:
        """Get win, wide, umaren, and sanrenpuku odds quotes for EV.

        Quotes stay on this object. RaceEntry.odds is not updated and is not
        the source of truth. prefer does not rewrite kind: a yoso payload is
        returned as kind=yoso even when the caller prefers live.

        prefer=live does not fall back to yoso when the market is unavailable.
        Callers that want predicted odds pass prefer=yoso themselves.
        encoding is utf-8. race_phase is pre or post when the API status says so.
        A miss returns quotes=[] and reason. Prices are not invented.

        Args:
            race_id: Race ID
            bet_types: Requested bet types. win, wide, umaren, and sanrenpuku are fetched.
            prefer: live or yoso. Stored on the snapshot, not used to relabel.

        Returns:
            RaceOdds. quotes is empty when the market has no numbers.
        """
        fetched_at = datetime.now()
        requested = _normalize_bet_types(bet_types)
        preference: OddsPrefer = "yoso" if prefer == "yoso" else "live"
        selected = _supported_bet_types(requested)
        if not selected:
            return RaceOdds(
                race_id=race_id,
                bet_types=[],
                prefer=preference,
                status="unavailable",
                reason="win odds were not requested",
                encoding=ODDS_ENCODING,
                race_phase=None,
                quotes=[],
                fetched_at=fetched_at,
            )

        try:
            snapshot = self.odds_scraper.get_race_odds(race_id, selected, fetched_at=fetched_at)
        except GATE_EXCEPTIONS as exc:
            reason = gate_reason(exc)
            logger.warning("%s", reason)
            raise
        if snapshot.status == "unavailable" and snapshot.warning is None:
            snapshot = snapshot.model_copy(update={"warning": ODDS_SKIP_WARNING})
        return snapshot.model_copy(update={"prefer": preference, "bet_types": selected})

    @property
    def training_scraper(self) -> TrainingScraper:
        """Training client. 競馬ブック and speedkeiba are not fetched."""
        if self._training_scraper is None:
            self._training_scraper = TrainingScraper()
        return self._training_scraper

    def get_horse_info(
        self,
        horse_id: str,
        *,
        before: date | None = None,
        snapshot_path: str | None = None,
    ) -> Horse | None:
        """スナップショットが読めるときは DB 由来の馬情報を返す。

        読めないときは ``None``。警告は ``horse page is not supported until the
        JRA horse page is added`` に ``datalab_unavailable`` の理由を足す。ソケットは開かない。
        """
        from backend.datalab.horse_repo import HorseRepository
        from backend.datalab.post_d import PostDStore
        from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
        from backend.utils.date_utils import tokyo_now

        path = snapshot_path if snapshot_path is not None else self.snapshot_path
        try:
            reader = open_snapshot(path)
        except DatalabUnavailable as exc:
            self._datalab_reason = exc.reason
            logger.warning("%s (datalab_unavailable: %s)", HORSE_PAGE_UNSUPPORTED, exc.reason)
            return None
        post = None
        try:
            post = PostDStore(self.post_d_path)
            repo = HorseRepository(reader, post)
            return repo.assemble_horse(horse_id, before=before or tokyo_now().date())
        except GATE_EXCEPTIONS:
            raise
        finally:
            reader.close()
            if post is not None:
                post.close()

    def get_horses_for_race(self, race_id: str) -> list[HorseBasicInfo]:
        """Get entrants with near-run history, pedigree, and running style.

        スナップショットが読めるときは、確定日以前の走、それより後の蓄積、出馬表の馬柱を
        合わせて最大 20 走にする。読めないときは出馬表の馬柱 4 走だけ（``RUNS_BEYOND_CARD``）。
        ``horse_id`` は出馬表の 10 桁登録番号。

        Args:
            race_id: Race ID

        Returns:
            List of horses with basic info
        """
        if _nar_request(race_id, None):
            return []
        reader = self._open_datalab_reader()
        if reader is None:
            return self._horses_from_card(race_id)
        from backend.datalab.horse_repo import HorseRepository
        from backend.datalab.post_d import PostDStore

        post = None
        try:
            post = PostDStore(self.post_d_path)
            try:
                race_card = self._race_card(race_id)
            except GATE_EXCEPTIONS:
                raise
            except Exception as e:
                raise_if_gate(e)
                logger.error("Failed to get horses for race %s: %s", race_id, e)
                return []
            if race_card is None or not race_card.entries:
                return []
            bias = race_card.race.track_bias or horse_track_bias()
            names = [entry.horse_name for entry in race_card.entries if entry.horse_name]
            training_by_name = {name: unavailable_training(TRAINING_FETCH_FAILED) for name in names}
            try:
                training_by_name = self.training_scraper.training_for_race(
                    race_id, race_card.race.race_name, names
                )
            except Exception as e:
                raise_if_gate(e)
                logger.error("Failed to get training for race %s: %s", race_id, e)
            repo = HorseRepository(reader, post)
            return repo.assemble_race(
                race_card.race,
                race_card.entries,
                training_by_name=training_by_name,
                bias=bias,
            )
        finally:
            reader.close()
            if post is not None:
                post.close()

    def _open_datalab_reader(self):
        """スナップショットを開く。読めなければ ``None`` で、PR-2 の馬柱だけに戻す。"""
        from backend.datalab.snapshot import DatalabUnavailable, open_snapshot

        try:
            return open_snapshot(self.snapshot_path)
        except DatalabUnavailable as exc:
            self._datalab_reason = exc.reason
            return None

    def _local_settled(self, race_id: str, *, as_of: date | None = None) -> SettledRaceResult | None:
        """境界日以前はスナップショット、以後は蓄積。公式へは、ローカルに無いときだけ進む。"""
        from backend.services.settled_lookup import lookup_settled_race

        outcome = lookup_settled_race(
            race_id,
            snapshot_path=self.snapshot_path,
            post_d_path=self.post_d_path,
            as_of=as_of,
            official=None,
            fetch_missing=False,
        )
        if outcome.result is not None:
            return outcome.result
        if outcome.reason in {"snapshot race missing", "as_of lookahead blocked"}:
            from backend.utils.date_utils import tokyo_now

            stamp = tokyo_now()
            return SettledRaceResult(
                race_id=race_id,
                fetched_at=stamp,
                source=outcome.source,
                warning=outcome.reason,
            )
        return None

    def _record_settled(self, settled: SettledRaceResult) -> SettledRaceResult:
        """確定結果を蓄積する。記録の失敗は warning にして、取得結果は返す。"""
        if settled.result_phase != "confirmed" or not settled.complete:
            return settled
        from backend.datalab.post_d import PostDStore

        try:
            store = PostDStore(self.post_d_path)
            try:
                outcome = store.record_settled(settled, None)
            finally:
                store.close()
        except GATE_EXCEPTIONS:
            raise
        except Exception as exc:
            raise_if_gate(exc)
            logger.warning("post_d record failed: %s", exc)
            note = f"post_d record failed: {exc}"
            return settled.model_copy(update={"warning": join_warnings(settled.warning, note)})
        if outcome.reason:
            return settled.model_copy(
                update={"warning": join_warnings(settled.warning, outcome.reason)}
            )
        return settled

    def _horses_from_card(self, race_id: str) -> list[HorseBasicInfo]:
        """スナップショットが無いときの出馬表だけ。PR-2 と同じ warning。"""
        horses: list[HorseBasicInfo] = []
        try:
            race_card = self._race_card(race_id)
        except GATE_EXCEPTIONS:
            raise
        except Exception as e:
            raise_if_gate(e)
            logger.error("Failed to get horses for race %s: %s", race_id, e)
            return horses
        if race_card is None or not race_card.entries:
            return horses
        bias = race_card.race.track_bias or horse_track_bias()
        names = [entry.horse_name for entry in race_card.entries if entry.horse_name]
        training_by_name = {name: unavailable_training(TRAINING_FETCH_FAILED) for name in names}
        try:
            training_by_name = self.training_scraper.training_for_race(
                race_id, race_card.race.race_name, names
            )
        except Exception as e:
            raise_if_gate(e)
            logger.error("Failed to get training for race %s: %s", race_id, e)
        for entry in race_card.entries:
            if not entry.horse_id:
                continue
            performances = [_performance_from_card(start) for start in entry.past_starts]
            performances = [item for item in performances if item is not None]
            pedigree = Pedigree(
                sire=PedigreeHorse(name=entry.sire_name) if entry.sire_name else None,
                dam=PedigreeHorse(name=entry.dam_name) if entry.dam_name else None,
                damsire=PedigreeHorse(name=entry.damsire_name) if entry.damsire_name else None,
                source="jra_html" if entry.sire_name or entry.dam_name else None,
                warning=None
                if entry.sire_name and entry.dam_name
                else "pedigree not on the race card",
            )
            horses.append(
                HorseBasicInfo(
                    horse_id=entry.horse_id,
                    horse_name=entry.horse_name,
                    sex=entry.sex or "不明",
                    age=entry.age or 0,
                    sire_name=entry.sire_name,
                    dam_name=entry.dam_name,
                    trainer_name=entry.trainer_name,
                    recent_performances=performances,
                    source="jra_html" if performances else None,
                    fetched_at=entry.fetched_at,
                    warning=RUNS_BEYOND_CARD,
                    pedigree=pedigree,
                    track_bias=bias,
                    training=training_by_name.get(entry.horse_name),
                )
            )
        return horses

    def get_venue_schedules(self) -> list[WeeklyVenueSchedule]:
        """Get weekly schedules for all active venues.

        Returns:
            List of venue schedules
        """
        try:
            return self.jra_scraper.get_venue_schedules()
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to get venue schedules: {e}")
            return []

    def get_course_info(self, venue: str) -> Course | None:
        """Get course information for a venue.

        Args:
            venue: Venue name (e.g., "東京")

        Returns:
            Course information or None
        """
        try:
            return self.jra_scraper.get_course_info(venue)
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to get course info for {venue}: {e}")
            return None

    def get_course_conditions(self, venue: str) -> CourseCondition | None:
        """Get current course conditions.

        Args:
            venue: Venue name

        Returns:
            Course conditions or None
        """
        try:
            return self.jra_scraper.get_course_conditions(venue)
        except Exception as e:
            raise_if_gate(e)
            logger.error(f"Failed to get course conditions for {venue}: {e}")
            return None

    def get_all_course_info(self) -> list[Course]:
        """Get course information for all JRA venues.

        Returns:
            List of Course objects for all venues
        """
        courses = []
        for venue in self.jra_scraper.VENUE_CODES.keys():
            course = self.get_course_info(venue)
            if course:
                courses.append(course)
        return courses

    @property
    def day_of_bias(self) -> DayOfBiasClient:
        """Official pre-race bias client. Shares the accessD cache with JRA."""
        if self._day_of_bias is None:
            self._day_of_bias = DayOfBiasClient(self.jra_scraper)
        return self._day_of_bias

    def _attach_day_of_bias(self, card: RaceCard | None) -> RaceCard | None:
        """Fill inside/outside and pace from official pages. Misses stay null."""
        if card is None:
            return None
        try:
            publication = self.day_of_bias.publication_for(card.race)
        except Exception as e:
            raise_if_gate(e)
            logger.warning("Day-of track bias lookup failed for %s: %s", card.race.race_id, e)
            publication = fetch_failed_publication()
        current = card.race.track_bias or track_bias_from_race(card.race)
        bias = current.model_copy(
            update={
                "inside_outside": publication.inside_outside,
                "pace_bias": publication.pace_bias,
                "source": publication.source,
                "warning": publication.warning,
                "data_sufficiency": publication.data_sufficiency,
                "blocked_reason": publication.blocked_reason,
            }
        )
        race = card.race.model_copy(update={"track_bias": bias})
        return card.model_copy(update={"race": race})

    def _merge_entries(
        self, primary: list[RaceEntry], secondary: list[RaceEntry]
    ) -> list[RaceEntry]:
        """Fill blank starter fields from the secondary card.

        The same horse number is one row. When the numbers do not match,
        including when only one side has a number, the same normalized horse
        name is one row. Identifier fields already on the primary stay.
        """
        unused = list(secondary)
        merged: list[RaceEntry] = []
        for entry in primary:
            other = _take_entry(unused, entry)
            merged.append(self._fill_entry(entry, other) if other else entry)
        merged.extend(unused)
        return sorted(
            merged,
            key=lambda item: (
                item.horse_number is None,
                item.horse_number or 0,
                item.horse_name,
            ),
        )

    def _fill_entry(self, primary: RaceEntry, secondary: RaceEntry) -> RaceEntry:
        """Copy empty primary fields from the secondary entry."""
        updates: dict[str, object] = {}
        id_fields = {"horse_id", "jockey_id", "trainer_id"}
        status_fields = {"status", "status_label", "source", "fetched_at"}
        for field_name in RaceEntry.model_fields:
            if field_name in status_fields:
                continue
            if field_name in {"bracket_number", "horse_number"}:
                current = getattr(primary, field_name)
                incoming = getattr(secondary, field_name)
                if current is None and incoming is not None:
                    updates[field_name] = incoming
                continue
            current = getattr(primary, field_name)
            incoming = getattr(secondary, field_name)
            if field_name in id_fields:
                if not current and incoming:
                    updates[field_name] = incoming
                continue
            if current is None and incoming is not None:
                updates[field_name] = incoming
            elif current == "" and incoming:
                updates[field_name] = incoming
        if secondary.status is not None:
            updates["status"] = secondary.status
            updates["status_label"] = secondary.status_label
            updates["source"] = secondary.source
            updates["fetched_at"] = secondary.fetched_at
        return primary.model_copy(update=updates)

    def _merge_race_info(self, race1: Race, race2: Race) -> Race:
        """Merge race information from two sources.

        Prefers non-empty values, with race2 taking precedence for conflicts.

        Args:
            race1: First race (usually from JRA)
            race2: Second race (usually from netkeiba)

        Returns:
            Merged race
        """
        return Race(
            race_id=race1.race_id,
            race_name=(
                race2.race_name if len(race2.race_name) > len(race1.race_name) else race1.race_name
            ),
            race_number=race1.race_number,
            race_date=race1.race_date,
            post_time=race2.post_time or race1.post_time,
            post_time_source=(
                race2.post_time_source if race2.post_time else race1.post_time_source
            ),
            post_time_fetched_at=(
                race2.post_time_fetched_at if race2.post_time else race1.post_time_fetched_at
            ),
            venue=race1.venue,
            venue_code=race1.venue_code or race2.venue_code,
            round_number=race1.round_number or race2.round_number,
            day_number=race1.day_number or race2.day_number,
            distance=race2.distance if race2.distance > 0 else race1.distance,
            track_type=race2.track_type if race2.track_type != "不明" else race1.track_type,
            direction=race2.direction or race1.direction,
            track_condition=race2.track_condition or race1.track_condition,
            weather=race2.weather or race1.weather,
            race_class=race2.race_class or race1.race_class,
            race_grade=race2.race_grade or race1.race_grade,
            age_condition=race2.age_condition or race1.age_condition,
            sex_condition=race2.sex_condition or race1.sex_condition,
            weight_condition=race2.weight_condition or race1.weight_condition,
            prize_money=race2.prize_money or race1.prize_money,
            entry_count=race2.entry_count or race1.entry_count,
        )

    def close(self) -> None:
        """Close all scrapers and release resources."""
        if self._jra_scraper:
            self._jra_scraper.close()
            self._jra_scraper = None
        if self._results is not None and hasattr(self._results, "close"):
            self._results.close()
            self._results = None
        if self._odds_scraper:
            self._odds_scraper.close()
            self._odds_scraper = None
        if self._training_scraper:
            self._training_scraper.close()
            self._training_scraper = None
        close_shared()

    @contextmanager
    def _using(self, fetch_mode: str | None) -> Iterator[None]:
        """Apply one JRA fetch mode for the duration of a call."""
        chosen = fetch_mode if fetch_mode in {"html", "headless", "auto"} else self.fetch_mode
        previous = self.fetch_mode
        previous_jra = getattr(self._jra_scraper, "fetch_mode", None)
        self.fetch_mode = chosen
        if self._jra_scraper is not None and hasattr(self._jra_scraper, "fetch_mode"):
            self._jra_scraper.fetch_mode = chosen  # type: ignore[assignment]
        try:
            yield
        finally:
            self.fetch_mode = previous
            if previous_jra is not None and hasattr(self._jra_scraper, "fetch_mode"):
                self._jra_scraper.fetch_mode = previous_jra  # type: ignore[assignment]

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()
        return False


def _recent_runs_from_fetch(
    fetched: object,
) -> tuple[list, int, bool | None, str | None, datetime | None, str | None]:
    """Read a public-run payload. A bare list has no login or source metadata."""
    if isinstance(fetched, list):
        return fetched, len(fetched), None, None, None, None
    performances = getattr(fetched, "performances", None)
    if not isinstance(performances, list):
        return [], 0, None, None, None, None
    runs_fetched = getattr(fetched, "runs_fetched", None)
    count = runs_fetched if isinstance(runs_fetched, int) else len(performances)
    login = getattr(fetched, "login_required_for_more", None)
    source = getattr(fetched, "source", None)
    fetched_at = getattr(fetched, "fetched_at", None)
    warning = getattr(fetched, "warning", None)
    return (
        performances,
        count,
        login if isinstance(login, bool) or login is None else None,
        source if isinstance(source, str) or source is None else None,
        fetched_at if isinstance(fetched_at, datetime) else None,
        warning if isinstance(warning, str) or warning is None else None,
    )


def _supported_bet_types(requested: list[str]) -> list[BetType]:
    """Keep win, wide, umaren, and sanrenpuku in the caller's order."""
    selected: list[BetType] = []
    for name in requested:
        if name == "win" or name == "wide" or name == "umaren" or name == "sanrenpuku":
            selected.append(name)
    return selected


def _merge_odds_snapshots(
    race_id: str,
    bet_types: list[BetType],
    preference: OddsPrefer,
    fetched_at: datetime,
    snapshots: list[RaceOdds],
) -> RaceOdds:
    """Combine bet types. An empty type adds no prices and does not relabel the rest."""
    quotes = [quote for snapshot in snapshots for quote in snapshot.quotes]
    race_phase = _shared_race_phase(snapshots)
    non_runners = merge_non_runners([snapshot.non_runners for snapshot in snapshots])
    warning = join_warnings(*(snapshot.warning for snapshot in snapshots))
    odds_phase, official, phase_note = _shared_odds_phase(snapshots)
    warning = join_warnings(warning, phase_note)
    if not quotes:
        return RaceOdds(
            race_id=race_id,
            bet_types=bet_types,
            prefer=preference,
            status="unavailable",
            reason=_combined_reason(bet_types, snapshots),
            encoding=ODDS_ENCODING,
            race_phase=race_phase,
            odds_phase=odds_phase,
            is_official_market=official,
            quotes=[],
            non_runners=non_runners,
            warning=warning,
            fetched_at=fetched_at,
        )
    status: OddsStatus = "yoso" if all(quote.kind == "yoso" for quote in quotes) else "live"
    return RaceOdds(
        race_id=race_id,
        bet_types=bet_types,
        prefer=preference,
        status=status,
        reason=None,
        encoding=ODDS_ENCODING,
        race_phase=race_phase,
        odds_phase=odds_phase,
        is_official_market=official,
        quotes=quotes,
        non_runners=non_runners,
        warning=warning,
        fetched_at=fetched_at,
    )


def _shared_race_phase(snapshots: list[RaceOdds]) -> RacePhase | None:
    """Use the phase when every known snapshot agrees. Do not pick a side."""
    phases = {snapshot.race_phase for snapshot in snapshots if snapshot.race_phase is not None}
    if len(phases) == 1:
        return next(iter(phases))
    return None


def _shared_odds_phase(
    snapshots: list[RaceOdds],
) -> tuple[str | None, bool | None, str | None]:
    """One odds_phase when every snapshot that named one agrees.

    A disagreement is null and a warning. ``is_official_market`` follows the
    same rule. A missing flag is not filled from the other bet type.
    """
    phases = {snapshot.odds_phase for snapshot in snapshots if snapshot.odds_phase is not None}
    officials = {
        snapshot.is_official_market
        for snapshot in snapshots
        if snapshot.is_official_market is not None
    }
    note = None
    phase = next(iter(phases)) if len(phases) == 1 else None
    official = next(iter(officials)) if len(officials) == 1 else None
    if len(phases) > 1 or len(officials) > 1:
        note = "odds phase sources disagree"
        phase = None
        official = None
    return phase, official, note


def _combined_reason(bet_types: list[BetType], snapshots: list[RaceOdds]) -> str:
    """Join empty-market reasons. A single snapshot keeps the API reason."""
    if len(snapshots) == 1:
        return snapshots[0].reason or "odds unavailable"
    parts: list[str] = []
    for bet_type, snapshot in zip(bet_types, snapshots, strict=True):
        if snapshot.quotes:
            continue
        parts.append(f"{bet_type}: {snapshot.reason or 'odds unavailable'}")
    return "; ".join(parts) or "odds unavailable"


def _normalize_bet_types(bet_types: str | list[str] | None) -> list[str]:
    """Split comma-separated bet types. Default is win."""
    if bet_types is None:
        return ["win"]
    raw_items = [bet_types] if isinstance(bet_types, str) else list(bet_types)
    names: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            name = part.strip().lower()
            if name and name not in names:
                names.append(name)
    return names or ["win"]


def _entry_name_key(name: str | None) -> str:
    """Horse name with spaces removed. Full-width letters fold to ASCII."""
    if not name:
        return ""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", name))


def _take_entry(unused: list[RaceEntry], entry: RaceEntry) -> RaceEntry | None:
    """Remove the secondary row for this horse. Number first, then the name."""
    if entry.horse_number is not None:
        for index, other in enumerate(unused):
            if other.horse_number == entry.horse_number:
                return unused.pop(index)
    key = _entry_name_key(entry.horse_name)
    if not key:
        return None
    matches = [
        index for index, other in enumerate(unused) if _entry_name_key(other.horse_name) == key
    ]
    if len(matches) != 1:
        return None
    return unused.pop(matches[0])


def _drop_warning(warning: str | None, text: str) -> str | None:
    if not warning:
        return None
    parts = [part for part in warning.split("; ") if part != text]
    return "; ".join(parts) or None


def _unavailable_card(race_id: str, warning: str) -> RaceCard:
    parsed = parse_meeting_race_id(race_id)
    return RaceCard(
        race=Race(
            race_id=race_id,
            race_name="",
            race_number=parsed.race_number or 1,
            race_date=parsed.race_date or date(1970, 1, 1),
            venue=parsed.venue or "不明",
            venue_code=parsed.venue_code,
            distance=0,
            track_type="不明",
        ),
        entries=[],
        warning=warning,
    )


def _unsupported_nar_card(race_id: str) -> RaceCard:
    """南関 is not fetched. No network."""
    return _unavailable_card(race_id, NAR_UNSUPPORTED)


def _unsupported_nar_result(race_id: str) -> SettledRaceResult:
    from backend.utils.date_utils import tokyo_now

    parsed = parse_meeting_race_id(race_id)
    return SettledRaceResult(
        race_id=race_id,
        race_date=parsed.race_date,
        venue=parsed.venue,
        fetched_at=tokyo_now(),
        complete=False,
        results=[],
        payouts=[],
        warning=NAR_UNSUPPORTED,
    )


def _nar_odds_block(race_id: str, note: str, prefer: str) -> RaceOdds:
    from backend.utils.date_utils import tokyo_now

    preference: OddsPrefer = "yoso" if prefer == "yoso" else "live"
    return RaceOdds(
        race_id=race_id,
        bet_types=[],
        prefer=preference,
        status="unavailable",
        reason=note,
        encoding=ODDS_ENCODING,
        quotes=[],
        warning=note,
        fetched_at=tokyo_now(),
    )


def _nar_final_odds_block(race_id: str, note: str) -> FinalRaceOdds:
    from backend.utils.date_utils import tokyo_now

    return FinalRaceOdds(
        race_id=race_id,
        bet_types=[],
        prefer="live",
        status="unavailable",
        reason=note,
        encoding=ODDS_ENCODING,
        quotes=[],
        warning=note,
        fetched_at=tokyo_now(),
        odds_final=False,
        payouts=[],
    )


def _nar_history_block(note: str) -> HistoricalBatch:
    from backend.utils.date_utils import tokyo_now

    return HistoricalBatch(fetched_at=tokyo_now(), warning=note)


def _nar_request(race_id: str, circuit: str | None) -> bool:
    """南関 ids and an explicit nar circuit are unsupported. Nothing is fetched."""
    if circuit == "nar":
        return True
    if circuit == "jra":
        return False
    return parse_meeting_race_id(race_id).kind in {"nar", "nar_unsupported"}


def _stamp_nar_expectation(model: Any, expect_date: date | None, expect_venue: str | None) -> Any:
    """Compare an optional caller date and venue. Do not open the JRA race list."""
    if model is None or not hasattr(model, "model_copy"):
        return model
    actual_date = getattr(model, "race_date", None)
    actual_venue = getattr(model, "venue", None)
    race = getattr(model, "race", None)
    if race is not None:
        if actual_date is None:
            actual_date = getattr(race, "race_date", None)
        if actual_venue is None:
            actual_venue = getattr(race, "venue", None)
    notes: list[str] = []
    if expect_date is not None and actual_date is not None and actual_date != expect_date:
        notes.append(f"date requested={expect_date.isoformat()} page={actual_date.isoformat()}")
    if expect_venue and actual_venue and actual_venue != "不明" and actual_venue != expect_venue:
        notes.append(f"venue requested={expect_venue} page={actual_venue}")
    if not notes:
        return model
    current = getattr(model, "warning", None)
    note = "race id does not match the request: " + "; ".join(notes)
    return model.model_copy(update={"warning": join_warnings(current, note)})  # type: ignore[attr-defined, no-any-return]


def _race_id_note(
    results: object,
    race_id: str,
    meeting: date | None,
    venue: str | None,
) -> str | None:
    """Warn when the id is not on that day's JRA list. No date means a shape check only."""
    from backend.scrapers.race_ids import parse_race_id
    from backend.services.race_id_service import RaceIdService

    if meeting is None and not venue:
        if parse_race_id(race_id).kind is None:
            return "race id was not a JRA id"
        return None
    service = RaceIdService(results)  # type: ignore[arg-type]
    return service.mismatch(race_id, meeting, venue)


def _results_from_settled(settled: SettledRaceResult) -> list[RaceResult]:
    rows: list[RaceResult] = []
    for finisher in settled.results:
        if (
            finisher.horse_number is None
            or finisher.bracket_number is None
            or not finisher.horse_name
        ):
            continue
        rows.append(
            RaceResult(
                rank=finisher.rank,
                bracket_number=finisher.bracket_number,
                horse_number=finisher.horse_number,
                horse_name=finisher.horse_name,
                horse_id=finisher.horse_id,
                finish_time=finisher.finish_time,
                margin=finisher.margin,
                passing_order=finisher.passing_order,
                last_3f=finisher.last_3f,
                jockey_name=finisher.jockey_name,
                odds=finisher.odds,
                popularity=finisher.popularity,
            )
        )
    return rows


def _performance_from_card(start: object) -> HorsePerformance | None:
    from backend.models.race import CardPastStart

    if not isinstance(start, CardPastStart) or start.race_date is None or not start.venue:
        return None
    return HorsePerformance(
        race_date=start.race_date,
        race_name=start.race_name or "",
        venue=start.venue,
        distance=start.distance,
        track_type=start.track_type,
        track_condition=start.track_condition,
        entry_count=start.entry_count,
        horse_number=start.horse_number,
        rank=start.rank,
        popularity=start.popularity,
        jockey_name=start.jockey_name,
        weight=start.weight,
        horse_weight=start.horse_weight,
        finish_time=start.finish_time,
        margin=start.margin,
        passing_order=start.passing_order,
        last_3f=start.last_3f,
    )
