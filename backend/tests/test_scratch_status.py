"""Scratch and exclusion marks on the race card and on every odds quote.

One fixture race has both a scratch (取消 / 出走取消) and an exclusion
(除外 / 競走除外). A 403 or a login wall stops the chain. Headless is
optional and this file skips the real browser when it is not installed.
"""

import json
from datetime import datetime, timedelta, timezone

import requests

from backend.cli import _format_odds_quote, cmd_odds, cmd_race_card
from backend.models.odds import NonRunner, OddsQuote, RaceOdds
from backend.models.race import Race, RaceCard, RaceEntry
from backend.scrapers.jra_scraper import JRAScraper
from backend.scrapers.runner_status import (
    HEADLESS_UNAVAILABLE,
    JRA_ODDS_LOGIN,
)
from backend.services.race_service import RaceService

TOKYO = timezone(timedelta(hours=9))
FETCHED = datetime(2026, 10, 12, 9, 30, tzinfo=TOKYO)
RACE_ID = "202606040811"
SHUTUBA_URL = "https://race.netkeiba.com/race/shutuba.html"
STATUS_URL = "https://race.netkeiba.com/api/shutuba_status.json"
JRA_STATUS_URL = "https://www.jra.go.jp/api/shutuba_status.json"
ODDS_STATUS_URL = "https://www.jra.go.jp/api/odds_status.json"

INDEX_HTML = """
<html><body>
<a onclick="doAction('/JRADB/accessD.html','pw01dli00/F3');">出馬表</a>
<a onclick="doAction('/JRADB/accessD.html','pw01drl00062026040820260926/27');">4回中山8日</a>
</body></html>
"""

LIST_HTML = """
<html><body>
<a href="/JRADB/accessD.html?CNAME=pw01dde0106202604081120260926%2F2A">11R</a>
</body></html>
"""


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    error = requests.HTTPError(f"http {status}")
    error.response = response
    return error


def _jra_row(number: int, name: str, *, mark: str = "", odds: str = "5.0") -> str:
    """One accessD starter row. ``mark`` is a cell whose text is the printed label."""
    bracket = ((number - 1) % 8) + 1
    mark_cell = f"<td>{mark}</td>" if mark else ""
    return f"""
    <tr>
      <td class="waku"><img alt="枠{bracket}白" src="/waku/{bracket}.png"></td>
      <td class="num">{number}</td>
      <td class="horse">
        <div class="name"><a>{name}</a></div>
        <div class="odds"><span class="num"><strong>{odds}</strong></span></div>
        <p class="trainer"><a>調教師</a></p>
      </td>
      <td class="jockey"><p class="age">牡4</p><p class="jockey">騎手</p></td>
      {mark_cell}
    </tr>
    """


def _jra_card_html(*rows: str, script: str = "", extra: str = "") -> str:
    body_rows = "\n".join(rows)
    script_tag = f'<script type="application/json">{script}</script>' if script else ""
    return f"""
    <html><body>
    <div class="race_header">
      <div class="cell date">2026年9月26日（土曜） 4回中山8日</div>
      <div class="cell time">発走時刻：<strong>15時30分</strong></div>
      <div class="race_number"><img alt="11レース" src="/race_num_11.png"></div>
      <span class="race_name">秋風ステークス</span>
      <div class="type"><div class="cell course">コース：1,600<span class="unit">メートル</span>
        <span class="detail">（芝・右）</span></div></div>
    </div>
    {extra}
    <table class="basic">
      <tr><th>枠</th><th>馬番</th><th>馬名</th><th>騎手</th></tr>
      {body_rows}
    </table>
    {script_tag}
    </body></html>
    """


JRA_MARKED = _jra_card_html(
    _jra_row(1, "エフォートレス", odds="11.8"),
    _jra_row(2, "サウンドムーブ", mark="取消", odds="----"),
    _jra_row(4, "キタサン", odds="----"),
    _jra_row(5, "ゴールド", mark="除外", odds="----"),
)

