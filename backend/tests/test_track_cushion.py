"""Cushion is the printed number. A JRA 403 falls back to netkeiba's public page."""

import argparse
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from backend.cli import cmd_race_card, cmd_track
from backend.models.race import RaceCard
from backend.scrapers.jra_track_scraper import JRATrackScraper
from backend.scrapers.page_fallback import headless_browser_installed, render_headless
from backend.services.track_info_service import TrackInfoService

BABA_TOKYO = "https://www.jra.go.jp/keiba/baba/index.html"
BABA_KYOTO = "https://www.jra.go.jp/keiba/baba/index2.html"


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    error = requests.HTTPError(f"http {status}")
    error.response = response
    return error


class _Gets:
    """GET map. Raises the stored error, otherwise returns the body."""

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


def _json_without_clocks(info: object) -> str:
    """Drop ISO timestamps so ``T15:40:01`` is not the post time ``15:40``."""
    text = info.model_dump_json()  # type: ignore[attr-defined]
    return re.sub(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2})?",
        "",
        text,
    )


def _baba(venue: str, body: str = "") -> str:
    return (
        "<html><head><title>馬場情報（"
        f"{venue}競馬場）　JRA</title></head><body>{body}</body></html>"
    )


def _tokyo_measured() -> str:
    return _baba(
        "東京",
        """
        <nav>函館競馬場 京都競馬場 札幌競馬場</nav>
        <p>クッション値 9.8</p>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>12.1</td><td>11.4</td></tr>
          <tr><td>ダート</td><td>8.2</td><td>9.0</td></tr>
        </table>
        """,
    )


TOKYO = timezone(timedelta(hours=9))
PINNED = datetime(2026, 10, 12, 9, 0, tzinfo=TOKYO)
BABA_JS = "https://www.jra.go.jp/keiba/baba/_js/baba2025.js"
CUSHION_URL = "https://www.jra.go.jp/keiba/baba/_data_cushion.html"
MOIST_URL = "https://www.jra.go.jp/keiba/baba/_data_moist.html"
ACCESSJ = "https://www.jra.go.jp/JRADB/accessJ.html"
NK_TRACK = "https://race.netkeiba.com/race/track.html?jyo=05&kaisai_date=20261012"
NK_TRACK_OPEN = "https://race.netkeiba.com/race/track.html?jyo=05"
NK_API = "https://race.netkeiba.com/api/track_result?jyo=05"

BABA_SCRIPT = """
url: '_data_cushion.html',
url: '_data_moist.html',
url: '/JRADB/accessJ.html',
"""

CUSHION_FRAGMENT = """
<div id="rcA" title="東京">
  <div class="unit">
    <div class="time">10月12日（月曜）7時00分</div>
    <div class="cushion">9.6</div>
  </div>
  <div class="unit"><div class="cushion">9.4</div></div>
</div>
<div id="rcB" title="京都">
  <div class="unit"><div class="cushion">10.7</div></div>
</div>
"""

MOIST_FRAGMENT = """
<div id="rcA" title="東京">
  <div class="unit">
    <div class="turf"><span class="mg">13.2</span><span class="m4c">11.8</span></div>
    <div class="dirt"><span class="mg">1.7</span><span class="m4c">1.7</span></div>
  </div>
</div>
"""


def _scale_page(
    *,
    cushion_cell: str = "",
    moisture: str | None = None,
    script: bool = True,
    dated: bool = False,
) -> str:
    """Tokyo baba tab. The bar and the legend are not the reading."""
    cells = moisture
    if cells is None:
        cells = """
        <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
        <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
        """
    script_tag = '<script src="/keiba/baba/_js/baba2025.js"></script>' if script else ""
    if dated:
        clocks = """
        <p>2026年10月12日（月曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <p>10月12日 7時00分</p>
        <h2>含水率</h2>
        <p>10月12日 7時00分</p>
        """
    else:
        clocks = "<p>10月12日（月曜）7時00分</p>"
    return _baba(
        "東京",
        f"""
        <div class="content" id="cushion_num"><p><strong>{cushion_cell}</strong></p></div>
        {clocks}
        <ul>
          <li class="break">12</li><li class="break">10</li>
          <li class="break">8</li><li class="break">7</li>
        </ul>
        <table id="cushion_relation">
          <tr><td>12以上</td><td>硬め</td></tr>
          <tr><td>10から12</td><td>やや硬め</td></tr>
          <tr><td>8から10</td><td>標準</td></tr>
          <tr><td>7から8</td><td>やや軟らかめ</td></tr>
          <tr><td>7以下</td><td>軟らかめ</td></tr>
        </table>
        <table id="turf_line">
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          {cells}
        </table>
        {script_tag}
        """,
    )


