"""Past final wide, umaren, and sanrenpuku odds.

A price is final only for a confirmed complete race. 最終オッズ is that label.
The winning ticket is checked against the payout. A missing market stays null.
"""

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from fastapi.testclient import TestClient

from backend.cli import main as cli_main
from backend.main import app
from backend.models.odds import FinalRaceOdds, OddsQuote
from backend.scrapers.final_odds import (
    PublicOddsPages,
    page_says_final_odds,
    parse_confirmed_odds,
    payout_matches_quote,
)
from backend.scrapers.page_fallback import (
    FetchedBody,
    headless_browser_installed,
)
from backend.services.race_service import RaceService

FIXTURES = Path(__file__).parent / "fixtures"
RACE_ID = "202502020101"
TOKYO = ZoneInfo("Asia/Tokyo")
FETCHED = datetime(2026, 10, 12, 9, 0, tzinfo=TOKYO)
_CLOCK = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")


def _prices(snapshot: FinalRaceOdds) -> str:
    """JSON with clocks removed, so a timestamp like 41.140 cannot look like odds 1.1."""
    return _CLOCK.sub("", snapshot.model_dump_json())


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _page(body: str, source: str = "jra_html") -> FetchedBody:
    return FetchedBody(
        body=body,
        source=source,
        fetched_at=FETCHED,
        url="https://www.jra.go.jp/odds",
    )


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"http {status}", response=response)


def _runner(rank: str, number: int, name: str) -> str:
    return (
        "<tr class='HorseList'>"
        f"<td class='Result_Num'><div class='Rank'>{rank}</div></td>"
        f"<td><div>1</div></td><td><div>{number}</div></td>"
        f"<td class='Horse_Info'><a href='https://db.netkeiba.com/horse/{number:010d}'>{name}</a></td>"
        "<td><span class='JockeyWeight'>55.0</span></td><td>騎手</td><td>1:10.0</td><td></td>"
        f"<td>1</td><td>3.4</td><td></td><td></td></tr>"
    )


def _payout_row(
    label: str, groups: list[tuple[str, ...]], amounts: list[int], pops: list[int]
) -> str:
    combos = "".join("<ul>" + "".join(f"<li>{n}</li>" for n in group) + "</ul>" for group in groups)
    yen = "".join(f"<span>{amount}円</span>" for amount in amounts)
    ninki = "".join(f"<span>{pop}人気</span>" for pop in pops)
    return (
        f"<tr><th>{label}</th><td class='Result'>{combos}</td>"
        f"<td class='Payout'>{yen}</td><td class='Ninki'>{ninki}</td></tr>"
    )


def _matching_payouts(umaren_yen: int = 1240) -> str:
    return "".join(
        [
            _payout_row("ワイド", [("1", "3"), ("1", "5"), ("3", "5")], [280, 500, 610], [2, 8, 9]),
            _payout_row("馬連", [("1", "3")], [umaren_yen], [4]),
            _payout_row("3連複", [("1", "3", "5")], [4060], [6]),
        ]
    )


def _result_html(
    *,
    phase: str = "確定",
    heads: int = 4,
    rows: str | None = None,
    payouts: str | None = None,
) -> str:
    body_rows = rows or "".join(
        [
            _runner("1", 1, "アルファ"),
            _runner("2", 3, "ベータ"),
            _runner("3", 5, "ガンマ"),
            _runner("取消", 2, "デルタ"),
        ]
    )
    money = _matching_payouts() if payouts is None else payouts
    return f"""<!DOCTYPE html><html><head><title>テスト | 2025年2月2日 東京1R</title></head><body>
<div class="RaceList_Date"><dl id="RaceList_DateList"><dd class="Active">
<a href="../top/race_list.html?kaisai_date=20250202">2月2日</a></dd></dl></div>
<div class="RaceList_Item02">
<h1 class="RaceName">平地戦</h1>
<p class="RaceResultState">{phase}</p>
<div class="RaceData01"><span>芝1600m</span> / 天候:晴 <span class="Item03">/ 馬場:良</span></div>
<div class="RaceData02"><span>1回</span><span>東京</span><span>2日目</span>
<span>オープン</span><span>{heads}頭</span></div>
</div>
<table summary="全着順"><tr>
<th>着順</th><th>枠</th><th>馬番</th><th>馬名</th><th>斤量</th><th>騎手</th>
<th>タイム</th><th>着差</th><th>人気</th><th>単勝オッズ</th><th>後3F</th><th>コーナー通過順</th>
</tr>
{body_rows}
</table>
<table class="Payout_Detail_Table">{money}</table>
</body></html>"""