RUNNERS_JSON = json.dumps(
    {
        "runners": [
            {
                "horse_number": 1,
                "status": "entered",
                "horse_name": "エフォートレス",
                "bracket_number": 1,
            },
            {
                "horse_number": 2,
                "status_label": "出走取消",
                "horse_name": "サウンドムーブ",
                "bracket_number": 2,
            },
            {
                "horse_number": 5,
                "status_label": "競走除外",
                "horse_name": "ゴールド",
                "bracket_number": 5,
            },
            {"horse_number": 9, "status": "scratched", "status_label": "取消"},
        ]
    }
)


def _netkeiba_row(number: int, name: str, horse_id: str, mark: str = "", css: str = "") -> str:
    mark_cell = f'<td class="{css}">{mark}</td>' if mark or css else ""
    return f"""
    <tr>
      <td>{((number - 1) % 8) + 1}</td>
      <td>{number}</td>
      <td></td>
      <td><a href="/horse/{horse_id}">{name}</a></td>
      {mark_cell}
    </tr>
    """


def _netkeiba_html(*rows: str, script: str = "", script_url: str = "") -> str:
    url_line = f"<script>url: '{script_url}'</script>" if script_url else ""
    payload = f'<script type="application/json">{script}</script>' if script else ""
    body_rows = "\n".join(rows)
    return f"""
    <html><body>
      <h1 class="RaceName">秋風ステークス</h1>
      <div class="RaceData01">15:30発走 / 芝1600m</div>
      <div class="RaceData02"><span>4回</span><span>中山</span><span>8日目</span></div>
      {url_line}
      <table class="Shutuba_Table">
        <tr><th>枠</th><th>馬番</th><th>印</th><th>馬名</th><th>区分</th></tr>
        {body_rows}
      </table>
      {payload}
    </body></html>
    """


NETKEIBA_MARKED = _netkeiba_html(
    _netkeiba_row(1, "エフォートレス", "111"),
    _netkeiba_row(2, "サウンドムーブ", "222", "出走取消"),
    _netkeiba_row(4, "キタサン", "444", "未定", css="cancel"),
    _netkeiba_row(5, "ゴールド", "555", "競走除外"),
    _netkeiba_row(6, "ブランク", "666", css="cancel"),
)


class _Gets:
    """GET map keyed by URL, ignoring the query string."""

    def __init__(self, gets: dict | None = None, errors: dict | None = None):
        self.gets = gets or {}
        self.errors = errors or {}
        self.urls: list[str] = []
        self.encodings: list[str | None] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.urls.append(url)
        self.encodings.append(encoding)
        if url in self.errors:
            raise self.errors[url]
        return self.gets.get(url, "")


class _Posts:
    def __init__(self, pages: dict[str, str], *, odds_error: Exception | None = None):
        self.pages = pages
        self.odds_error = odds_error
        self.calls: list[tuple[str, str]] = []

    def post(self, url, data=None, headers=None, encoding=None):
        cname = (data or {}).get("cname", "")
        self.calls.append((url, cname))
        if self.odds_error is not None and url == JRAScraper.ACCESS_O_URL:
            raise self.odds_error
        if cname not in self.pages and url in self.pages:
            return self.pages[url]
        return self.pages[cname]

    def get(self, url, params=None, headers=None, encoding=None):
        raise AssertionError(f"unexpected GET {url}")


def _jra(pages: dict[str, str], **kwargs) -> JRAScraper:
    scraper = JRAScraper(**kwargs)
    scraper.http_client.post = _Posts(pages).post  # type: ignore[method-assign]
    return scraper


def _by_number(card: RaceCard) -> dict[int, RaceEntry]:
    return {entry.horse_number: entry for entry in card.entries}


def test_jra_card_keeps_scratch_and_exclusion_labels():
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": JRA_MARKED,
    }
    scraper = _jra(pages, headless_render="off")
    card = scraper.get_race_card(RACE_ID)

    assert card is not None
    assert card.warning is None
    horses = _by_number(card)
    assert set(horses) == {1, 2, 4, 5}
    assert horses[1].status == "entered"
    assert horses[1].status_label is None
    assert horses[1].odds == 11.8
    assert horses[1].source == "jra_html"
    assert horses[1].fetched_at is not None
    assert horses[2].status == "scratched"
    assert horses[2].status_label == "取消"
    assert horses[2].odds is None
    assert horses[4].status == "entered"
    assert horses[4].status_label is None
    assert horses[4].odds is None
    assert horses[5].status == "excluded"
    assert horses[5].status_label == "除外"
    assert horses[5].source == "jra_html"
    assert {entry.source for entry in card.entries} == {"jra_html"}