def _nk_tokyo(*, cushion: str = "9.6", kyoto_first: bool = False) -> str:
    """Active Tokyo panel. Kyoto's number sits in another panel."""
    tokyo = f"""
    <span class="TrackTabArea00 Jyo_05">
      <div class="TrackTurf01">
        <div class="CourseData">天候：晴 馬場：良</div>
        <div class="CushionData">{cushion}</div>
        <ul class="CushionBar"><li class="BarPoint">12</li><li class="BarPoint">10</li></ul>
        <div class="CushionTypeTxt">硬め</div>
        <div class="MoistureWrap01">
          <dl><dt>4コーナー</dt><dd>11.8</dd></dl>
          <dl><dt>ゴール前</dt><dd>13.2</dd></dl>
        </div>
        <p>15:40発走</p>
      </div>
      <div class="TrackDirt01"><div class="CourseData">馬場：稍重</div></div>
    </span>
    """
    kyoto = """
    <span class="TrackTabArea00 Jyo_08">
      <div class="TrackTurf01"><div class="CushionData">10.7</div></div>
    </span>
    """
    panels = kyoto + tokyo if kyoto_first else tokyo + kyoto
    return f"""
    <html><body>
      <ul><li class="Active" data-kaisaijyo="Jyo_05">東京</li></ul>
      {panels}
    </body></html>
    """


def _boom(url: str) -> str:
    raise AssertionError(f"headless should not run for {url}")


