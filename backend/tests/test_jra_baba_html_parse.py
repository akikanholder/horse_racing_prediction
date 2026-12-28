"""JRA baba HTML: going, weekly columns, and 野芝/洋芝 lengths.

The Nakayama and Hanshin pages are the official HTML saved on 2026-12-25.
Parsing stays offline. No request is made to jra.go.jp.
"""

from datetime import datetime
from pathlib import Path

from bs4 import BeautifulSoup

from backend.models.track import CourseType, TrackCondition, Weather
from backend.scrapers.jra_track_scraper import JRATrackScraper

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED = datetime(2026, 12, 25, 19, 8)


def _parse(name: str, venue: str):
    html = (FIXTURES / name).read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    return JRATrackScraper(headless_render="off")._parse_track_info(
        soup, venue, source="jra_html", fetched_at=FETCHED
    )


def _weekly_rows(info) -> list[tuple[str, str, float | None, bool]]:
    return [
        (item.date.date().isoformat(), item.weather.value, item.rainfall_mm, item.watering)
        for item in info.weekly_info
    ]


def test_nakayama_dirt_going_is_bad_not_good():
    info = _parse("jra_baba_nakayama_20261225.html", "中山")
    assert info.turf is not None and info.dirt is not None
    assert info.turf.condition == TrackCondition.HEAVY
    assert info.dirt.condition == TrackCondition.BAD
    assert info.dirt.condition != TrackCondition.GOOD


def test_hanshin_going_matches_the_printed_cells():
    info = _parse("jra_baba_hanshin_20261225.html", "阪神")
    assert info.turf is not None and info.dirt is not None
    assert info.turf.condition == TrackCondition.SLIGHTLY_HEAVY
    assert info.dirt.condition == TrackCondition.HEAVY


def test_going_fallback_does_not_read_good_inside_bad():
    html = """
    <html><body>
    <div class="data_list_unit">
      <div class="head"><h4>ダート</h4></div>
      <div class="content"><p>不良</p></div>
    </div>
    </body></html>
    """
    soup = BeautifulSoup(html, "lxml")
    scraper = JRATrackScraper(headless_render="off")
    assert scraper._extract_track_condition(soup, CourseType.DIRT) == TrackCondition.BAD


def test_labeled_going_still_reads_colon_lines():
    html = (FIXTURES / "jra_baba_weekly_clock_20261018.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    scraper = JRATrackScraper(headless_render="off")
    assert scraper._extract_track_condition(soup, CourseType.TURF) == TrackCondition.GOOD
    assert scraper._extract_track_condition(soup, CourseType.DIRT) == TrackCondition.SLIGHTLY_HEAVY


NAKAYAMA_WEEKLY = [
    ("2026-12-18", "雨後曇", 0.0, False),
    ("2026-12-19", "曇後雨", 0.0, False),
    ("2026-12-20", "曇", 23.5, False),
    ("2026-12-21", "晴後雨", 3.0, False),
    ("2026-12-22", "雨", 0.0, False),
    ("2026-12-23", "雨後曇", 0.0, False),
    ("2026-12-24", "曇", 21.5, False),
    ("2026-12-25", "晴", 4.0, False),
    ("2026-12-26", "晴", None, False),
    ("2026-12-27", "晴", None, False),
]

HANSHIN_WEEKLY_RAIN_AND_WATER = [
    ("2026-12-18", 0.0, False),
    ("2026-12-19", 0.0, False),
    ("2026-12-20", 3.0, False),
    ("2026-12-21", 0.0, False),
    ("2026-12-22", 0.0, False),
    ("2026-12-23", 5.0, False),
    ("2026-12-24", 0.0, False),
    ("2026-12-25", 9.5, False),
    ("2026-12-26", None, False),
    ("2026-12-27", None, False),
]


def test_nakayama_weekly_weather_and_rain_match_the_printed_days():
    info = _parse("jra_baba_nakayama_20261225.html", "中山")
    assert _weekly_rows(info) == NAKAYAMA_WEEKLY
    assert info.weekly_info[0].weather == Weather.RAINY_THEN_CLOUDY
    assert info.weekly_info[0].rainfall_mm == 0.0
    assert info.weekly_info[2].rainfall_mm == 23.5


def test_hanshin_weekly_rain_is_not_shifted_one_day_early():
    info = _parse("jra_baba_hanshin_20261225.html", "阪神")
    rows = [
        (item.date.date().isoformat(), item.rainfall_mm, item.watering) for item in info.weekly_info
    ]
    assert rows == HANSHIN_WEEKLY_RAIN_AND_WATER
    assert info.weekly_info[0].weather == Weather.CLOUDY_THEN_RAINY
    assert info.weekly_info[2].weather == Weather.CLOUDY_THEN_SUNNY
    assert info.weekly_info[7].rainfall_mm == 9.5


def test_tokyo_weekly_watering_stays_on_the_printed_day():
    html = (FIXTURES / "jra_baba_rendered_index.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    weekly = JRATrackScraper(headless_render="off")._extract_weekly_info(
        soup, datetime(2026, 10, 18)
    )
    assert [item.date.date().isoformat() for item in weekly] == [
        f"2026-10-{day:02d}" for day in range(9, 19)
    ]
    assert [item.watering for item in weekly] == [True] * 9 + [False]
    assert weekly[0].weather == Weather.RAINY_THEN_CLOUDY
    assert weekly[-1].weather == Weather.SUNNY
    assert weekly[-1].watering is False


def test_weekly_clock_table_without_a_corner_header_still_aligns():
    html = (FIXTURES / "jra_baba_weekly_clock_20261018.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "lxml")
    weekly = JRATrackScraper(headless_render="off")._extract_weekly_info(
        soup, datetime(2026, 10, 18)
    )
    assert [(item.date.date().isoformat(), item.weather.value) for item in weekly] == [
        ("2026-10-18", "晴"),
        ("2026-10-17", "曇"),
    ]


def test_nakayama_western_grass_is_not_the_native_length():
    info = _parse("jra_baba_nakayama_20261225.html", "中山")
    assert info.grass_info is not None
    assert info.grass_info.native_grass_cm == (6.0, 8.0)
    assert info.grass_info.western_grass_cm == (12.0, 16.0)


def test_hanshin_western_grass_is_not_the_native_length():
    info = _parse("jra_baba_hanshin_20261225.html", "阪神")
    assert info.grass_info is not None
    assert info.grass_info.native_grass_cm == (6.0, 8.0)
    assert info.grass_info.western_grass_cm == (10.0, 14.0)
