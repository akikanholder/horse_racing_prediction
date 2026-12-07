"""JRA HistoricalService and FinalOddsService, and gate exceptions on fetch paths.

計算は JRA の結果モデルとオッズ引用を直接組む。netkeiba の HTML も API も使わない。
"""

from datetime import date, datetime

import pytest

from backend.cli import _fetch_final_win_odds
from backend.models.odds import OddsQuote, RaceOdds
from backend.models.race import Race, RaceCard, RacePayout, SettledFinisher, SettledRaceResult
from backend.scrapers.jra_headless import HeadlessTransport
from backend.scrapers.jra_odds import FINAL_ODDS_UNAVAILABLE
from backend.scrapers.jra_results import HISTORY_BEYOND_MENU
from backend.services.csv_export_service import CsvExportService
from backend.services.final_odds_service import FinalOddsService
from backend.services.historical_service import HistoricalService
from backend.services.race_service import RaceService
from backend.utils.host_policy import HostCooldown, HostStopped

FETCHED = datetime(2026, 5, 4, 16, 0, 0)
DAY = date(2026, 5, 4)
TURF_ID = "202605040711"
DIRT_ID = "202605040712"
JUMP_ID = "202605040701"
OTHER_ID = "202605040211"


class _Results:
    def __init__(self, races: list[Race], settled: dict[str, SettledRaceResult | Exception]):
        self.races = races
        self.settled = settled
        self.listed: list[date] = []
        self.fetched: list[str] = []

    def list_races(self, day: date) -> list[Race]:
        self.listed.append(day)
        boom = self.settled.get("__list__")
        if isinstance(boom, Exception):
            raise boom
        return [race for race in self.races if race.race_date == day]

    def get_settled_race_result(self, race_id: str, fetched_at: datetime | None = None):
        del fetched_at
        self.fetched.append(race_id)
        value = self.settled[race_id]
        if isinstance(value, Exception):
            raise value
        return value

    def close(self) -> None:
        return None


class _Odds:
    def __init__(self, snapshots: dict[str, RaceOdds | Exception]):
        self.snapshots = snapshots
        self.calls: list[tuple[str, bool]] = []

    def get_race_odds(self, race_id, bet_types, fetched_at=None, final_only=False):
        del bet_types, fetched_at
        self.calls.append((race_id, final_only))
        value = self.snapshots[race_id]
        if isinstance(value, Exception):
            raise value
        return value

    def close(self) -> None:
        return None


def _race(race_id: str, venue: str, surface: str, *, day: date = DAY, number: int = 11) -> Race:
    return Race(
        race_id=race_id,
        race_name="テスト",
        race_number=number,
        race_date=day,
        venue=venue,
        distance=1600,
        track_type=surface,
    )


def _settled(
    race_id: str,
    surface: str,
    *,
    phase: str = "confirmed",
    complete: bool = True,
    venue: str = "東京",
    warning: str | None = None,
    payouts: list[RacePayout] | None = None,
) -> SettledRaceResult:
    return SettledRaceResult(
        race_id=race_id,
        race_date=DAY,
        venue=venue,
        distance=1600,
        track_type=surface,
        track_condition="良",
        race_class="OP",
        entry_count=1,
        fetched_at=FETCHED,
        source="jra_html",
        complete=complete,
        result_phase=phase,  # type: ignore[arg-type]
        results=[
            SettledFinisher(
                rank=1,
                status="finished",
                horse_number=1,
                horse_name="テストホース",
            )
        ],
        payouts=payouts or [],
        warning=warning,
    )


def _quote(race_id: str) -> OddsQuote:
    return OddsQuote(
        race_id=race_id,
        bet_type="wide",
        combination="1-2",
        odds_min=1.2,
        odds_max=1.5,
        source="jra_html",
        kind="live",
        fetched_at=FETCHED,
    )


def _snapshot(race_id: str, *, quotes: list[OddsQuote] | None = None) -> RaceOdds:
    rows = quotes if quotes is not None else [_quote(race_id)]
    if not rows:
        return RaceOdds(
            race_id=race_id,
            status="unavailable",
            reason=FINAL_ODDS_UNAVAILABLE,
            fetched_at=FETCHED,
        )
    return RaceOdds(
        race_id=race_id,
        status="result",
        race_phase="post",
        odds_phase="final",
        is_official_market=True,
        quotes=rows,
        fetched_at=FETCHED,
    )


