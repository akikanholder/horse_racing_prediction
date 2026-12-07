"""Historical flat races: final odds, payouts, and the full finish order."""

import json
from datetime import date, datetime
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

import backend.scrapers.page_cache as page_cache
from backend.main import app
from backend.models.odds import RaceOdds
from backend.models.race import Race, SettledRaceResult
from backend.scrapers.final_odds import (
    PublicOddsPages,
    parse_confirmed_odds,
)
from backend.scrapers.jra_scraper import JRAScraper, _ParsedRaceCname
from backend.scrapers.page_cache import CachingHTTPClient
from backend.scrapers.page_fallback import (
    FetchedBody,
    PageFallback,
    headless_browser_installed,
    looks_like_forbidden_page,
    render_headless,
)

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED = datetime(2026, 10, 12, 9, 0, 0)
RACE_ID = "202505010101"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _page(body: str, source: str = "jra_html") -> FetchedBody:
    return FetchedBody(
        body=body, source=source, fetched_at=FETCHED, url="https://www.jra.go.jp/odds"
    )


class _QuietHTTP:
    def __init__(self, page: str):
        self.page = page
        self.gets: list[str] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.gets.append(url)
        return self.page

    def post(self, url, data=None, headers=None, encoding=None):
        raise requests.RequestException("jra payout unreachable")

    def close(self) -> None:
        return None


class _Odds:
    def __init__(self, phase: str = "pre", price: float = 99.9):
        self.phase = phase
        self.price = price
        self.calls: list[str] = []

    def _snapshot(self, bet_type: str) -> RaceOdds:
        self.calls.append(bet_type)
        quotes = []
        if bet_type == "win" and self.phase == "pre":
            from backend.models.odds import OddsQuote

            quotes = [
                OddsQuote(
                    race_id=RACE_ID,
                    bet_type="win",
                    combination="1",
                    odds=self.price,
                    source="netkeiba_live",
                    kind="live",
                    fetched_at=FETCHED,
                )
            ]
        return RaceOdds(
            race_id=RACE_ID,
            bet_types=[bet_type],  # type: ignore[list-item]
            prefer="live",
            status="live" if quotes else "unavailable",
            reason=None if quotes else "result odds empty",
            race_phase=self.phase,  # type: ignore[arg-type]
            quotes=quotes,
            fetched_at=FETCHED,
        )

    def get_win_odds(self, race_id, fetched_at=None):
        return self._snapshot("win")

    def get_place_odds(self, race_id, fetched_at=None):
        return self._snapshot("place")

    def get_wide_odds(self, race_id, fetched_at=None):
        return self._snapshot("wide")

    def get_umaren_odds(self, race_id, fetched_at=None):
        return self._snapshot("umaren")

    def get_sanrenpuku_odds(self, race_id, fetched_at=None):
        return self._snapshot("sanrenpuku")

    def close(self) -> None:
        return None


class _JraPages:
    def __init__(self, html: str | None):
        self.html = html
        self.calls: list[str] = []

    def fetch_odds_pages(self, race_id, fetched_at=None):
        self.calls.append(race_id)
        if self.html is None:
            return PublicOddsPages([], "JRA odds page was not on the card", False)
        return PublicOddsPages([_page(self.html)], None, False)

    def close(self) -> None:
        return None




