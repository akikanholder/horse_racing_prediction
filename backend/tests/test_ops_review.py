"""Ops review: full order, going freshness, trends, odds retries, and race ids."""

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from backend.cli import main as cli_main
from backend.models.odds import RaceOdds
from backend.models.race import Race, RaceCard, RaceEntry
from backend.scrapers.day_of_bias import BiasLabels, assemble_publication
from backend.scrapers.jra_track_scraper import (
    GOING_NOT_RACE_DATE,
    JRATrackScraper,
    _weekly_cell_date,
)
from backend.scrapers.page_fallback import AccessBlocked
from backend.scrapers.race_ids import page_mismatch_warning, parse_race_id
from backend.services.historical_service import _transient_failure
from backend.services.race_service import RaceService
from backend.utils.http_client import _text_from_response
from backend.utils.text_encoding import decode_page_bytes

TOKYO = timezone(timedelta(hours=9))
FETCHED = datetime(2026, 11, 1, 16, 0, tzinfo=TOKYO)
DAY = date(2026, 11, 1)
RESULT_URL = "https://race.netkeiba.com/race/result.html"
FIXTURES = Path(__file__).parent / "fixtures"
FIXTURES_AT = datetime(2026, 11, 1, 9, 0, tzinfo=TOKYO)
RACE_ID = "202605050811"
WIN = {
    "status": "middle",
    "data": {"official_datetime": "2026-11-01 09:00:00", "odds": {"1": {"01": ["2.1", "0", "1"]}}},
    "reason": "",
}


def _row(rank: str, number: int, name: str, *, flash: bool = False) -> str:
    kind = "FirstDisplay HorseList" if flash else "HorseList"
    return (
        f"<tr class='{kind}'><td>{rank}</td><td>1</td><td>{number}</td>"
        f"<td><a href='https://db.netkeiba.com/horse/{number:010d}'>{name}</a></td>"
        "<td>55</td><td>騎手</td><td>1:33.0</td><td>クビ</td><td>1</td><td>2.1</td>"
        "<td>34.0</td><td>1-1</td></tr>"
    )


def _table(rows: list[str], *, show_all: bool = False) -> str:
    kind = " Table_Show_All" if show_all else ""
    body = "".join(rows)
    return (
        f"<table class='RaceTable01{kind}' summary='全着順'>"
        "<tr><th>着順</th><th>枠</th><th>馬番</th><th>馬名</th><th>斤量</th><th>騎手</th>"
        "<th>タイム</th><th>着差</th><th>人気</th><th>単勝オッズ</th><th>後3F</th>"
        f"<th>コーナー通過順</th></tr>{body}</table>"
    )


def _page(tables: str, *, heads: int, extra: str = "") -> str:
    return f"""<html><head><title>ステークス | 2026年11月1日 東京11R</title></head><body>
<div class="RaceList_Date"><a href="?kaisai_date=20261101">11月1日</a></div>
<div class="RaceList_Item02"><h1 class="RaceName">ステークス</h1>
<p class="RaceResultState">確定</p>
<div class="RaceData01"><span>芝1600m</span> / 天候:晴 <span>/ 馬場:良</span></div>
<div class="RaceData02"><span>4回</span><span>東京</span><span>8日目</span><span>{heads}頭</span></div>
</div>
{tables}
{extra}
</body></html>"""


class _Gets:
    def __init__(self, routes: dict[str, str] | None = None):
        self.routes = routes or {}
        self.calls: list[str] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.calls.append(url)
        if url in self.routes:
            return self.routes[url]
        raise AssertionError(url)

    def post(self, url, data=None, headers=None, encoding=None):
        raise AssertionError(url)

    def close(self) -> None:
        return None