def _history(results: _Results, odds: _Odds) -> HistoricalService:
    return HistoricalService(
        results=results, odds=odds, delay_seconds=0, sleeper=lambda _seconds: None
    )  # type: ignore[arg-type]


def _payout() -> RacePayout:
    return RacePayout(bet_type="ワイド", combination="1-2", payout=480, source="jra_html")


def test_dates_before_2025_are_not_fetched():
    results = _Results([], {})
    odds = _Odds({})
    batch = _history(results, odds).get(on_date=date(2024, 12, 31))
    assert results.listed == []
    assert odds.calls == []
    assert batch.races == []
    assert batch.warning == "historical races start in 2025"


def test_span_before_2025_starts_at_the_first_supported_day():
    results = _Results([], {})
    batch = _history(results, _Odds({})).get(date_from=date(2024, 12, 30), date_to=date(2025, 1, 1))
    assert results.listed == [date(2025, 1, 1)]
    assert batch.warning is not None
    assert "historical races start in 2025" in batch.warning


def test_jump_races_and_other_venues_are_not_opened():
    races = [
        _race(TURF_ID, "東京", "芝", number=11),
        _race(JUMP_ID, "東京", "障害", number=1),
        _race(OTHER_ID, "函館", "芝", number=11),
    ]
    settled = {TURF_ID: _settled(TURF_ID, "芝")}
    results = _Results(races, settled)
    odds = _Odds({TURF_ID: _snapshot(TURF_ID)})
    batch = _history(results, odds).get(on_date=DAY, venues=["東京"])
    assert results.fetched == [TURF_ID]
    assert odds.calls == [(TURF_ID, True)]
    assert [race.race_id for race in batch.races] == [TURF_ID]
    assert batch.races[0].in_scope is True
    assert batch.races[0].odds_final is True
    assert batch.races[0].final_odds[0].source == "jra_html"


def test_priority_venues_skip_the_rest():
    races = [
        _race(TURF_ID, "東京", "芝", number=11),
        _race(OTHER_ID, "函館", "芝", number=12),
    ]
    results = _Results(races, {TURF_ID: _settled(TURF_ID, "芝")})
    batch = _history(results, _Odds({TURF_ID: _snapshot(TURF_ID)})).get(
        on_date=DAY, priority_venues=True
    )
    assert results.fetched == [TURF_ID]
    assert batch.venues == ["東京", "京都", "中山", "阪神"]


def test_provisional_result_does_not_ask_for_final_odds():
    results = _Results(
        [_race(TURF_ID, "東京", "芝")],
        {TURF_ID: _settled(TURF_ID, "芝", phase="provisional", complete=False)},
    )
    odds = _Odds({TURF_ID: _snapshot(TURF_ID)})
    batch = _history(results, odds).get(on_date=DAY)
    assert odds.calls == []
    assert batch.races[0].odds_final is False
    assert batch.races[0].final_odds is None
    assert "not confirmed" in (batch.races[0].warning or "")


def test_confirmed_race_without_a_final_menu_keeps_the_payout():
    payout = _payout()
    results = _Results(
        [_race(TURF_ID, "東京", "芝")],
        {TURF_ID: _settled(TURF_ID, "芝", payouts=[payout])},
    )
    odds = _Odds({TURF_ID: _snapshot(TURF_ID, quotes=[])})
    batch = _history(results, odds).get(on_date=DAY)
    race = batch.races[0]
    assert odds.calls == [(TURF_ID, True)]
    assert race.odds_final is False
    assert race.final_odds is None
    assert FINAL_ODDS_UNAVAILABLE in (race.warning or "")
    assert race.result.payouts == [payout]


def test_history_beyond_the_menu_does_not_open_odds():
    results = _Results(
        [_race(TURF_ID, "東京", "芝")],
        {TURF_ID: _settled(TURF_ID, "芝", warning=HISTORY_BEYOND_MENU)},
    )
    odds = _Odds({})
    batch = _history(results, odds).get(on_date=DAY)
    assert odds.calls == []
    assert batch.races[0].odds_final is False
    assert FINAL_ODDS_UNAVAILABLE in (batch.races[0].warning or "")


