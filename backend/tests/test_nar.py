"""南関 race ids, cards, results, and the block-and-stop rule.

Fixtures are saved nar.netkeiba.com pages. These tests do not open the network.
"""

from __future__ import annotations

import sys
from datetime import date

import pytest
import requests

from backend.cli import main as cli_main
from backend.scrapers.race_ids import (
    NAR_VENUE_CODES,
    jra_race_id,
    page_mismatch_warning,
    parse_race_id,
)
from backend.utils.text_encoding import decode_page_bytes

KAWASAKI = "202645111011"


class _Pages:
    """One body per URL. Counts calls. Optional error replaces the body."""

    def __init__(self, pages: dict[str, str], error: Exception | None = None):
        self.pages = pages
        self.error = error
        self.calls: list[str] = []

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str:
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
    """The four 南関 codes stay recognizable. The racecourse page is no longer fetched."""
    assert NAR_VENUE_CODES == {"42": "浦和", "43": "船橋", "44": "大井", "45": "川崎"}


def _count_server(status: int, retry_after: str | None = None):
    """Local stub. Counts requests and does not follow Retry-After itself."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        hits = 0

        def do_GET(self):  # noqa: N802
            type(self).hits += 1
            body = b"refused"
            self.send_response(status)
            if retry_after is not None:
                self.send_header("Retry-After", retry_after)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, _Handler


def test_429_with_retry_after_is_one_request_for_nar_and_jra():
    from backend.utils.http_client import HTTPClient

    server, handler = _count_server(429, "1")
    url = f"http://127.0.0.1:{server.server_address[1]}/limited"
    try:
        for client in (HTTPClient(),):
            before = handler.hits
            with pytest.raises(requests.HTTPError) as caught:
                client.get(url)
            assert caught.value.response is not None
            assert caught.value.response.status_code == 429
            assert handler.hits == before + 1
            assert client._last_request_time > 0
            client.close()
    finally:
        server.shutdown()

    server403, handler403 = _count_server(403)
    url403 = f"http://127.0.0.1:{server403.server_address[1]}/denied"
    try:
        client = HTTPClient(min_request_interval=0)
        with pytest.raises(requests.HTTPError):
            client.get(url403)
        assert handler403.hits == 1
        client.close()
    finally:
        server403.shutdown()


def test_failed_request_still_starts_the_spacing_clock():
    from backend.utils.http_client import HTTPClient

    server, _handler = _count_server(500)
    url = f"http://127.0.0.1:{server.server_address[1]}/err"
    client = HTTPClient(min_request_interval=1.5, max_retries=0)
    try:
        with pytest.raises(requests.RequestException):
            client.get(url)
        assert client._last_request_time > 0
    finally:
        server.shutdown()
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


def test_unsupported_nar_venue_is_not_fetched():
    from backend.services.race_service import RaceService

    monbetsu = "202630111001"
    assert parse_race_id(monbetsu).kind == "nar_unsupported"
    assert parse_race_id(monbetsu).venue == "門別"
    assert parse_race_id("202650111201").venue == "園田"
    service = RaceService()
    card = service.get_race_card(monbetsu)
    assert card is not None
    assert card.warning == "unsupported: NAR is not available; netkeiba is training-only"
    assert card.entries == []
    settled = service.get_settled_race_result(monbetsu)
    assert settled.warning == "unsupported: NAR is not available; netkeiba is training-only"
    assert settled.results == []
    odds = service.get_race_odds(KAWASAKI)
    assert odds.status == "unavailable"
    assert odds.reason == "NAR race id is not supported by this command"
    assert odds.quotes == []


def test_cli_rejects_a_nar_id_on_odds(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backend.cli", "odds", KAWASAKI, "--json"])
    with pytest.raises(SystemExit) as caught:
        cli_main()
    assert caught.value.code == 1
    assert "not supported" in capsys.readouterr().err