def test_latest_cushion_unit_wins_and_an_older_going_is_flagged():
    page = """
    <html><head><title>馬場情報（東京競馬場）　JRA</title></head><body>
    <p>2026年11月1日（日曜） 東京競馬場</p>
    <h2>馬場状態</h2><p>10月30日（金曜）正午現在</p><p>芝：良</p>
    <h2>クッション値</h2>
    <div class="content" id="cushion_num"></div>
    <script src="/keiba/baba/_js/baba2025.js"></script>
    </body></html>
    """
    script = "url: '_data_cushion.html',\nurl: '_data_moist.html',\n"
    cushion = """
    <div id="rcA" title="東京">
      <div class="unit"><div class="time">10月30日（金曜）9時00分</div><div class="cushion">9.1</div></div>
      <div class="unit"><div class="time">11月1日（日曜）7時00分</div><div class="cushion">9.7</div></div>
    </div>
    """
    moist = """
    <div id="rcA" title="東京">
      <div class="unit">
        <div class="time">10月30日（金曜）8時30分</div>
        <div class="turf"><span class="mg">15.3</span><span class="m4c">13.4</span></div>
        <div class="dirt"><span class="mg">7.5</span><span class="m4c">6.9</span></div>
      </div>
      <div class="unit">
        <div class="time">11月1日（日曜）5時30分</div>
        <div class="turf"><span class="mg">13.8</span><span class="m4c">13.4</span></div>
        <div class="dirt"><span class="mg">4.3</span><span class="m4c">4.3</span></div>
      </div>
    </div>
    """
    baba = "https://www.jra.go.jp/keiba/baba/index.html"
    other = "https://www.jra.go.jp/keiba/baba/index2.html"
    script_url = "https://www.jra.go.jp/keiba/baba/_js/baba2025.js"
    client = _Gets(
        {
            baba: page,
            other: "<html><head><title>馬場情報（京都競馬場）　JRA</title></head></html>",
            script_url: script,
            "https://www.jra.go.jp/keiba/baba/_data_cushion.html": cushion,
            "https://www.jra.go.jp/keiba/baba/_data_moist.html": moist,
        }
    )
    info = JRATrackScraper(http_client=client, headless_render="off").scrape(  # type: ignore[arg-type]
        "tokyo",
        fetched_at=FETCHED,
        race_date=DAY,
        today=DAY,
    )
    assert info.turf is not None and info.turf.cushion is not None
    assert info.turf.cushion.value == 9.7
    assert info.turf.cushion.measured_at == datetime(2026, 11, 1, 7, 0, tzinfo=TOKYO)
    assert info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 13.8
    assert info.turf.moisture.measured_at == datetime(2026, 11, 1, 5, 30, tzinfo=TOKYO)
    assert info.stale is False
    assert info.warning is not None
    assert f"{GOING_NOT_RACE_DATE}: 2026-10-30" in info.warning


def test_accessd_403_sets_blocked_reason_and_does_not_invent_a_label():
    blocked = assemble_publication(BiasLabels(), "403", BiasLabels(), "403")
    assert blocked.inside_outside is None
    assert blocked.pace_bias is None
    assert blocked.blocked_reason == "http_403"
    assert blocked.warning is not None
    assert "403" in blocked.warning

    published = assemble_publication(
        BiasLabels(),
        "403",
        BiasLabels(inside_outside="内有利", pace_bias="先行有利"),
        "ok",
    )
    assert published.blocked_reason is None
    assert published.inside_outside == "内有利"
    assert published.source == "jra_baba"


def test_transient_failures_retry_and_a_403_does_not():
    assert _transient_failure(requests.Timeout("timed out")) is True
    assert _transient_failure(requests.ConnectionError("connection reset by peer")) is True
    denied = requests.HTTPError("403")
    response = requests.Response()
    response.status_code = 403
    denied.response = response
    assert _transient_failure(denied) is False
    assert _transient_failure(AccessBlocked(403, "returned 403")) is False