def test_export_splits_in_scope_races_by_surface(tmp_path):
    races = [
        _race(TURF_ID, "東京", "芝", number=11),
        _race(DIRT_ID, "東京", "ダート", number=12),
    ]
    results = _Results(
        races,
        {TURF_ID: _settled(TURF_ID, "芝"), DIRT_ID: _settled(DIRT_ID, "ダート")},
    )
    odds = _Odds({TURF_ID: _snapshot(TURF_ID), DIRT_ID: _snapshot(DIRT_ID)})
    batch = _history(results, odds).get(on_date=DAY)
    exported = HistoricalService.export(batch, tmp_path, "csv")
    names = {path.rsplit("/", 1)[-1] for path in exported.paths}
    assert "runners.csv" in names
    assert "runners_芝.csv" in names
    assert "runners_ダート.csv" in names
    assert exported.race_count == 2
    turf = (tmp_path / "runners_芝.csv").read_text(encoding="utf-8")
    assert "テストホース" in turf
    assert DIRT_ID not in turf


def test_historical_list_reraises_the_gate():
    cooldown = HostCooldown("www.jra.go.jp", 1.0)
    results = _Results([_race(TURF_ID, "東京", "芝")], {"__list__": cooldown})
    with pytest.raises(HostCooldown):
        _history(results, _Odds({})).get(on_date=DAY)


def test_historical_result_and_odds_reraise_the_gate():
    stopped = HostStopped("www.jra.go.jp", "refusals")
    results = _Results([_race(TURF_ID, "東京", "芝")], {TURF_ID: stopped})
    with pytest.raises(HostStopped):
        _history(results, _Odds({})).get(on_date=DAY)

    cooldown = HostCooldown("www.jra.go.jp", 2.0)
    results = _Results(
        [_race(TURF_ID, "東京", "芝")],
        {TURF_ID: _settled(TURF_ID, "芝")},
    )
    with pytest.raises(HostCooldown):
        _history(results, _Odds({TURF_ID: cooldown})).get(on_date=DAY)


def test_final_odds_uses_a_confirmed_jra_page_and_skips_a_provisional_one():
    payout = _payout()
    confirmed = _settled(TURF_ID, "芝", payouts=[payout])
    results = _Results([], {TURF_ID: confirmed})
    odds = _Odds({TURF_ID: _snapshot(TURF_ID)})
    service = FinalOddsService(results=results, odds=odds)  # type: ignore[arg-type]
    final = service.get(TURF_ID, bet_types="wide")
    assert odds.calls == [(TURF_ID, True)]
    assert final.odds_final is True
    assert final.race_phase == "post"
    assert final.quotes[0].source == "jra_html"
    assert final.payouts == [payout]

    provisional = _Results(
        [], {TURF_ID: _settled(TURF_ID, "芝", phase="provisional", complete=False)}
    )
    fresh = _Odds({TURF_ID: _snapshot(TURF_ID)})
    skipped = FinalOddsService(results=provisional, odds=fresh).get(TURF_ID)  # type: ignore[arg-type]
    assert fresh.calls == []
    assert skipped.odds_final is False
    assert skipped.quotes == []


def test_final_odds_unavailable_keeps_the_printed_payout():
    payout = _payout()
    results = _Results([], {TURF_ID: _settled(TURF_ID, "芝", payouts=[payout])})
    odds = _Odds({TURF_ID: _snapshot(TURF_ID, quotes=[])})
    final = FinalOddsService(results=results, odds=odds).get(TURF_ID, "wide,umaren")  # type: ignore[arg-type]
    assert final.status == "unavailable"
    assert final.reason == FINAL_ODDS_UNAVAILABLE
    assert final.payouts == [payout]
    assert final.quotes == []


def test_final_odds_ignores_a_bet_type_it_does_not_price():
    results = _Results([], {})
    odds = _Odds({})
    final = FinalOddsService(results=results, odds=odds).get(TURF_ID, "win")  # type: ignore[arg-type]
    assert results.fetched == []
    assert odds.calls == []
    assert final.quotes == []
    assert final.reason == "combination odds were not requested"


