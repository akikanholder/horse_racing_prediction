"""南関 race ids, cards, results, and the block-and-stop rule.

Fixtures are saved nar.netkeiba.com pages. These tests do not open the network.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import requests

from backend.cli import main as cli_main
from backend.scrapers.jra_scraper import JRAScraper
from backend.scrapers.nar_scraper import (
    NAR_BIAS_UNPUBLISHED,
    NAR_NO_CUSHION,
    NarScraper,
    nar_client,
)
from backend.scrapers.race_ids import (
    NAR_VENUE_CODES,
    jra_race_id,
    page_mismatch_warning,
    parse_race_id,
)
from backend.utils.text_encoding import decode_page_bytes

FIXTURES = Path(__file__).parent / "fixtures"
KAWASAKI = "202645111011"
SHUTUBA = (FIXTURES / "nar_kawasaki_202645111011_shutuba.html").read_text(encoding="utf-8")
RESULT = (FIXTURES / "nar_kawasaki_202645111011_result.html").read_text(encoding="utf-8")
COURSES = (FIXTURES / "nar_racecourse_nankan.html").read_text(encoding="utf-8")


class _Pages:
    """One body per URL. Counts calls. Optional error replaces the body."""

    def __init__(self, pages: dict[str, str], error: Exception | None = None):
        self.pages = pages
        self.error = error
        self.calls: list[str] = []

    def get(self, url: str, params: dict | None = None, headers: dict | None = None, encoding: str | None = None) -> str:
        del headers
        self.calls.append(url)
        self.encoding = encoding
        if self.error is not None:
            raise self.error
        return self.pages.get(url, "")

    def close(self) -> None:
        return None


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    error = requests.HTTPError(f"http {status}")
    error.response = response
    return error


def _scraper(pages: dict[str, str], error: Exception | None = None) -> tuple[NarScraper, _Pages]:
    client = _Pages(pages, error)
    scraper = NarScraper(http_client=client, headless_render="off", fetch_mode="html")  # type: ignore[arg-type]
    return scraper, client


def test_nar_and_jra_race_ids_stay_distinct():
    kawasaki = parse_race_id(KAWASAKI)
    assert kawasaki.kind == "nar"
    assert kawasaki.venue_code == "45"
    assert kawasaki.venue == "川崎"
    assert kawasaki.race_date == date(2026, 11, 10)
    assert kawasaki.race_number == 11
    assert kawasaki.kai is None
    assert kawasaki.day_number is None
    assert parse_race_id("202642111011").venue == "浦和"
    assert parse_race_id("202643120501").venue == "船橋"
    assert parse_race_id("202644110812").venue == "大井"

    tokyo = parse_race_id("202605050811")
    assert tokyo.kind == "netkeiba"
    assert tokyo.venue == "東京"
    assert tokyo.kai == 5
    assert tokyo.day_number == 8
    assert tokyo.race_date is None
    assert parse_race_id("202611010511").kind == "project"
    assert jra_race_id(date(2026, 11, 1), "05", 11) == "202611010511"
    assert parse_race_id("not-a-race").kind is None

    assert (
        page_mismatch_warning(
            KAWASAKI,
            venue="川崎",
            round_number=9,
            day_number=2,
            race_number=11,
            race_date=date(2026, 11, 10),
        )
        is None
    )
    assert "kai" in (
        page_mismatch_warning("202605050811", venue="東京", round_number=4, day_number=8) or ""
    )


def test_venue_codes_match_the_racecourse_list():
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(COURSES, "lxml")
    found: dict[str, str] = {}
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href"))
        if "jyo_cd=" not in href:
            continue
        code = href.split("jyo_cd=", 1)[1][:2]
        name = anchor.get_text(" ", strip=True).replace("競馬場", "")
        found[code] = name
    assert found == NAR_VENUE_CODES


def test_kawasaki_card_keeps_night_post_bad_going_and_raw_class():
    scraper, client = _scraper({f"{NarScraper.BASE_URL}/race/shutuba.html": SHUTUBA})
    card = scraper.get_race_card(KAWASAKI)

    assert card is not None
    assert client.calls == [f"{NarScraper.BASE_URL}/race/shutuba.html"]
    assert client.encoding is None
    race = card.race
    assert race.venue == "川崎"
    assert race.venue_code == "45"
    assert race.race_date == date(2026, 11, 10)
    assert race.race_number == 11
    assert race.round_number == 9
    assert race.post_time == "20:15+09:00"
    assert race.post_time_source == "nar_html"
    assert race.post_time_fetched_at is not None
    assert race.post_time_fetched_at.utcoffset() is not None
    assert race.post_time_fetched_at.isoformat().endswith("+09:00")
    assert race.track_type == "ダート"
    assert race.distance == 2100
    assert race.direction == "左"
    assert race.track_condition == "不良"
    assert race.track_condition_raw == "不"
    assert race.track_condition_source == "nar_html"
    assert race.track_condition_fetched_at is not None
    assert race.track_condition_fetched_at.isoformat().endswith("+09:00")
    assert race.race_class == "OP"
    assert race.race_grade == "OP"
    assert race.race_class != "オープン"
    assert race.weather == "曇"
    assert race.entry_count == 12
    assert len(card.entries) == 12
    assert card.entries[0].horse_name == "セイカメテオポリス"
    assert card.entries[0].source == "nar_html"
    assert card.entries[0].fetched_at is not None
    assert card.entries[0].status == "entered"
    assert race.track_bias is not None
    assert race.track_bias.going == "不良"
    assert race.track_bias.inside_outside is None
    assert race.track_bias.pace_bias is None
    assert race.track_bias.source is None
    assert race.track_bias.warning == NAR_BIAS_UNPUBLISHED
    assert card.warning is None or "accessD" not in card.warning


def test_nar_class_labels_stay_raw():
    html = """
    <html><head><title>テスト 出馬表 | 2026年11月10日 川崎1R</title></head><body>
      <div class="RaceName">C1選抜</div>
      <div class="RaceData02"><span>9回</span><span>川崎</span><span>2日目</span>
        <span>{label}</span><span>12頭</span></div>
      <div class="RaceData01">15:10発走 / <span>ダ1400m</span> (左) / 天候:晴
        <span class="Item04">/ 馬場:稍</span></div>
    </body></html>
    """
    for label in ("C1", "C2", "B2B3", "選抜"):
        scraper, _client = _scraper({f"{NarScraper.BASE_URL}/race/shutuba.html": html.format(label=label)})
        card = scraper.get_race_card("202645111001")
        assert card is not None
        assert card.race.race_class == label
        assert card.race.track_condition == "稍重"
        assert card.race.track_condition_raw == "稍"
        assert card.race.race_class not in {"未勝利", "1勝クラス", "オープン"}


def test_kawasaki_result_payouts_skip_jra():
    scraper, client = _scraper({f"{NarScraper.BASE_URL}/race/result.html": RESULT})
    settled = scraper.get_settled_race_result(KAWASAKI)

    assert client.calls == [f"{NarScraper.BASE_URL}/race/result.html"]
    assert all("jra.go.jp" not in url for url in client.calls)
    assert settled.venue == "川崎"
    assert settled.race_date == date(2026, 11, 10)
    assert settled.track_condition == "不良"
    assert settled.track_condition_raw == "不"
    assert settled.race_class == "OP"
    assert settled.complete is True
    assert settled.result_phase == "confirmed"
    assert settled.source == "nar_html"
    assert settled.fetched_at.isoformat().endswith("+09:00")
    assert settled.results[0].horse_name == "ヒーローコール"
    assert settled.results[0].source == "nar_html"
    assert settled.results[0].fetched_at is not None
    by_type: dict[str, list[tuple[str, int, int | None]]] = {}
    for payout in settled.payouts:
        by_type.setdefault(payout.bet_type, []).append(
            (payout.combination, payout.payout, payout.popularity)
        )
        assert payout.source == "nar_html"
        assert payout.fetched_at is not None
        assert payout.fetched_at.isoformat().endswith("+09:00")
    assert by_type["単勝"] == [("10", 760, 4)]
    assert ("10", 170, 3) in by_type["複勝"]
    assert by_type["ワイド"] == [("7-10", 740, 10), ("6-10", 380, 4), ("6-7", 330, 2)]
    assert by_type["馬連"] == [("7-10", 3170, 11)]
    assert by_type["3連複"] == [("6-7-10", 1880, 6)]
    assert by_type["枠連"] == [("6-7", 1680, 8)]
    assert by_type["枠単"] == [("7-6", 4950, 22)]
    assert by_type["馬単"] == [("10-7", 5280, 18)]
    assert by_type["3連単"] == [("10-7-6", 16230, 50)]
    assert settled.warning is None or "JRA" not in settled.warning


def test_block_stops_without_a_second_request():
    captcha = "<html><head><title>CAPTCHA認証</title></head><body>画像認証</body></html>"
    cases = [
        (_http_error(403), "403"),
        (_http_error(429), "429"),
        (None, "captcha"),
    ]
    for error, token in cases:
        body = captcha if error is None else ""
        scraper, client = _scraper(
            {f"{NarScraper.BASE_URL}/race/shutuba.html": body},
            error=error,
        )
        card = scraper.get_race_card(KAWASAKI)
        assert card is not None
        assert client.calls == [f"{NarScraper.BASE_URL}/race/shutuba.html"]
        assert card.entries == []
        assert card.warning is not None and token in card.warning
        assert card.race.track_condition is None
        settled_scraper, settled_client = _scraper(
            {f"{NarScraper.BASE_URL}/race/result.html": body},
            error=error,
        )
        settled = settled_scraper.get_settled_race_result(KAWASAKI)
        assert settled_client.calls == [f"{NarScraper.BASE_URL}/race/result.html"]
        assert settled.results == []
        assert settled.payouts == []
        assert settled.warning is not None and token in settled.warning
        if token == "429":
            assert settled.blocked_reason == "http_429"
            assert settled.http_status == 429
        if token == "403":
            assert settled.blocked_reason == "http_403"
            assert settled.http_status == 403
        if token == "captcha":
            assert settled.blocked_reason == "captcha"
            assert settled.http_status is None


def test_nar_client_spaces_requests_and_does_not_retry_429():
    client = nar_client()
    assert client.min_request_interval >= 1.5
    assert 429 not in client.retry_statuses
    client.close()


def test_euc_jp_and_cp932_pages_decode():
    euc = "<html><head><meta charset='euc-jp'></head><body>馬場:不 20:15発走</body></html>".encode(
        "euc_jp"
    )
    assert "馬場:不" in decode_page_bytes(euc, requested=None)
    shifted = "<html><head><meta charset='shift_jis'></head><body>馬場:不</body></html>".encode(
        "cp932"
    )
    assert "馬場:不" in decode_page_bytes(shifted, requested="utf-8")


def test_cli_card_result_and_track_json(monkeypatch, capsys):
    pages = {
        f"{NarScraper.BASE_URL}/race/shutuba.html": SHUTUBA,
        f"{NarScraper.BASE_URL}/race/result.html": RESULT,
    }
    client = _Pages(pages)

    class _Fixed(NarScraper):
        def __init__(self, fetch_mode: str = "html"):
            super().__init__(http_client=client, headless_render="off", fetch_mode="html")  # type: ignore[arg-type]

    monkeypatch.setattr("backend.services.race_service.NarScraper", _Fixed)

    def _no_jra(self, race_id: str):  # type: ignore[no-untyped-def]
        raise AssertionError(f"JRA card opened for {race_id}")

    monkeypatch.setattr(JRAScraper, "get_race_card", _no_jra)
    monkeypatch.setattr(sys, "argv", ["backend.cli", "card", KAWASAKI, "--json"])
    cli_main()
    card = json.loads(capsys.readouterr().out)
    assert card["race"]["venue"] == "川崎"
    assert card["race"]["post_time"] == "20:15+09:00"
    assert card["race"]["track_condition"] == "不良"
    assert card["race"]["track_condition_raw"] == "不"
    assert card["race"]["race_date"] == "2026-11-10"
    assert card["entries"][0]["source"] == "nar_html"

    monkeypatch.setattr(sys, "argv", ["backend.cli", "result", KAWASAKI, "--circuit", "nar", "--json"])
    cli_main()
    settled = json.loads(capsys.readouterr().out)
    assert settled["race_id"] == KAWASAKI
    assert settled["source"] == "nar_html"
    assert settled["track_condition_raw"] == "不"
    assert settled["payouts"][0]["bet_type"] == "単勝"
    assert settled["fetched_at"].endswith("+09:00")
    assert "JRA official payout" not in (settled["warning"] or "")

    monkeypatch.setattr(
        sys, "argv", ["backend.cli", "track", "--race-id", KAWASAKI, "--json"]
    )
    cli_main()
    track = json.loads(capsys.readouterr().out)
    assert set(track) == {"nar"}
    assert track["nar"]["racecourse"] == "川崎"
    assert track["nar"]["dirt"]["condition"] == "不良"
    assert track["nar"]["dirt"]["condition_source"] == "nar_html"
    assert track["nar"]["dirt"]["cushion"] is None
    assert track["nar"]["post_time"] == "20:15+09:00"
    assert NAR_NO_CUSHION in (track["nar"]["warning"] or "")
    assert "jra.go.jp" not in "".join(client.calls)


def test_track_without_a_race_id_does_not_fetch(monkeypatch, capsys):
    client = _Pages({})

    class _Fixed(NarScraper):
        def __init__(self, fetch_mode: str = "html"):
            super().__init__(http_client=client, headless_render="off", fetch_mode="html")  # type: ignore[arg-type]

    monkeypatch.setattr("backend.services.race_service.NarScraper", _Fixed)
    monkeypatch.setattr(sys, "argv", ["backend.cli", "track", "--venue", "川崎", "--json"])
    cli_main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["nar"]["racecourse"] is None
    assert "race_id" in (payload["nar"]["warning"] or "")
    assert client.calls == []
