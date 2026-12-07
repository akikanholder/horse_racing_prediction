"""Final combination odds for one past race.

Wide, umaren, and sanrenpuku from JRA accessO. A price is final only when
the settled accessS result is confirmed and complete and the odds page says
最終オッズ. Races older than the recent odds menu are
``final_odds_unavailable``. Payouts still come from the result page.
Prices are not invented from payouts.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal

from backend.models.odds import ODDS_ENCODING, BetType, FinalRaceOdds
from backend.models.race import RacePayout, SettledRaceResult
from backend.scrapers.final_odds import FINAL_ODDS_NOT_SETTLED
from backend.scrapers.jra_headless import close_shared
from backend.scrapers.jra_odds import FINAL_ODDS_UNAVAILABLE, ODDS_SKIP_WARNING, JRAOddsScraper
from backend.scrapers.jra_results import JRAResultScraper
from backend.scrapers.page_cache import CachingHTTPClient, default_page_cache_dir
from backend.scrapers.runner_status import join_warnings
from backend.utils.date_utils import tokyo_now

logger = logging.getLogger(__name__)

_COMBO_TYPES: tuple[BetType, ...] = ("wide", "umaren", "sanrenpuku")
_PAYOUT_LABELS: dict[BetType, frozenset[str]] = {
    "wide": frozenset({"ワイド"}),
    "umaren": frozenset({"馬連"}),
    "sanrenpuku": frozenset({"3連複", "三連複"}),
}
PAYOUT_MISSING = "confirmed payout was not on the result"


class FinalOddsService:
    """Read final wide, umaren, and sanrenpuku odds for one race id."""

    def __init__(
        self,
        *,
        results: JRAResultScraper | None = None,
        odds: JRAOddsScraper | None = None,
        http: CachingHTTPClient | None = None,
        headless_render: str = "off",
        fetch_mode: str = "html",
    ):
        del headless_render, fetch_mode
        self._owns_clients = results is None and odds is None
        self.http = http
        if self._owns_clients:
            self.http = CachingHTTPClient(default_page_cache_dir(), min_request_interval=1.5)
            self.results = JRAResultScraper(self.http)
            self.odds = JRAOddsScraper(self.http)
        else:
            if results is None or odds is None:
                raise ValueError("results and odds are passed together")
            self.results = results
            self.odds = odds

    def close(self) -> None:
        if not self._owns_clients:
            return
        self.results.close()
        self.odds.close()
        if self.http is not None:
            self.http.close()
        close_shared()

    def __enter__(self) -> FinalOddsService:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> Literal[False]:
        self.close()
        return False

    def get(
        self,
        race_id: str,
        bet_types: str | list[str] | None = None,
    ) -> FinalRaceOdds:
        """Final combination odds. Null prices when the race is not final."""
        fetched_at = tokyo_now()
        selected = _combo_bet_types(bet_types)
        if not selected:
            return _empty(
                race_id,
                [],
                fetched_at,
                reason="combination odds were not requested",
                warning="combination odds were not requested",
            )
        settled = self.results.get_settled_race_result(race_id, fetched_at=fetched_at)
        if settled.result_phase != "confirmed" or not settled.complete:
            warning = _not_final_warning(settled)
            return _empty(
                race_id,
                selected,
                fetched_at,
                reason=warning,
                warning=warning,
                result_phase=settled.result_phase,
                complete=settled.complete,
            )
        payout_rows, payout_note = _combination_payouts(settled, selected)
        snapshot = self.odds.get_race_odds(
            race_id, selected, fetched_at=fetched_at, final_only=True
        )
        if snapshot.status == "unavailable" or not snapshot.quotes:
            reason = snapshot.reason or FINAL_ODDS_UNAVAILABLE
            return _empty(
                race_id,
                selected,
                fetched_at,
                reason=reason,
                warning=join_warnings(reason, ODDS_SKIP_WARNING, payout_note),
                result_phase="confirmed",
                complete=True,
                payouts=payout_rows,
            )
        return FinalRaceOdds(
            race_id=race_id,
            bet_types=selected,
            prefer="live",
            status="result",
            reason=None,
            encoding=ODDS_ENCODING,
            race_phase="post",
            odds_phase="final",
            is_official_market=True,
            result_phase="confirmed",
            complete=True,
            odds_final=True,
            quotes=list(snapshot.quotes),
            non_runners=snapshot.non_runners,
            payouts=payout_rows,
            warning=join_warnings(snapshot.warning, payout_note),
            fetched_at=fetched_at,
        )


def _combo_bet_types(bet_types: str | list[str] | None) -> list[BetType]:
    if bet_types is None:
        return list(_COMBO_TYPES)
    raw: list[BetType] = []
    items = [bet_types] if isinstance(bet_types, str) else list(bet_types)
    for item in items:
        for part in str(item).split(","):
            name = part.strip().lower()
            if name not in {"wide", "umaren", "sanrenpuku"}:
                continue
            if name not in raw:
                raw.append(name)  # type: ignore[arg-type]
    return raw


def _combination_payouts(
    settled: SettledRaceResult,
    selected: list[BetType],
) -> tuple[list[RacePayout], str | None]:
    rows = [
        row
        for row in settled.payouts
        if any(row.bet_type in _PAYOUT_LABELS[bet_type] for bet_type in selected)
    ]
    present = {row.bet_type for row in rows}
    missing = [bet_type for bet_type in selected if not (present & _PAYOUT_LABELS[bet_type])]
    if not missing:
        return rows, None
    return rows, f"{PAYOUT_MISSING}: {', '.join(missing)}"


def _not_final_warning(settled: SettledRaceResult) -> str:
    if settled.result_phase == "provisional":
        return "result phase is provisional"
    if settled.warning:
        return settled.warning
    if not settled.complete:
        return "race result is not complete"
    if settled.result_phase is None:
        return "result phase was not on the page"
    return FINAL_ODDS_NOT_SETTLED


def _empty(
    race_id: str,
    bet_types: list[BetType],
    fetched_at: datetime,
    *,
    reason: str | None,
    warning: str | None,
    result_phase: Literal["provisional", "confirmed"] | None = None,
    complete: bool | None = None,
    payouts: list[RacePayout] | None = None,
) -> FinalRaceOdds:
    return FinalRaceOdds(
        race_id=race_id,
        bet_types=bet_types,
        prefer="live",
        status="unavailable",
        reason=reason,
        encoding=ODDS_ENCODING,
        race_phase=None,
        odds_phase=None,
        is_official_market=None,
        result_phase=result_phase,
        complete=complete,
        odds_final=False,
        quotes=[],
        non_runners=None,
        payouts=list(payouts or []),
        warning=warning,
        fetched_at=fetched_at,
    )