def test_jra_embedded_json_supplies_status_without_parsing_the_script_as_html():
    shell = _jra_card_html(script=RUNNERS_JSON)
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": shell,
    }
    scraper = _jra(pages, headless_render="off")
    card = scraper.get_race_card(RACE_ID)

    assert card is not None
    assert card.warning is None
    horses = _by_number(card)
    assert set(horses) == {1, 2, 5}
    assert horses[1].status == "entered"
    assert horses[1].status_label is None
    assert horses[2].status == "scratched"
    assert horses[2].status_label == "出走取消"
    assert horses[5].status == "excluded"
    assert horses[5].status_label == "競走除外"
    assert {entry.source for entry in card.entries} == {"jra_js"}
    assert 9 not in horses


def test_jra_same_site_status_url_is_fetched_and_other_hosts_are_not():
    shell = _jra_card_html(
        extra=(
            "<script>url: '/api/shutuba_status.json', "
            "url: 'https://evil.example/shutuba', "
            "url: '/login/shutuba'</script>"
        )
    )
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": shell,
    }
    http = _Gets(gets={JRA_STATUS_URL: RUNNERS_JSON})
    scraper = JRAScraper(headless_render="off")
    posts = _Posts(pages)
    scraper.http_client.post = posts.post  # type: ignore[method-assign]
    scraper.http_client.get = http.get  # type: ignore[method-assign]

    card = scraper.get_race_card(RACE_ID)

    assert card is not None
    horses = _by_number(card)
    assert horses[2].status == "scratched"
    assert horses[2].status_label == "出走取消"
    assert horses[5].status == "excluded"
    assert horses[5].source == "jra_js"
    assert http.urls == [JRA_STATUS_URL]


def test_jra_403_stops_before_headless_and_does_not_parse_the_body():
    calls: list[str] = []

    def headless(url: str) -> str:
        calls.append(url)
        return JRA_MARKED

    scraper = JRAScraper(headless_render=headless)

    def fail_post(url, data=None, headers=None, encoding=None):
        raise _http_error(403)

    scraper.http_client.post = fail_post  # type: ignore[method-assign]
    assert scraper.get_race_card(RACE_ID) is None
    assert calls == []


def test_jra_same_site_403_stops_before_headless():
    shell = _jra_card_html(extra="<script>url: '/api/shutuba_status.json'</script>")
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": shell,
    }
    calls: list[str] = []

    def headless(url: str) -> str:
        calls.append(url)
        return JRA_MARKED

    http = _Gets(errors={JRA_STATUS_URL: _http_error(403)})
    scraper = JRAScraper(headless_render=headless)
    scraper.http_client.post = _Posts(pages).post  # type: ignore[method-assign]
    scraper.http_client.get = http.get  # type: ignore[method-assign]

    card = scraper.get_race_card(RACE_ID)

    assert calls == []
    assert http.urls == [JRA_STATUS_URL]
    assert card is not None
    assert card.entries == []
    assert card.warning == "JRA shutuba returned 403"


def test_jra_login_wall_is_not_parsed():
    login = """
    <html><head><title>ログイン</title></head><body>
      <input type="password" name="password">
      <table class="basic">
        <tr>
          <td class="waku"><img alt="枠1白"></td>
          <td class="num">2</td>
          <td class="horse"><div class="name">偽馬</div><p class="trainer"><a>調教師</a></p></td>
          <td class="jockey"><p class="jockey">騎手</p></td>
          <td>取消</td>
        </tr>
      </table>
    </body></html>
    """
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": login,
    }
    calls: list[str] = []
    scraper = _jra(pages, headless_render=lambda url: calls.append(url) or JRA_MARKED)
    assert scraper.get_race_card(RACE_ID) is None
    assert calls == []


def test_missing_headless_browser_warns_and_does_not_invent_a_scratch(monkeypatch):
    monkeypatch.setattr(
        "backend.scrapers.page_fallback.headless_browser_installed", lambda: False
    )
    shell = _jra_card_html()
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": shell,
    }
    scraper = _jra(pages, headless_render="auto")
    card = scraper.get_race_card(RACE_ID)

    assert card is not None
    assert card.entries == []
    assert card.warning == HEADLESS_UNAVAILABLE
    assert "取消" not in (card.warning or "")