def test_final_odds_reraises_the_gate():
    stopped = HostStopped("www.jra.go.jp", "refusals")
    results = _Results([], {TURF_ID: stopped})
    with pytest.raises(HostStopped):
        FinalOddsService(results=results, odds=_Odds({})).get(TURF_ID)  # type: ignore[arg-type]

    cooldown = HostCooldown("www.jra.go.jp", 3.0)
    results = _Results([], {TURF_ID: _settled(TURF_ID, "芝")})
    with pytest.raises(HostCooldown):
        FinalOddsService(results=results, odds=_Odds({TURF_ID: cooldown})).get(TURF_ID)  # type: ignore[arg-type]


class _Boom:
    def __init__(self, exc: Exception):
        self.exc = exc

    def get_weekly_race_schedule(self):
        raise self.exc

    def get_venue_schedules(self):
        raise self.exc

    def get_course_info(self, venue: str):
        raise self.exc

    def get_course_conditions(self, venue: str):
        raise self.exc

    def get_race_card(self, race_id: str):
        raise self.exc

    def list_races(self, day: date):
        raise self.exc

    def publication_for(self, race: Race):
        raise self.exc


@pytest.mark.parametrize(
    "exc", [HostCooldown("www.jra.go.jp", 4.0), HostStopped("www.jra.go.jp", "refusals")]
)
def test_race_service_fetch_reraises_the_gate(exc):
    service = RaceService()
    service._jra_scraper = _Boom(exc)  # type: ignore[assignment]
    service._results = _Boom(exc)
    service._day_of_bias = _Boom(exc)  # type: ignore[assignment]
    with pytest.raises(type(exc)):
        service.get_weekly_races()
    with pytest.raises(type(exc)):
        service.get_venue_schedules()
    with pytest.raises(type(exc)):
        service.get_course_info("東京")
    with pytest.raises(type(exc)):
        service.get_course_conditions("東京")
    with pytest.raises(type(exc)):
        service.get_race_card(TURF_ID)
    with pytest.raises(type(exc)):
        service.get_horses_for_race(TURF_ID)
    with pytest.raises(type(exc)):
        service.get_races_for_date(DAY)
    card = RaceCard(race=_race(TURF_ID, "東京", "芝"))
    with pytest.raises(type(exc)):
        service._attach_day_of_bias(card)


def test_csv_export_reraises_the_gate():
    cooldown = HostCooldown("www.jra.go.jp", 5.0)

    class _Race:
        def get_course_info(self, venue: str):
            raise cooldown

        def get_horse_info(self, horse_id: str):
            raise cooldown

    class _Track:
        def get_track_info(self, racecourse: str, date: str, merge: bool = True):
            raise HostStopped("www.jra.go.jp", "refusals")

    exporter = CsvExportService(_Race(), _Track())  # type: ignore[arg-type]
    with pytest.raises(HostCooldown):
        exporter._course_rows("東京")
    with pytest.raises(HostCooldown):
        exporter._fill_horse_details({"a": {"horse_id": "2019102437"}}, [])
    with pytest.raises(HostStopped):
        exporter._track_rows("東京", DAY)


def test_final_win_odds_cli_reraises_the_gate(monkeypatch):
    def boom(self, race_id: str):
        raise HostCooldown("www.jra.go.jp", 6.0)

    monkeypatch.setattr(RaceService, "get_settled_race_result", boom)
    with pytest.raises(HostCooldown):
        _fetch_final_win_odds(type("Args", (), {})(), [TURF_ID])


def test_headless_transport_does_not_fall_back_after_a_gate_stop():
    class _Session:
        def get(self, url, **kwargs):
            raise HostStopped("www.jra.go.jp", "refusals")

    class _Inner:
        def get(self, url, **kwargs):
            raise AssertionError("html fallback")

    transport = HeadlessTransport(_Inner(), mode_of=lambda: "headless", session=_Session())
    with pytest.raises(HostStopped):
        transport.get("https://www.jra.go.jp/JRADB/accessD.html")
