"""JRA official card, result, and odds parsers. No network."""

import re
from pathlib import Path

import pytest

from backend.scrapers.jra_odds import (
    JRAOddsScraper,
    parse_matrix,
    parse_win_place,
)
from backend.scrapers.jra_results import (
    JRAResultScraper,
    parse_result_html,
    result_html_is_final,
    result_html_is_partial,
)
from backend.scrapers.jra_scraper import JRAScraper
from backend.utils.date_utils import tokyo_now
from backend.utils.host_policy import HostCooldown

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED = tokyo_now()


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_card_reads_registration_pedigree_and_past_starts():
    scraper = JRAScraper()
    cname = scraper._parse_race_cname("pw01dde1007202604021120261206/A8")
    assert cname is not None
    card = scraper._parse_race_card(
        _read("jra_card_chukyo_20261206_11.html"), "202612060711", cname
    )
    assert card is not None
    assert card.race.race_name == "チャンピオンズカップ"
    assert card.race.track_type == "ダート"
    first = card.entries[0]
    assert first.horse_id == "2019102437"
    assert first.sire_name == "マクフィ"
    assert first.dam_name == "バイカターキン"
    assert first.damsire_name == "エンパイアメーカー"
    assert first.past_starts
    assert first.past_starts[0].venue == "京都"
    assert first.past_starts[0].rank == 4


def test_synthetic_scratch_is_not_a_starter_and_debut_has_no_past():
    scraper = JRAScraper()
    cname = scraper._parse_race_cname("pw01dde1007202604021120261206/A8")
    assert cname is not None
    scratch = scraper._parse_race_card(_read("jra_card_scratch_synthetic.html"), "202612060711", cname)
    assert scratch is not None
    names = [entry.horse_name for entry in scratch.entries]
    assert "非抽選馬" not in names
    assert any(entry.status == "scratched" for entry in scratch.entries)
    debut = scraper._parse_race_card(_read("jra_card_debut_synthetic.html"), "202612060601", cname)
    assert debut is not None
    assert debut.entries[0].past_starts == []
    assert debut.entries[0].horse_id == "2024000111"
    steeple = scraper._parse_race_card(
        _read("jra_card_steeple_synthetic.html"), "202611070808", cname
    )
    assert steeple is not None
    assert steeple.race.track_type == "障害"


def test_nakayama_result_payout_and_lap():
    html = _read("jra_result_nakayama_20261206_08.html")
    assert result_html_is_final(html)
    assert not result_html_is_partial(html)
    settled = parse_result_html(html, "202612060608", fetched_at=FETCHED, race_number=8)
    assert settled.result_phase == "confirmed"
    assert settled.complete
    assert settled.track_type == "ダート"
    assert settled.distance == 1200
    assert settled.results[0].horse_name == "ケンキョ"
    assert settled.results[0].popularity == 15
    assert settled.results[0].horse_id == "2020105949"
    win = next(row for row in settled.payouts if row.bet_type == "単勝")
    assert win.payout == 10390
    assert win.popularity == 15
    assert settled.race_furlongs
    assert settled.race_last_3f == "37.2"


def test_synthetic_dead_heat_and_unsettled_result():
    html = _read("jra_result_deadheat_synthetic.html")
    settled = parse_result_html(html, "202612060608", fetched_at=FETCHED, race_number=8)
    ranks = [row.rank for row in settled.results if row.status == "finished"]
    assert ranks.count(1) == 2
    assert any(row.status == "scratched" for row in settled.results)
    unsettled = _read("jra_result_unsettled_synthetic.html")
    assert not result_html_is_final(unsettled)
    parsed = parse_result_html(unsettled, "202612070601", fetched_at=FETCHED, race_number=1)
    assert parsed.result_phase == "provisional"
    assert parsed.payouts == []