def test_headless_render_fills_scratch_and_exclusion():
    shell = _jra_card_html()
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": shell,
    }
    seen: list[str] = []

    def headless(url: str) -> str:
        seen.append(url)
        return JRA_MARKED

    scraper = _jra(pages, headless_render=headless)
    card = scraper.get_race_card(RACE_ID)

    assert card is not None
    assert seen
    horses = _by_number(card)
    assert horses[2].status == "scratched"
    assert horses[2].status_label == "取消"
    assert horses[5].status == "excluded"
    assert horses[5].status_label == "除外"
    assert {entry.source for entry in card.entries} == {"headless"}
    assert card.warning is None














def _odds_payload(key: str, odds_map: dict) -> dict:
    return {
        "status": "middle",
        "data": {
            "official_datetime": "2026-10-12 09:00:00",
            "odds": {key: odds_map},
        },
    }






def _market(key: str, odds_map: dict) -> str:
    return json.dumps(_odds_payload(key, odds_map))


WIN_API = _market(
    "1",
    {
        "01": ["2.5", "0", "1"],
        "02": ["9.9", "0", "2"],
        "03": ["取消", "", ""],
    },
)
UMAREN_API = _market(
    "4",
    {
        "0102": ["8.5", "0", "1"],
        "0103": ["4.0", "0", "2"],
        "0203": ["12.0", "0", "3"],
    },
)
WIDE_API = _market(
    "5",
    {
        "0102": ["1.5", "2.5", "1"],
        "0103": ["3.0", "4.0", "2"],
        "0203": ["5.0", "6.0", "3"],
    },
)
TRIO_API = _market(
    "7",
    {
        "010203": ["20.0", "0", "1"],
        "010305": ["30.0", "0", "2"],
        "020304": ["取消", "", ""],
        "010304": ["----", "", ""],
    },
)
API_BY_TYPE = {"1": WIN_API, "4": UMAREN_API, "5": WIDE_API, "7": TRIO_API}


class _OddsHTTP:
    def __init__(self):
        self.types: list[str] = []

    def get(self, url, params=None, headers=None, encoding=None):
        bet = (params or {}).get("type", "")
        self.types.append(bet)
        return API_BY_TYPE[bet]

    def close(self):
        return None


ODDS_HTML = """
<html><body>
<table>
  <tr><td class="num">1</td><td class="odds">1.1</td></tr>
  <tr><td class="num">2</td><td class="odds">取消</td></tr>
  <tr><td class="num">5</td><td class="odds">除外</td></tr>
  <tr data-combination="1-2"><td>1-2</td><td>99.9</td></tr>
  <tr data-combination="2-3"><td>2-3</td><td>----</td></tr>
  <tr data-combination="2-3-4"><td>2-3-4</td><td>取消</td></tr>
</table>
</body></html>
"""

SHUTUBA_WITH_ODDS = JRA_MARKED.replace(
    "</body>",
    "<a onclick=\"doAction('/JRADB/accessO.html','pw01ode0106202604081120260926/AB');\">オッズ</a></body>",
)


def _service_with_jra(pages: dict[str, str], *, odds_error: Exception | None = None):
    from backend.scrapers.netkeiba_odds_scraper import NetkeibaOddsScraper

    headless_calls: list[str] = []
    jra = JRAScraper(headless_render=lambda url: headless_calls.append(url) or ODDS_HTML)
    posts = _Posts(pages, odds_error=odds_error)
    jra.http_client.post = posts.post  # type: ignore[method-assign]

    def reject_card(race_id: str):
        raise AssertionError(f"odds lookup must not load the race card for {race_id}")

    jra.get_race_card = reject_card  # type: ignore[method-assign]
    service = RaceService()
    service._odds_scraper = NetkeibaOddsScraper(http_client=_OddsHTTP())  # type: ignore[arg-type]
    service._jra_scraper = jra
    return service, posts, headless_calls






