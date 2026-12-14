"""netkeiba の調教解析。外部へは出ない。"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.scrapers.netkeiba_training import (
    fetch_oikiri,
    import_oikiri,
    oikiri_url,
    parse_oikiri_html,
)
from backend.utils.egress import EgressProof
from backend.utils.host_policy import (
    CapExceeded,
    HostStopped,
    PolicyViolation,
    ResponseRefused,
    host_for_url,
)
from backend.utils.shared_gate import RequestSpec, SharedGate

NOW = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)
RACE = "202612060711"
PAGE = """<!DOCTYPE html>
<html><head><title>中間の調教全て</title></head>
<body><table class="OikiriAll">
<tr class="Horse"><td class="HorseName">テストホース</td>
<td><div class="Workout" data-date="2026-11-20" data-course="美浦 坂路" data-distance="4F" data-time="52.8">
<span class="Split" data-label="3F">13.2</span>
<span class="Comment">動き良い</span>
</div>
<div class="Workout" data-date="2026-12-05" data-course="美浦 ウッド" data-time="48.1"></div>
</td></tr>
</table></body></html>
"""
LOGIN = "<html><head><title>ログイン</title></head><body><form action='/account/login'></form></body></html>"


def _proof() -> EgressProof:
    return EgressProof(
        id="proof1",
        asn=None,
        org=None,
        country="JP",
        checked_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
        matched_by="network",
    )


class _Fetch:
    def __init__(self, html: str = PAGE, *, error: Exception | None = None):
        self.html = html
        self.error = error
        self.urls: list[str] = []

    def get(self, url: str, params=None, headers=None, encoding=None) -> str:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.html


def test_parser_keeps_only_printed_fields_and_rejects_a_bad_page():
    parsed = parse_oikiri_html(PAGE)
    assert parsed.status == "ok"
    rows = parsed.by_horse["テストホース"]
    assert rows[0].time == "52.8"
    assert rows[0].comment == "動き良い"
    assert rows[0].rider is None
    assert rows[0].gait is None
    assert rows[0].partner_note is None
    assert rows[0].final_workout is None
    assert rows[0].source == "netkeiba"
    assert rows[0].splits[0].label == "3F"
    assert rows[1].comment is None
    assert parse_oikiri_html("<html><p>空</p></html>").status == "parse_error"
    assert parse_oikiri_html(LOGIN).status == "login_required"
    assert parse_oikiri_html("<html>captcha</html>").status == "stopped"


def test_url_is_only_the_oikiri_page_and_other_paths_are_refused():
    url = oikiri_url(RACE, kai=4, day_number=2)
    assert url == "https://race.netkeiba.com/race/oikiri.html?race_id=202607040211&type=1"
    assert oikiri_url("not-a-race") is None
    source = Path(__file__).resolve().parents[1].joinpath("src/scrapers/netkeiba_training.py")
    text = source.read_text(encoding="utf-8")
    tree = ast.parse(text)
    assert "urlopen" not in text
    assert "import requests" not in text
    assert "import httpx" not in text
    assert "shutuba" not in text
    assert "netkeiba.com" not in text
    assert "/race/oikiri.html" in text
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert "requests" not in imported
    assert "httpx" not in imported
    with pytest.raises(PolicyViolation):
        host_for_url("https://race.netkeiba.com/race/shutuba.html")
    with pytest.raises(PolicyViolation):
        host_for_url("https://db.netkeiba.com/horse/1")
    assert host_for_url(url) == "netkeiba"


def test_without_proof_no_request_is_sent(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch()
    result = fetch_oikiri(
        RACE,
        kai=4,
        day_number=2,
        race_date=None,
        proof=None,
        fetch=fetch,
        now=NOW,
    )
    assert result.status == "not_collected"
    assert result.reason == "egress_not_allowed"
    assert fetch.urls == []


def test_refusal_stops_on_the_first_response(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(error=ResponseRefused("returned 403", status=403, reason="http_403"))
    result = fetch_oikiri(
        RACE, kai=4, day_number=2, race_date=None, proof=_proof(), fetch=fetch, now=NOW
    )
    assert result.status == "stopped"
    assert result.requests == 1
    assert len(fetch.urls) == 1


def test_cached_race_is_not_fetched_again(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch()
    first = fetch_oikiri(
        RACE, kai=4, day_number=2, race_date=None, proof=_proof(), fetch=fetch, now=NOW
    )
    second = fetch_oikiri(
        RACE, kai=4, day_number=2, race_date=None, proof=_proof(), fetch=fetch, now=NOW
    )
    assert first.status == "ok"
    assert second.status == "ok"
    assert len(fetch.urls) == 1
    assert second.by_horse["テストホース"][0].time == "52.8"


def test_import_needs_a_proof_and_a_gate_error_propagates(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    page = tmp_path / "page.html"
    page.write_text(PAGE, encoding="utf-8")
    denied = import_oikiri(RACE, page, kai=4, day_number=2, race_date=None, proof=None, now=NOW)
    assert denied.status == "not_collected"
    imported = import_oikiri(
        RACE, page, kai=4, day_number=2, race_date=None, proof=_proof(), now=NOW
    )
    assert imported.status == "ok"
    fetch = _Fetch()
    assert (
        fetch_oikiri(
            RACE, kai=4, day_number=2, race_date=None, proof=_proof(), fetch=fetch, now=NOW
        ).requests
        == 0
    )

    class _Gate:
        def get(self, url: str, params=None, headers=None, encoding=None) -> str:
            raise HostStopped("netkeiba", "http_403")

    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "other"))
    with pytest.raises(HostStopped):
        fetch_oikiri(
            RACE, kai=4, day_number=2, race_date=None, proof=_proof(), fetch=_Gate(), now=NOW
        )


def test_daily_cap_stops_the_81st_oikiri_request(tmp_path: Path):
    class _Clock:
        def __init__(self) -> None:
            self.now = 1_700_000_000.0

        def clock(self) -> float:
            return self.now

        def sleeper(self, seconds: float) -> None:
            self.now += seconds

    clock = _Clock()
    gate = SharedGate(tmp_path, clock=clock.clock, sleeper=clock.sleeper, jitter=lambda: 0.0)
    url = oikiri_url(RACE, kai=4, day_number=2)
    assert url is not None

    def send(_spec: RequestSpec) -> str:
        return "ok"

    for index in range(80):
        if index == 40:
            clock.now += 3600
        gate.transact(RequestSpec("GET", url), send)
    with pytest.raises(CapExceeded) as caught:
        gate.transact(RequestSpec("GET", url), send)
    assert caught.value.scope == "daily_cap"