def _wide_only_html() -> str:
    return """<!DOCTYPE html><html><head><title>最終オッズ</title></head><body>
<h1>最終オッズ</h1>
<table id="wide">
<tr data-combination="1-3" data-popularity="2"><td>1-3</td><td class="odds">2.2-3.5</td></tr>
</table>
</body></html>"""


def _shell(api_type: str) -> str:
    url = f"https://race.netkeiba.com/api/api_get_jra_odds.html?race_id={RACE_ID}&type={api_type}"
    return (
        "<!DOCTYPE html><html><head><title>オッズ</title></head><body>"
        f"<script>var config = {{ url: '{url}' }};</script>"
        "<p>読み込み中</p></body></html>"
    )


def _api_body(key: str, combos: dict[str, list[str]], official: str = "2025-02-02 15:40:00") -> str:
    return json.dumps(
        {
            "status": "result",
            "data": {"official_datetime": official, "odds": {key: combos}},
            "reason": "",
        },
        ensure_ascii=False,
    )


def _query_type(url: str) -> str:
    values = parse_qs(urlparse(url).query).get("type") or []
    return values[0] if values else ""


class _Router:
    """Result HTML, then an odds page or the API that page names."""

    def __init__(
        self,
        result_html: str,
        *,
        odds_html: str | None = None,
        api: dict[str, str] | None = None,
        result_error: Exception | None = None,
        odds_error: Exception | None = None,
    ):
        self.result_html = result_html
        self.odds_html = odds_html
        self.api = api or {}
        self.result_error = result_error
        self.odds_error = odds_error
        self.gets: list[str] = []
        self.params: list[dict | None] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.gets.append(url)
        self.params.append(params)
        if "result.html" in url:
            if self.result_error is not None:
                raise self.result_error
            return self.result_html
        if "api_get_jra_odds.html" in url:
            kind = _query_type(url) or str((params or {}).get("type") or "")
            if kind not in self.api:
                return '{"status":"middle","data":""}'
            return self.api[kind]
        if "odds/index.html" in url:
            if self.odds_error is not None:
                raise self.odds_error
            if self.odds_html is not None:
                return self.odds_html
            kind = str((params or {}).get("type") or "")
            return _shell({"b5": "5", "b4": "4", "b7": "7"}[kind])
        raise AssertionError(url)

    def post(self, url, data=None, headers=None, encoding=None):
        raise requests.RequestException("jra payout unreachable")

    def close(self) -> None:
        return None


class _Jra:
    def __init__(self, pages: PublicOddsPages):
        self.pages = pages
        self.calls: list[str] = []

    def fetch_odds_pages(self, race_id, fetched_at=None):
        self.calls.append(race_id)
        return self.pages

    def close(self) -> None:
        return None


class _Headless:
    def __init__(self, html: str):
        self.html = html
        self.calls: list[str] = []

    def __call__(self, url: str) -> str:
        self.calls.append(url)
        return self.html




def _by_key(quotes: list[OddsQuote]) -> dict[tuple[str, str], OddsQuote]:
    return {(quote.bet_type, quote.combination): quote for quote in quotes}


def _assert_final_clock(snapshot: FinalRaceOdds) -> None:
    assert snapshot.encoding == "utf-8"
    assert snapshot.fetched_at.utcoffset() == timedelta(hours=9)
    assert snapshot.fetched_at.isoformat().endswith("+09:00")
    for quote in snapshot.quotes:
        assert quote.fetched_at.utcoffset() == timedelta(hours=9)


def test_last_odds_label_is_final_and_keeps_popularity():
    assert page_says_final_odds("最終オッズ") is True
    assert page_says_final_odds("確 定 オッズ") is True
    assert page_says_final_odds("結果確定") is False
    menu = (
        "<html><body><nav><a>最終オッズ</a></nav><button>最終オッズ</button>"
        "<h1><a>最終オッズ</a></h1>"
        "<table><tr data-combination='1-3'><td class='odds'>1.1</td></tr></table>"
        "</body></html>"
    )
    assert page_says_final_odds(menu) is False
    assert parse_confirmed_odds([_page(menu)], RACE_ID).quotes == []
    heading = "<html><head><title>レース</title></head><body><h1>最終オッズ</h1></body></html>"
    assert page_says_final_odds(heading) is True
    assert page_says_final_odds("<table><tr><th>最終オッズ</th></tr></table>") is True

    parsed = parse_confirmed_odds([_page(_load("jra_last_odds.html"))], RACE_ID)
    assert parsed.confirmed is True
    by_key = _by_key(parsed.quotes)
    umaren = by_key[("umaren", "1-3")]
    assert umaren.odds == 12.4
    assert umaren.popularity == 4
    assert umaren.source == "jra_html"
    withheld = by_key[("umaren", "1-2")]
    assert withheld.odds is None
    assert withheld.withheld is True
    wide = by_key[("wide", "1-3")]
    assert wide.odds is None
    assert wide.odds_min == 2.2
    assert wide.odds_max == 3.5
    assert wide.popularity == 2
    assert by_key[("wide", "1-5")].odds_min == 4.0
    assert by_key[("wide", "3-5")].odds_max == 7.2
    assert by_key[("sanrenpuku", "1-3-5")].odds == 40.6
    assert by_key[("sanrenpuku", "1-3-5")].popularity == 6
    assert payout_matches_quote(1240, umaren) is True
    assert payout_matches_quote(1250, umaren) is True
    assert payout_matches_quote(1251, umaren) is False
    assert payout_matches_quote(280, wide) is True
    assert payout_matches_quote(209, wide) is False