def _result_html(
    rows: str, *, surface: str, going: str, race_class: str, venue: str, heads: int
) -> str:
    return f"""<!DOCTYPE html><html><head><title>テスト | 2025年2月2日 {venue}1R</title></head><body>
<div class="RaceList_Date"><dl id="RaceList_DateList"><dd class="Active">
<a href="../top/race_list.html?kaisai_date=20250202">2月2日</a></dd></dl></div>
<div class="RaceList_Item02">
<h1 class="RaceName">平地戦</h1>
<p class="RaceResultState">確定</p>
<div class="RaceData01"><span>{surface}</span> / 天候:晴 <span class="Item03">/ 馬場:{going}</span></div>
<div class="RaceData02"><span>1回</span><span>{venue}</span><span>2日目</span>
<span>{race_class}</span><span>{heads}頭</span></div>
</div>
<table summary="全着順"><tr>
<th>着順</th><th>枠</th><th>馬番</th><th>馬名</th><th>斤量</th><th>騎手</th>
<th>タイム</th><th>着差</th><th>人気</th><th>単勝オッズ</th><th>後3F</th><th>コーナー通過順</th>
</tr>
{rows}
</table>
<table class="Payout_Detail_Table">
<tr><th>単勝</th><td class="Result"><div><span>1</span></div><div><span>4</span></div></td>
<td class="Payout"><span>150円</span><br/><span>160円</span></td>
<td class="Ninki"><span>2人気</span><span>1人気</span></td></tr>
<tr><th>ワイド</th><td class="Result"><ul><li>1</li><li>4</li></ul></td>
<td class="Payout"><span>540円</span></td><td class="Ninki"><span>3人気</span></td></tr>
<tr><th>馬連</th><td class="Result"><ul><li>1</li><li>4</li></ul></td>
<td class="Payout"><span>980円</span></td><td class="Ninki"><span>4人気</span></td></tr>
<tr><th>3連複</th><td class="Result"><ul><li>1</li><li>4</li><li>7</li></ul></td>
<td class="Payout"><span>2400円</span></td><td class="Ninki"><span>5人気</span></td></tr>
</table>
<tr><th>返還</th><td class="Result"><span>2</span></td><td>単勝</td></tr>
</body></html>"""


def _runner(rank: str, number: int, name: str, odds: str, popularity: str) -> str:
    return (
        "<tr class='HorseList'>"
        f"<td class='Result_Num'><div class='Rank'>{rank}</div></td>"
        f"<td><div>1</div></td><td><div>{number}</div></td>"
        f"<td class='Horse_Info'><a href='https://db.netkeiba.com/horse/{number:010d}'>{name}</a></td>"
        "<td><span class='JockeyWeight'>55.0</span></td><td>騎手</td><td></td><td></td>"
        f"<td>{popularity}</td><td>{odds}</td><td></td><td></td></tr>"
    )


def test_jra_final_odds_page_keeps_win_place_and_combos():
    parsed = parse_confirmed_odds([_page(_load("jra_final_odds.html"))], RACE_ID)
    assert parsed.confirmed is True
    by_key = {(quote.bet_type, quote.combination): quote for quote in parsed.quotes}
    assert by_key[("win", "1")].odds == 3.4
    assert by_key[("win", "1")].source == "jra_html"
    assert by_key[("win", "1")].fetched_at == FETCHED
    assert by_key[("win", "1")].withheld is False
    scratched = by_key[("win", "2")]
    assert scratched.odds is None
    assert scratched.withheld is True
    assert scratched.non_runner is True
    assert by_key[("place", "1")].odds is None
    assert by_key[("place", "1")].odds_min == 1.3
    assert by_key[("place", "1")].odds_max == 1.6
    assert by_key[("place", "3")].odds == 2.1
    assert by_key[("place", "2")].withheld is True
    assert by_key[("umaren", "1-3")].odds == 12.4
    assert by_key[("umaren", "1-2")].odds is None
    assert by_key[("umaren", "1-2")].withheld is True
    assert by_key[("wide", "1-3")].odds_min == 2.2
    assert by_key[("wide", "1-3")].odds_max == 3.5
    assert by_key[("sanrenpuku", "1-2-5")].odds == 40.6
    assert {runner.horse_number for runner in parsed.non_runners} == {2}


def test_live_odds_page_is_not_final():
    parsed = parse_confirmed_odds([_page(_load("jra_live_odds.html"))], RACE_ID)
    assert parsed.confirmed is False
    assert parsed.quotes == []