def test_cli_trends_help_lists_the_budget_options(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backend.cli", "trends", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    for flag in ("--timeout", "--retries", "--concurrency", "--time-budget", "20261018"):
        assert flag in help_text


def _http_error(status: int, body: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.encoding = "utf-8"
    return requests.HTTPError(f"http {status}", response=response)


class _Scripted:
    def __init__(self, results: list[object]):
        self.results = results
        self.calls = 0

    def get(self, url, params=None, headers=None, encoding=None):
        self.calls += 1
        item = self.results[min(self.calls, len(self.results)) - 1]
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        return None














def test_euc_jp_bytes_decode_when_utf8_was_requested():
    html = (
        "<html><head><meta charset='euc-jp'></head><body>"
        "<a href='/horse/2019104308'>エフォートレス</a></body></html>"
    ).encode("euc_jp")
    text = decode_page_bytes(html, requested="utf-8", content_type="text/html")
    assert "エフォートレス" in text
    assert "\ufffd" not in text

    class _Response:
        content = html
        headers = {"Content-Type": "text/html; charset=EUC-JP"}
        encoding = "utf-8"

    assert "エフォートレス" in _text_from_response(_Response(), "utf-8")  # type: ignore[arg-type]


class _ListClient:
    def __init__(self, pages: dict[str, str], errors: dict[str, Exception] | None = None):
        self.pages = pages
        self.errors = errors or {}
        self.calls: list[str] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.calls.append(url)
        if url in self.errors:
            raise self.errors[url]
        return self.pages.get(url, "")

    def close(self):
        return None


def _list_html() -> str:
    return """
    <dl>
      <dt><p class="RaceList_DataTitle"><small>5回</small> 東京 <small>2日目</small></p></dt>
      <dd><ul>
        <li class="RaceList_DataItem">
          <a href="../race/shutuba.html?race_id=202605050202">
            <span class="ItemTitle">2歳未勝利</span>
            <div class="RaceData"><span>芝1600m</span><span class="RaceList_Itemnumber">16頭</span></div>
          </a>
        </li>
        <li class="RaceList_DataItem">
          <a href="../race/shutuba.html?race_id=202605050211">
            <span class="ItemTitle">アルテミスステークス</span>
            <div class="RaceData"><span>芝1600m</span><span class="RaceList_Itemnumber">16頭</span></div>
          </a>
        </li>
      </ul></dd>
    </dl>
    """






def test_page_mismatch_warns_and_does_not_rewrite_the_id():
    assert page_mismatch_warning(
        "202605050811",
        venue="京都",
        round_number=5,
        day_number=8,
    ) == "race id does not match the page: venue id=東京 page=京都"
    assert page_mismatch_warning("202605050811", venue="東京", round_number=5, day_number=8) is None
    assert parse_race_id("not-a-race").kind is None








def _named(name: str, number: int | None, bracket: int | None = None) -> RaceEntry:
    return RaceEntry(
        horse_name=name,
        horse_number=number,
        bracket_number=bracket,
        status="entered",
    )


def test_merge_matches_a_null_number_by_horse_name():
    service = RaceService()
    primary = [
        _named("エフォートレス", None),
        _named("サウンド ムーブ", None),
    ]
    secondary = [
        _named("サウンドムーブ", 2, 2),
        _named("エフォートレス", 1, 1),
    ]
    merged = service._merge_entries(primary, secondary)

    assert [(entry.horse_name, entry.horse_number) for entry in merged] == [
        ("エフォートレス", 1),
        ("サウンド ムーブ", 2),
    ]
    assert len(merged) == 2




def test_invalid_date_is_a_warning_and_json_is_only_json(monkeypatch, capsys):
    snapshot = RaceOdds(
        race_id=RACE_ID,
        bet_types=["win"],
        prefer="live",
        status="unavailable",
        fetched_at=FIXTURES_AT,
    )

    class _Service:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get_race_odds(self, race_id, bet_types="win", prefer="live", **kwargs):
            assert "expect_date" not in kwargs
            return snapshot

    monkeypatch.setattr("backend.cli.RaceService", lambda: _Service())
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend.cli", "odds", RACE_ID, "--json", "--date", "2026-11-31"],
    )
    cli_main()
    out = capsys.readouterr().out
    assert out.strip().startswith("{")
    payload = json.loads(out)
    assert payload["warning"] == "track race date was not a date"
    assert payload["quotes"] == []


def test_card_json_stdout_is_only_json(monkeypatch, capsys):
    race = Race(
        race_id=RACE_ID,
        race_name="京都11R",
        race_number=11,
        race_date=date(2026, 11, 1),
        venue="京都",
        distance=1600,
        track_type="芝",
    )
    card = RaceCard(race=race, entries=[_named("馬01", 1, 1)])

    class _Service:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def get_race_card(self, race_id, **kwargs):
            return card

    monkeypatch.setattr("backend.cli.RaceService", lambda: _Service())
    monkeypatch.setattr(sys, "argv", ["backend.cli", "card", RACE_ID, "--json"])
    cli_main()
    out = capsys.readouterr().out
    assert "出馬表" not in out
    assert json.loads(out)["entries"][0]["horse_number"] == 1






def test_weekly_cell_uses_the_previous_month_and_the_year_boundary():
    november = datetime(2026, 11, 1)
    assert _weekly_cell_date("31日（土）", november) == datetime(2026, 10, 31)
    assert _weekly_cell_date("10月31日（土）", november) == datetime(2026, 10, 31)
    assert _weekly_cell_date("1日（日）", november) == datetime(2026, 11, 1)
    january = datetime(2027, 1, 3)
    assert _weekly_cell_date("31日", january) == datetime(2027, 1, 31)
    assert _weekly_cell_date("12月28日（月）", january) == datetime(2026, 12, 28)
    february = datetime(2027, 2, 1)
    assert _weekly_cell_date("31日", february) == datetime(2027, 1, 31)
    assert _weekly_cell_date("30日", february) == datetime(2027, 1, 30)
    december = datetime(2026, 12, 28)
    assert _weekly_cell_date("1月2日（土）", december) == datetime(2027, 1, 2)
    assert _weekly_cell_date("32日", november) is None
    assert _weekly_cell_date("2月31日", november) is None






def test_race_id_help_lists_the_day_list(monkeypatch, capsys):

    monkeypatch.setattr(sys, "argv", ["backend.cli", "race-id", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli_main()
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "2026-11-01" in text
    assert "東京" in text
    assert "403" in text