def test_jra_odds_login_wall_is_not_parsed():
    login = """
    <html><head><title>ログイン</title></head><body>
      <input type="password">
      <table><tr><td class="num">2</td><td class="odds">取消</td></tr></table>
    </body></html>
    """
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": SHUTUBA_WITH_ODDS,
        "pw01ode0106202604081120260926/AB": login,
    }
    calls: list[str] = []
    scraper = JRAScraper(headless_render=lambda url: calls.append(url) or ODDS_HTML)
    scraper.http_client.post = _Posts(pages).post  # type: ignore[method-assign]
    page = scraper.odds_scratches(RACE_ID, fetched_at=FETCHED)

    assert calls == []
    assert page.blocked is True
    assert page.runners is None
    assert page.warning == JRA_ODDS_LOGIN
    assert page.withheld == set()


def test_jra_odds_json_page_marks_runners_after_a_shell():
    payload = json.dumps(
        {
            "runners": [
                {"horse_number": 2, "status_label": "取消"},
                {"horse_number": 5, "status": "excluded", "status_label": "除外"},
            ]
        }
    )
    shell = f"""
    <html><body>
      <table><tr><th>馬番</th><th>単勝</th></tr></table>
      <script type="application/json">{payload}</script>
    </body></html>
    """
    pages = {
        "pw01dli00/F3": INDEX_HTML,
        "pw01drl00062026040820260926/27": LIST_HTML,
        "pw01dde0106202604081120260926/2A": SHUTUBA_WITH_ODDS,
        "pw01ode0106202604081120260926/AB": shell,
    }
    scraper = JRAScraper(headless_render="off")
    scraper.http_client.post = _Posts(pages).post  # type: ignore[method-assign]
    page = scraper.odds_scratches(RACE_ID, fetched_at=FETCHED)

    assert page.warning is None
    runners = {runner.horse_number: runner for runner in page.runners or []}
    assert runners[2].status == "scratched"
    assert runners[2].status_label == "取消"
    assert runners[2].source == "jra_js"
    assert runners[2].fetched_at == FETCHED
    assert runners[5].status == "excluded"
    assert runners[5].source == "jra_js"
    assert page.withheld >= {"2", "5"}


def test_cli_prints_labels_and_withheld_prices():
    quote = OddsQuote(
        race_id=RACE_ID,
        bet_type="win",
        combination="2",
        odds=None,
        source="netkeiba_live",
        kind="live",
        fetched_at=FETCHED,
        non_runner=True,
        withheld=True,
    )
    assert _format_odds_quote(quote) == "2番 ---- [netkeiba_live / live] 取消・除外"
    kept = quote.model_copy(update={"odds": 8.5, "withheld": False, "non_runner": True})
    assert "8.5" in _format_odds_quote(kept)
    assert "取消・除外" in _format_odds_quote(kept)


class _CardService:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get_race_card(self, race_id: str) -> RaceCard:
        return RaceCard(
            race=Race(
                race_id=race_id,
                race_name="秋風ステークス",
                race_number=11,
                race_date=datetime(2026, 9, 26).date(),
                venue="中山",
                distance=1600,
                track_type="芝",
            ),
            entries=[
                RaceEntry(
                    bracket_number=2,
                    horse_number=2,
                    horse_name="サウンドムーブ",
                    sex="牡",
                    age=4,
                    jockey_name="騎手",
                    status="scratched",
                    status_label="取消",
                    source="jra_html",
                    fetched_at=FETCHED,
                )
            ],
            warning=None,
        )

    def get_race_odds(self, race_id: str, bet_types="win", prefer="live") -> RaceOdds:
        return RaceOdds(
            race_id=race_id,
            bet_types=["win"],
            prefer="live",
            status="live",
            encoding="utf-8",
            race_phase="pre",
            quotes=[
                OddsQuote(
                    race_id=race_id,
                    bet_type="win",
                    combination="2",
                    odds=None,
                    source="netkeiba_live",
                    kind="live",
                    fetched_at=FETCHED,
                    non_runner=True,
                    withheld=True,
                )
            ],
            non_runners=[],
            fetched_at=FETCHED,
        )