def test_live_page_without_the_label_is_not_final():
    parsed = parse_confirmed_odds([_page(_load("jra_live_odds.html"))], RACE_ID)
    assert parsed.confirmed is False
    assert parsed.quotes == []






































def test_cli_final_odds_json(monkeypatch, capsys):
    snapshot = FinalRaceOdds(
        race_id=RACE_ID,
        bet_types=["wide"],
        prefer="live",
        status="live",
        reason=None,
        encoding="utf-8",
        race_phase="post",
        result_phase="confirmed",
        complete=True,
        odds_final=True,
        quotes=[
            OddsQuote(
                race_id=RACE_ID,
                bet_type="wide",
                combination="1-3",
                odds_min=2.2,
                odds_max=3.5,
                popularity=2,
                source="jra_html",
                kind="live",
                fetched_at=FETCHED,
            )
        ],
        fetched_at=FETCHED,
    )

    class _Service:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get_final_combination_odds(self, race_id, bet_types=None):
            assert race_id == RACE_ID
            assert bet_types == "wide"
            return snapshot

    monkeypatch.setattr("backend.cli.RaceService", lambda: _Service())
    monkeypatch.setattr(
        sys, "argv", ["backend.cli", "final-odds", RACE_ID, "--bet-types", "wide", "--json"]
    )
    cli_main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["odds_final"] is True
    assert payload["race_phase"] == "post"
    assert payload["result_phase"] == "confirmed"
    assert payload["quotes"][0]["popularity"] == 2
    assert payload["quotes"][0]["odds_min"] == 2.2
    assert payload["fetched_at"].endswith("+09:00")








def test_failed_playwright_start_still_sees_the_open_browser(monkeypatch):
    import sys
    import types

    from backend.scrapers import jra_headless

    session = type("Session", (), {"_browser": object()})()
    seen = {"n": 0}

    def _running():
        seen["n"] += 1
        if seen["n"] == 1:
            return None
        return session

    class _Driver:
        def __enter__(self):
            raise RuntimeError("already started")

        def __exit__(self, exc_type, exc, tb):
            return False

    fake_sync = types.ModuleType("playwright.sync_api")
    fake_sync.sync_playwright = lambda: _Driver()  # type: ignore[attr-defined]
    fake_playwright = types.ModuleType("playwright")
    fake_playwright.sync_api = fake_sync  # type: ignore[attr-defined]
    monkeypatch.setattr(jra_headless, "running_shared_session", _running)
    monkeypatch.setitem(sys.modules, "playwright", fake_playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_sync)
    assert headless_browser_installed() is True
    assert seen["n"] == 2




def test_final_odds_api_returns_the_snapshot(monkeypatch):
    snapshot = FinalRaceOdds(
        race_id=RACE_ID,
        bet_types=["wide"],
        prefer="live",
        status="unavailable",
        reason="result phase is provisional",
        encoding="utf-8",
        race_phase=None,
        result_phase="provisional",
        complete=True,
        odds_final=False,
        quotes=[],
        warning="result phase is provisional",
        fetched_at=FETCHED,
    )

    def _fake(self, race_id, bet_types=None):
        assert race_id == RACE_ID
        assert bet_types == "wide"
        return snapshot

    monkeypatch.setattr(RaceService, "get_final_combination_odds", _fake)
    with TestClient(app) as client:
        response = client.get(f"/api/races/{RACE_ID}/final-odds?bet_types=wide")
    assert response.status_code == 200
    body = response.json()
    assert body["odds_final"] is False
    assert body["result_phase"] == "provisional"
    assert body["quotes"] == []
    assert body["encoding"] == "utf-8"
    assert body["fetched_at"].endswith("+09:00")