def test_same_site_json_fills_a_final_shell():
    shell = _page(_load("jra_final_odds_shell.html"))
    payload = _page(_load("jra_final_odds.json"), source="jra_js")
    parsed = parse_confirmed_odds([shell, payload], RACE_ID)
    assert parsed.confirmed is True
    win = next(
        quote for quote in parsed.quotes if quote.bet_type == "win" and quote.combination == "1"
    )
    assert win.odds == 4.2
    assert win.source == "jra_js"






























def test_login_wall_is_not_cached(tmp_path: Path):
    calls: list[int] = []

    class _Transport:
        def get(self, url, params=None, headers=None, encoding=None):
            calls.append(1)
            return "<html><head><title>ログイン</title></head><body><form><input type='password'></form></body></html>"

    client = CachingHTTPClient(tmp_path, transport=_Transport(), min_request_interval=0)
    client.get("https://example.test/login")
    client.get("https://example.test/login")
    assert calls == [1, 1]


def test_cached_login_wall_and_forbidden_page_are_not_replayed(tmp_path: Path):
    login = (
        "<html><head><title>ログイン</title></head><body>"
        "<form><input type='password'></form></body></html>"
    )
    forbidden = (
        "<html><head><title>403 Forbidden</title></head><body><h1>Access Denied</h1></body></html>"
    )
    ok = "<html><head><title>結果</title></head><body>確定オッズ 403円</body></html>"

    class _Transport:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def get(self, url, params=None, headers=None, encoding=None):
            self.calls.append(url)
            return ok

    url = "https://example.test/kept"
    transport = _Transport()
    client = CachingHTTPClient(tmp_path, transport=transport, min_request_interval=0)
    key = client._cache_key("GET", url, None, None)
    path = client._path(key)
    path.parent.mkdir(parents=True, exist_ok=True)

    def seed(body: str, *, replayable: bool | None) -> None:
        payload: dict[str, object] = {
            "url": url,
            "fetched_at": "2026-10-18T07:00:00",
            "body": body,
        }
        if replayable is not None:
            payload["replayable"] = replayable
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    seed(login, replayable=None)
    assert client.cached_fetched_at("GET", url) is None
    assert client.get(url) == ok
    assert transport.calls == [url]
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "確定オッズ" in stored["body"]
    assert "password" not in stored["body"]

    seed(forbidden, replayable=None)
    assert client.get(url) == ok
    assert transport.calls == [url, url]

    client.get(url)
    assert transport.calls == [url, url]
    assert "403円" in client.get(url)

    marked = (
        "<html><head><title>403 Forbidden</title></head>"
        "<body><h1>Access Denied</h1><p>old boolean mark is checked again</p></body></html>"
    )
    seed(marked, replayable=True)
    assert client.get(url) == ok
    assert transport.calls == [url, url, url]
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["replayable"] == page_cache._REPLAYABLE_VERSION
    assert "Access Denied" not in stored["body"]


def test_jra_odds_chain_reads_same_site_json_and_stops_on_403():
    shutuba = (
        "<html><body><a onclick=\"doAction('/JRADB/accessO.html','pw01ode0105202501010120250105/AB');\">"
        "オッズ</a></body></html>"
    )
    shell = _load("jra_final_odds_shell.html")
    payload = _load("jra_final_odds.json")

    class _Posts:
        def __init__(self, odds_error: Exception | None = None):
            self.gets: list[str] = []
            self.odds_error = odds_error

        def post(self, url, data=None, headers=None, encoding=None):
            cname = (data or {}).get("cname")
            if cname == "shutuba":
                return shutuba
            if self.odds_error is not None:
                raise self.odds_error
            return shell

        def get(self, url, params=None, headers=None, encoding=None):
            self.gets.append(url)
            return payload

    http = _Posts()
    scraper = JRAScraper(http_client=http, headless_render="off")  # type: ignore[arg-type]
    parsed_cname = _ParsedRaceCname(
        cname="shutuba",
        venue_code="05",
        year=2025,
        kai=1,
        day_number=1,
        race_number=1,
        race_date=date(2025, 1, 5),
    )
    scraper._find_race_cname = lambda lookup: parsed_cname  # type: ignore[method-assign]
    loaded = scraper.fetch_odds_pages(RACE_ID, fetched_at=FETCHED)
    assert any(page.source == "jra_js" for page in loaded.pages)
    assert http.gets
    parsed = parse_confirmed_odds(loaded.pages, RACE_ID)
    assert parsed.confirmed is True
    assert any(quote.odds == 4.2 for quote in parsed.quotes)

    blocked_http = _Posts(odds_error=_http_error(403))
    blocked = JRAScraper(http_client=blocked_http, headless_render="off")  # type: ignore[arg-type]
    blocked._find_race_cname = lambda lookup: parsed_cname  # type: ignore[method-assign]
    refused = blocked.fetch_odds_pages(RACE_ID, fetched_at=FETCHED)
    assert refused.blocked is True
    assert refused.warning == "JRA odds returned 403"
    assert refused.pages == []
    assert blocked_http.gets == []