def test_win_place_and_matrix_odds_do_not_invent_prices():
    win_html = _read("jra_odds_win_chukyo_20261206_11.html")
    quotes, _runners, note = parse_win_place(win_html, "202612060711", FETCHED)
    assert note is None
    first = next(quote for quote in quotes if quote.bet_type == "win" and quote.combination == "1")
    assert first.odds == 42.6
    assert first.source == "jra_html"
    place = next(quote for quote in quotes if quote.bet_type == "place" and quote.combination == "1")
    assert place.odds_min == 5.3
    assert place.odds_max == 9.3
    umaren, _note = parse_matrix(
        _read("jra_odds_umaren_chukyo_20261206_11.html"), "202612060711", FETCHED, "umaren"
    )
    assert any(quote.combination == "1-2" and quote.odds == 399.5 for quote in umaren)
    wide, _note = parse_matrix(
        _read("jra_odds_wide_chukyo_20261206_11.html"), "202612060711", FETCHED, "wide"
    )
    assert any(quote.odds_min == 247.9 and quote.odds_max == 255.6 for quote in wide)
    trio, _note = parse_matrix(
        _read("jra_odds_sanrenpuku_chukyo_20261206_11.html"),
        "202612060711",
        FETCHED,
        "sanrenpuku",
    )
    assert any(quote.combination == "1-2-4" and quote.odds == 1356.5 for quote in trio)
    withheld_html = _read("jra_odds_withheld_synthetic.html")
    withheld, runners, _note = parse_win_place(withheld_html, "202612060711", FETCHED)
    scratch = next(quote for quote in withheld if quote.combination == "2" and quote.bet_type == "win")
    assert scratch.odds is None
    assert scratch.withheld
    assert runners[0].horse_number == 2
    dash = next(quote for quote in withheld if quote.combination == "3" and quote.bet_type == "win")
    assert dash.odds is None


def test_odds_follow_links_and_cooldown_is_not_swallowed():
    pages = {
        "pw15oli00/6D": _read("jra_menu_shutuba_20261206.html").replace("accessD", "accessO").replace(
            "pw01dde1007202604021120261206/A8", "pw151ou1007202604021120261206Z/A6"
        ),
        "pw151ou1007202604021120261206Z/A6": _read("jra_odds_win_chukyo_20261206_11.html"),
        "pw154ou1007202604021120261206Z/32": _read("jra_odds_umaren_chukyo_20261206_11.html"),
    }
    calls: list[str] = []

    def post(url, data=None, headers=None, encoding=None):
        assert url.endswith("accessO.html")
        assert encoding == "cp932"
        calls.append(data["cname"])
        return pages[data["cname"]]

    scraper = JRAOddsScraper()
    scraper.http_client.post = post
    snapshot = scraper.get_race_odds("202612060711", ["win", "umaren"], fetched_at=FETCHED)
    assert snapshot.status == "result"
    assert any(quote.bet_type == "umaren" for quote in snapshot.quotes)
    assert calls[0] == "pw15oli00/6D"
    assert calls.count("pw151ou1007202604021120261206Z/A6") == 1

    def blocked(url, data=None, headers=None, encoding=None):
        raise HostCooldown("jra", 1_700_000_000.0)

    scraper.http_client.post = blocked
    scraper._html.clear()
    with pytest.raises(HostCooldown) as caught:
        scraper.get_race_odds("202612060711", ["win"], fetched_at=FETCHED)
    assert caught.value.host == "jra"
    assert caught.value.next_attempt_at == 1_700_000_000.0


def test_result_menu_stops_before_the_search_form():
    pages = {
        "pw01sli00/AF": _read("jra_menu_result_20261206.html"),
    }
    scraper = JRAResultScraper()

    def post(url, data=None, headers=None, encoding=None):
        assert data["cname"] != "pw01skl00999999/B3"
        return pages.get(data["cname"], "<html></html>")

    scraper.http_client.post = post
    settled = scraper.get_settled_race_result("202001010101", fetched_at=FETCHED)
    assert settled.warning == "history_beyond_menu_unavailable"
    assert settled.race_date is None or settled.results == []


def test_cli_help_matches_the_current_retry_policy(capsys, monkeypatch):
    from backend.cli import main

    monkeypatch.setattr("sys.argv", ["cli", "trends", "--help"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "5・10・20・40・60 分" in text
    assert "host-state resume <host> --confirm" in text
    assert "401（ログイン画面）は再試行しない" in text
    assert "再試行せず" not in text

    monkeypatch.setattr("sys.argv", ["cli", "card", "--circuit", "nar", "202612060711"])
    with pytest.raises(SystemExit):
        main()

    monkeypatch.setattr("sys.argv", ["cli", "horse", "2019102437"])
    main()
    assert "horse page is not supported until the JRA horse page is added" in capsys.readouterr().out


def test_source_tree_does_not_call_netkeiba_or_requests_directly():
    root = Path(__file__).resolve().parents[1] / "src"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if re.search(r"https?://\S*netkeiba\.com", text):
            assert path.name == "host_policy.py"
        if "import requests" in text or "import httpx" in text or "urlopen" in text:
            assert path.name == "http_client.py"