def test_jra_empty_slot_reads_the_fragment_not_the_scale():
    client = _Gets(
        gets={
            BABA_TOKYO: _scale_page(),
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            CUSHION_URL: CUSHION_FRAGMENT,
            MOIST_URL: MOIST_FRAGMENT,
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=_boom).scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert info.racecourse == "東京"
    assert info.turf is not None and info.turf.cushion is not None
    assert info.turf.cushion.value == 9.6
    assert info.turf.cushion.grade is None
    assert info.turf.cushion.source == "jra_js"
    assert info.turf.cushion.fetched_at == PINNED
    assert info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.0
    assert info.turf.moisture.fourth_corner == 12.7
    assert info.turf.moisture.source == "jra_html"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 2.1
    assert info.dirt.moisture.fourth_corner == 2.2
    assert info.post_time is None
    assert ACCESSJ not in client.urls
    assert client.urls == [BABA_TOKYO, BABA_KYOTO, BABA_JS, CUSHION_URL, MOIST_URL]
    assert set(client.encodings) == {"cp932"}


def test_printed_grade_stays_with_the_number():
    client = _Gets(
        gets={
            BABA_TOKYO: _scale_page(cushion_cell="9.6（標準）", script=True, dated=True),
            BABA_KYOTO: _baba("京都"),
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=_boom).scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert info.turf is not None and info.turf.cushion is not None
    assert info.turf.cushion.value == 9.6
    assert info.turf.cushion.grade == "標準"
    assert info.turf.cushion.source == "jra_html"
    assert info.turf.cushion.fetched_at == PINNED
    assert BABA_JS not in client.urls


def test_missing_cushion_number_is_null_and_warned():
    client = _Gets(
        gets={
            BABA_TOKYO: _scale_page(script=False),
            BABA_KYOTO: _baba("京都"),
        }
    )
    info = JRATrackScraper(http_client=client, headless_render="off").scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert info.turf is not None
    assert info.turf.cushion is None
    assert info.warning == (
        f"{JRATrackScraper.CUSHION_MISSING}; {JRATrackScraper.MOISTURE_UNDATED}"
    )
    assert info.turf.moisture is not None
    assert info.turf.moisture.measured_at is None
    assert info.turf.moisture.goal_front == 14.0
    assert client.urls == [BABA_TOKYO, BABA_KYOTO]
    assert "硬め" not in (info.model_dump_json())


def test_empty_moisture_cells_are_filled_from_the_fragment():
    empty = """
    <tr><td>芝</td><td></td><td></td></tr>
    <tr><td>ダート</td><td></td><td></td></tr>
    """
    client = _Gets(
        gets={
            BABA_TOKYO: _scale_page(moisture=empty),
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            CUSHION_URL: CUSHION_FRAGMENT,
            MOIST_URL: MOIST_FRAGMENT,
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=_boom).scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 13.2
    assert info.turf.moisture.fourth_corner == 11.8
    assert info.turf.moisture.source == "jra_js"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 1.7


def test_dated_moist_fragment_replaces_undated_static_numbers():
    """Static 14.0/12.7 is not current when _data_moist.html prints 5:30."""
    stale = """
    <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
    <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
    """
    moist = """
    <div id="rcA" title="東京">
      <div class="unit">
        <div class="time">10月18日（日曜）5時30分</div>
        <div class="turf"><span class="mg">14.7</span><span class="m4c">12.3</span></div>
        <div class="dirt"><span class="mg">1.7</span><span class="m4c">1.5</span></div>
      </div>
    </div>
    """
    page = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <p>10月18日 7時00分</p>
        <table id="turf_line">
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          """
        + stale
        + """
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        return page

    client = _Gets(
        gets={
            BABA_TOKYO: page,
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            CUSHION_URL: CUSHION_FRAGMENT,
            MOIST_URL: moist,
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo",
        fetched_at=PINNED,
        race_date=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
        today=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
    )
    assert seen == []
    assert CUSHION_URL not in client.urls
    assert MOIST_URL in client.urls
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.7
    assert info.turf.moisture.fourth_corner == 12.3
    assert info.turf.moisture.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.turf.moisture.source == "jra_js"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 1.7
    assert info.dirt.moisture.fourth_corner == 1.5
    assert info.dirt.moisture.measured_at == info.turf.moisture.measured_at
    assert info.dirt.moisture.source == "jra_js"
    assert info.dirt.moisture.fetched_at == PINNED
    assert info.turf.cushion is not None
    assert info.turf.cushion.measured_at == datetime(2026, 10, 18, 7, 0, tzinfo=TOKYO)
    assert info.measured_at == info.turf.cushion.measured_at
    assert info.stale is False
    assert JRATrackScraper.MOISTURE_UNDATED not in (info.warning or "")
    assert "14.0" not in _json_without_clocks(info)
    assert "2.1" not in _json_without_clocks(info)


def test_dated_cushion_fragment_replaces_undated_static_number():
    page = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <p>クッション値 9.0</p>
        <h2>含水率</h2>
        <p>10月18日 5時30分</p>
        <table>
          <tr><td>芝</td><td>14.7</td><td>12.3</td></tr>
          <tr><td>ダート</td><td>1.7</td><td>1.5</td></tr>
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    client = _Gets(
        gets={
            BABA_TOKYO: page,
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            CUSHION_URL: CUSHION_FRAGMENT.replace("10月12日（月曜）7時00分", "10月18日（日曜）5時30分"),
            MOIST_URL: MOIST_FRAGMENT,
        }
    )
    info = JRATrackScraper(http_client=client, headless_render="off").scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert info.turf is not None and info.turf.cushion is not None
    assert info.turf.cushion.value == 9.6
    assert info.turf.cushion.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.turf.cushion.source == "jra_js"
    assert info.turf.cushion.fetched_at == PINNED
    assert CUSHION_URL in client.urls
    assert JRATrackScraper.CUSHION_UNDATED not in (info.warning or "")


def test_undated_static_moisture_is_not_presented_as_current():
    page = _baba(
        "東京",
        """
        <p>クッション値 9.6</p>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
          <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
        </table>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        raise AssertionError(url)

    client = _Gets(gets={BABA_TOKYO: page, BABA_KYOTO: _baba("京都")})
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert seen == []
    assert client.urls == [BABA_TOKYO, BABA_KYOTO]
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.0
    assert info.turf.moisture.fourth_corner == 12.7
    assert info.turf.moisture.measured_at is None
    assert info.turf.moisture.source == "jra_html"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 2.1
    assert info.dirt.moisture.fourth_corner == 2.2
    assert info.dirt.moisture.measured_at is None
    assert info.measured_at is None
    assert info.is_today is None
    assert info.stale is None
    assert info.warning is not None
    assert JRATrackScraper.MOISTURE_UNDATED in info.warning
    assert JRATrackScraper.CUSHION_UNDATED in info.warning


def test_headless_dated_moisture_replaces_undated_static_numbers():
    stale = """
    <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
    <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
    """
    page = _baba(
        "東京",
        f"""
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <p>10月18日 7時00分</p>
        <table id="turf_line">
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          {stale}
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    rendered = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>含水率</h2>
        <p>10月18日 5時30分</p>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.7</td><td>12.3</td></tr>
          <tr><td>ダート</td><td>1.7</td><td>1.5</td></tr>
        </table>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        return rendered

    client = _Gets(
        gets={
            BABA_TOKYO: page,
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            MOIST_URL: "<div id='rcA' title='東京'></div>",
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo",
        fetched_at=PINNED,
        race_date=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
        today=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
    )
    assert seen == [BABA_TOKYO]
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.7
    assert info.turf.moisture.fourth_corner == 12.3
    assert info.turf.moisture.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.turf.moisture.source == "headless"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 1.7
    assert info.dirt.moisture.fourth_corner == 1.5
    assert info.dirt.moisture.source == "headless"
    assert info.stale is False
    assert JRATrackScraper.MOISTURE_UNDATED not in (info.warning or "")


def test_headless_subheading_clock_replaces_undated_static_moisture():
    """An h4 測定時刻 stays inside 含水率, so the rendered reading wins."""
    page = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <p>10月18日 7時00分</p>
        <h2>含水率</h2>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
          <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
          <tr><td>計測情報</td><td>参考</td><td></td></tr>
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    rendered = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <h4>測定時刻</h4>
        <select><option>10月18日 7時00分</option></select>
        <h2>含水率</h2>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.7</td><td>12.3</td></tr>
          <tr><td>ダート</td><td>1.7</td><td>1.5</td></tr>
          <tr><td>計測情報</td><td>参考</td><td></td></tr>
        </table>
        <h4>測定時刻</h4>
        <select><option>10月18日 5時30分</option></select>
        <h2>散水情報</h2>
        <p>10月18日 8時</p>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        return rendered

    client = _Gets(
        gets={
            BABA_TOKYO: page,
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            MOIST_URL: "<div id='rcA' title='東京'></div>",
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo",
        fetched_at=PINNED,
        race_date=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
        today=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
    )
    assert seen == [BABA_TOKYO]
    assert info.turf is not None and info.turf.cushion is not None
    assert info.turf.cushion.measured_at == datetime(2026, 10, 18, 7, 0, tzinfo=TOKYO)
    assert info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.7
    assert info.turf.moisture.fourth_corner == 12.3
    assert info.turf.moisture.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.turf.moisture.source == "headless"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 1.7
    assert info.dirt.moisture.fourth_corner == 1.5
    assert info.dirt.moisture.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.measured_at == datetime(2026, 10, 18, 7, 0, tzinfo=TOKYO)
    assert info.stale is False
    assert JRATrackScraper.MOISTURE_UNDATED not in (info.warning or "")


def test_empty_moist_file_keeps_rendered_page_readings():
    """A rendered index with an h4 測定時刻 replaces undated static 14.0."""
    rendered = (
        Path(__file__).parent / "fixtures" / "jra_baba_rendered_index.html"
    ).read_text(encoding="utf-8")
    page = _baba(
        "東京",
        """
        <p>2026年10月18日（日曜） 東京競馬場</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <p>10月18日 7時00分</p>
        <h2>含水率</h2>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
          <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        return rendered

    client = _Gets(
        gets={
            BABA_TOKYO: page,
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
            MOIST_URL: "<div id='rcA' title='東京'></div>",
        }
    )
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo",
        fetched_at=PINNED,
        race_date=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
        today=datetime(2026, 10, 18, tzinfo=TOKYO).date(),
    )
    assert seen == [BABA_TOKYO]
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.7
    assert info.turf.moisture.fourth_corner == 12.3
    assert info.turf.moisture.measured_at == datetime(2026, 10, 18, 5, 30, tzinfo=TOKYO)
    assert info.turf.moisture.source == "headless"
    assert info.dirt is not None and info.dirt.moisture is not None
    assert info.dirt.moisture.goal_front == 1.7
    assert info.dirt.moisture.fourth_corner == 1.5
    assert info.turf.cushion is not None
    assert info.turf.cushion.value == 9.2
    assert info.turf.cushion.measured_at == datetime(2026, 10, 18, 7, 0, tzinfo=TOKYO)
    assert info.turf.cushion.source == "headless"
    assert info.measured_at == datetime(2026, 10, 18, 7, 0, tzinfo=TOKYO)
    assert info.stale is False


def test_moist_fragment_403_stops_before_headless():
    page = _baba(
        "東京",
        """
        <p>2026年10月18日</p>
        <h2>クッション値</h2>
        <div class="content" id="cushion_num"><p><strong>9.6</strong></p></div>
        <p>10月18日 7時00分</p>
        <table>
          <tr><th></th><th>ゴール前</th><th>4コーナー</th></tr>
          <tr><td>芝</td><td>14.0</td><td>12.7</td></tr>
          <tr><td>ダート</td><td>2.1</td><td>2.2</td></tr>
        </table>
        <script src="/keiba/baba/_js/baba2025.js"></script>
        """,
    )
    seen: list[str] = []

    def render(url: str) -> str:
        seen.append(url)
        return page

    client = _Gets(
        gets={BABA_TOKYO: page, BABA_KYOTO: _baba("京都"), BABA_JS: BABA_SCRIPT},
        errors={MOIST_URL: _http_error(403)},
    )
    info = JRATrackScraper(http_client=client, headless_render=render).scrape(  # type: ignore[arg-type]
        "tokyo", fetched_at=PINNED
    )
    assert seen == []
    assert MOIST_URL in client.urls
    assert info.http_status == 403
    assert info.turf is not None and info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.0
    assert info.turf.moisture.fourth_corner == 12.7
    assert info.turf.moisture.measured_at is None
    assert info.turf.moisture.source == "jra_html"
    assert info.turf.moisture.fetched_at == PINNED
    assert info.warning is not None
    assert "403" in info.warning
    assert JRATrackScraper.MOISTURE_UNDATED in info.warning


def test_cushion_fragment_403_stops_before_headless():
    client = _Gets(
        gets={
            BABA_TOKYO: _scale_page(),
            BABA_KYOTO: _baba("京都"),
            BABA_JS: BABA_SCRIPT,
        },
        errors={CUSHION_URL: _http_error(403)},
    )
    info = JRATrackScraper(http_client=client, headless_render=_boom).scrape("tokyo")  # type: ignore[arg-type]
    assert info.racecourse == "東京"
    assert info.turf is not None
    assert info.turf.cushion is None
    assert info.turf.moisture is not None
    assert info.turf.moisture.goal_front == 14.0
    assert info.warning is not None
    assert "403" in info.warning
    assert JRATrackScraper.CUSHION_MISSING in info.warning
    assert MOIST_URL not in client.urls
    assert ACCESSJ not in client.urls






















@pytest.mark.skipif(
    not headless_browser_installed(),
    reason="headless browser is not installed; no CI workflow installs Playwright",
)
def test_installed_headless_browser_renders_a_local_track_page(tmp_path: Path):
    page = tmp_path / "track.html"
    page.write_text(
        "<html><body><div class='CushionData'>9.6</div><p>15:40発走</p></body></html>",
        encoding="utf-8",
    )
    rendered = render_headless(page.as_uri())
    assert "9.6" in rendered
    assert "15:40発走" in rendered