def test_round_title_is_not_a_denial_and_a_challenge_stops():
    derby = (
        "<html><head><title>第403回 日本ダービー</title></head>"
        "<body><h1>403万円</h1><p>確定オッズ 403円</p></body></html>"
    )
    assert looks_like_forbidden_page(derby) is False
    forbidden = (
        "<html><head><title>403 Forbidden</title></head><body><h1>Access Denied</h1></body></html>"
    )
    assert looks_like_forbidden_page(forbidden) is True
    challenge = (
        "<html><head><title>Just a moment...</title></head><body>"
        + ("please wait " * 40)
        + "</body></html>"
    )
    assert looks_like_forbidden_page(challenge) is True
    seen: list[str] = []

    class _Http:
        def get(self, url, params=None, headers=None, encoding=None):
            return challenge

    def render(url: str) -> str:
        seen.append(url)
        return "<html><body>bypassed</body></html>"

    fetched = PageFallback(_Http(), site="jra", headless_render=render).load(
        url="https://www.jra.go.jp/keiba/baba/index.html",
        params=None,
        headers=None,
        encoding="cp932",
        fetched_at=FETCHED,
        should_fallback=lambda _html: True,
        still_incomplete=lambda _pages: True,
        html_body=challenge,
    )
    assert seen == []
    assert fetched.status == "blocked"
    assert fetched.blocked_reason == "challenge"
    assert fetched.http_status is None
    assert fetched.login_required is False
    assert fetched.warning == "jra returned a challenge"
    assert fetched.pages == []


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response.url = "https://www.jra.go.jp/JRADB/accessO.html"
    return requests.HTTPError(f"http {status}", response=response)






def test_history_span_requires_a_date():
    with TestClient(app) as client:
        response = client.get("/api/races/history")
    assert response.status_code == 400


def _listed_race(race_id: str, venue: str = "東京") -> Race:
    return Race(
        race_id=race_id,
        race_name="平地",
        race_number=int(race_id[-2:]),
        race_date=date(2025, 3, 1),
        venue=venue,
        distance=1600,
        track_type="芝",
    )


def _blocked_result(race_id: str, warning: str) -> SettledRaceResult:
    return SettledRaceResult(race_id=race_id, fetched_at=FETCHED, warning=warning)






































@pytest.mark.skipif(
    not headless_browser_installed(),
    reason="headless browser is not installed; no CI workflow installs Playwright",
)
def test_headless_render_reads_a_final_odds_page(tmp_path: Path):
    page = tmp_path / "odds.html"
    page.write_text(_load("jra_final_odds.html"), encoding="utf-8")
    rendered = render_headless(page.as_uri())
    parsed = parse_confirmed_odds(
        [FetchedBody(rendered, "headless", FETCHED, page.as_uri())],
        RACE_ID,
    )
    assert "確定オッズ" in rendered
    assert parsed.confirmed is True
    assert any(quote.odds == 3.4 and quote.source == "headless" for quote in parsed.quotes)