def test_cli_card_and_odds_text(monkeypatch, capsys):
    monkeypatch.setattr("backend.cli.RaceService", _CardService)
    cmd_race_card(type("Args", (), {"race_id": RACE_ID, "json": False})())
    card_out = capsys.readouterr().out
    assert "サウンドムーブ" in card_out
    assert "取消" in card_out

    snapshot = _CardService().get_race_odds(RACE_ID)
    snapshot = snapshot.model_copy(
        update={
            "non_runners": [
                NonRunner(
                    horse_number=2,
                    status="scratched",
                    status_label="取消",
                    source="jra_html",
                    fetched_at=FETCHED,
                )
            ]
        }
    )

    class _OddsService(_CardService):
        def get_race_odds(self, race_id: str, bet_types="win", prefer="live") -> RaceOdds:
            return snapshot

    monkeypatch.setattr("backend.cli.RaceService", _OddsService)
    cmd_odds(type("Args", (), {"race_id": RACE_ID, "json": False, "bet_types": "win", "prefer": "live"})())
    odds_out = capsys.readouterr().out
    assert "取消・除外: 2番取消" in odds_out
    assert "2番 ----" in odds_out




def _jra_row_past(number: int, name: str, past: str, *, odds: str) -> str:
    """A starter whose past-race cell prints 取消 or 除外. That is not this race."""
    row = _jra_row(number, name, odds=odds)
    cell = (
        f'<td class="past"><div class="place_line"><div class="place stop">{past}</div></div></td>'
    )
    return row.replace("</tr>", cell + "</tr>", 1)


def _jra_row_replaced_number(name: str) -> str:
    """The number cell itself is 取消. The odds cell is the same label."""
    return f"""
    <tr>
      <td class="waku"><img alt="枠5黄" src="/waku/5.png"></td>
      <td class="num"><span class="cap">取消</span></td>
      <td class="horse">
        <div class="name"><a>{name}</a></div>
        <div class="odds"><span class="num"><strong>取消</strong></span></div>
        <p class="trainer"><a>調教師</a></p>
      </td>
      <td class="jockey"><p class="age">牡3</p><p class="jockey">騎手</p></td>
    </tr>
    """


def test_past_finish_and_unselected_block_are_not_the_current_mark():
    extra = """
    <div class="exclusion_block">
      <h2>非当選・非抽選馬情報</h2>
      <table class="basic">
        <tr>
          <td class="waku"><img alt="枠1白"></td>
          <td class="num">1</td>
          <td class="horse">
            <div class="name">ウッケン</div>
            <div class="odds"><span class="num"><strong>除外</strong></span></div>
          </td>
          <td class="jockey"><p class="jockey">騎手</p></td>
          <td class="exclude">除外</td>
        </tr>
      </table>
    </div>
    """
    html = _jra_card_html(
        _jra_row(4, "ダークアベンジャー", odds="18.4"),
        _jra_row_replaced_number("ジェットシェヴロン"),
        _jra_row(6, "プリズンブレイク", odds="14.3"),
        _jra_row_past(8, "エースフライト", "取消", odds="4.8"),
        _jra_row_past(17, "サニーサルサ", "除外", odds="25.9"),
        extra=extra,
    )
    scraper = JRAScraper()
    cname = scraper._parse_race_cname("pw01dde0106202604081120260926/2A")
    assert cname is not None
    card = scraper._parse_race_card(html, RACE_ID, cname)

    assert card is not None
    horses = _by_number(card)
    assert set(horses) == {4, 5, 6, 8, 17}
    assert "ウッケン" not in {entry.horse_name for entry in card.entries}
    assert horses[5].horse_name == "ジェットシェヴロン"
    assert horses[5].status == "scratched"
    assert horses[5].status_label == "取消"
    assert horses[5].odds is None
    assert horses[8].horse_name == "エースフライト"
    assert horses[8].status == "entered"
    assert horses[8].status_label is None
    assert horses[8].odds == 4.8
    assert horses[17].status == "entered"
    assert horses[17].odds == 25.9


def test_status_number_that_collides_is_not_invented():
    html = _jra_card_html(
        _jra_row(1, "先頭"),
        _jra_row_replaced_number("隙間なし"),
        _jra_row(2, "次"),
    )
    scraper = JRAScraper()
    cname = scraper._parse_race_cname("pw01dde0106202604081120260926/2A")
    assert cname is not None
    card = scraper._parse_race_card(html, RACE_ID, cname)
    assert card is not None
    assert {entry.horse_number for entry in card.entries} == {1, 2}
    assert "隙間なし" not in {entry.horse_name for entry in card.entries}
