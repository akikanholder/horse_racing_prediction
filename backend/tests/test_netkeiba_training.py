"""netkeiba の調教解析。外部へは出ない。"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.scrapers.netkeiba_training import (
    fetch_oikiri,
    import_oikiri,
    is_blocked_page,
    oikiri_url,
    parse_oikiri_html,
)
from backend.utils.egress import reset_live_cache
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


@pytest.fixture(autouse=True)
def _clear_live_egress():
    reset_live_cache()
    yield
    reset_live_cache()


def _trace() -> str:
    return "warp=off\nloc=JP\ngateway=off\nip=203.0.113.55\n"


def _rdap(asn: str) -> str:
    return json.dumps(
        {
            "country": "JP",
            "name": "OCN",
            "arin_originas0_originautnums": asn,
        }
    )


class _Fetch:
    def __init__(
        self,
        html: str = PAGE,
        *,
        asn: str = "4713",
        error: Exception | None = None,
        check_error: Exception | None = None,
    ):
        self.html = html
        self.asn = asn
        self.error = error
        self.check_error = check_error
        self.urls: list[str] = []

    def get(self, url: str, params=None, headers=None, encoding=None) -> str:
        self.urls.append(url)
        if "cdn-cgi/trace" in url or "rdap.org" in url:
            if self.check_error is not None:
                raise self.check_error
            if "cdn-cgi/trace" in url:
                return _trace()
            return _rdap(self.asn)
        if self.error is not None:
            raise self.error
        return self.html


def _oikiri_urls(fetch: _Fetch) -> list[str]:
    return [url for url in fetch.urls if "oikiri.html" in url]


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


def test_blocked_page_ignores_ordinary_oikiri_text_and_scripts():
    ordinary = PAGE.replace(
        "テストホース",
        "チャレンジカップ出走の Challenge Horse",
    ).replace(
        "動き良い",
        "captcha という語がコメントにある",
    )
    ordinary = ordinary.replace(
        "</body>",
        '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
        "<script>window.challenge = 'captcha';</script></body>",
    )
    assert is_blocked_page(ordinary) is False
    assert parse_oikiri_html(ordinary).status == "ok"
    named = (
        "<html><head><title>Challenge Cup 2026</title></head>"
        "<body><h1>第403回 調教</h1><table class='OikiriAll'>"
        "<tr class='Horse'><td class='HorseName'>Captchaではない馬</td>"
        "<td><div class='Workout' data-date='2026-11-20' data-course='美浦 坂路' "
        "data-time='52.8'></div></td></tr></table></body></html>"
    )
    assert is_blocked_page(named) is False
    assert parse_oikiri_html(named).status == "ok"


def test_blocked_page_detects_captcha_and_challenge_interstitials():
    assert is_blocked_page("<html>CAPTCHA</html>") is True
    assert parse_oikiri_html("<html>CAPTCHA</html>").status == "stopped"
    captcha_title = (
        "<html><head><title>CAPTCHA認証</title></head><body>" + ("wait " * 40) + "</body></html>"
    )
    assert is_blocked_page(captcha_title) is True
    japanese = "<html><head><title>キャプチャ認証</title></head><body>continue</body></html>"
    assert is_blocked_page(japanese) is True
    challenge = (
        "<html><head><title>Just a moment...</title></head><body>"
        + ("please wait " * 40)
        + "</body></html>"
    )
    assert is_blocked_page(challenge) is True
    form = (
        "<html><head><title>News</title></head><body>"
        '<form id="cf-challenge"></form>' + ("story " * 40) + "</body></html>"
    )
    assert is_blocked_page(form) is True
    heading = "<html><body><h1>Access Denied</h1><p>403 Forbidden</p></body></html>"
    assert is_blocked_page(heading) is True
    assert parse_oikiri_html(challenge).reason == "captcha"


def _long_refusal(marker: str) -> str:
    filler = "この案内は通常の説明文として十分な長さを持たせています。" * 4
    return (
        "<html><head><title>お知らせ</title></head><body>"
        f"<p>{filler}</p><p>{marker}</p>"
        "<p>詳細は時間をおいてから再度お試しください。担当窓口までご連絡ください。</p>"
        "</body></html>"
    )


def test_long_http200_refusal_without_title_or_table_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    pages = {
        "access_denied": _long_refusal("Access Denied"),
        "captcha": _long_refusal("captcha"),
        "robot": _long_refusal("ロボットではありません"),
        "traffic": _long_refusal("unusual traffic"),
        "denied_ja": _long_refusal("アクセスが拒否されました"),
        "recaptcha": (
            "<html><head><title>お知らせ</title></head><body>"
            "<p>" + ("確認のための説明文です。" * 8) + "</p>"
            '<iframe src="https://www.google.com/recaptcha/api2/anchor"></iframe>'
            "</body></html>"
        ),
    }
    for html in pages.values():
        assert "OikiriAll" not in html
        assert is_blocked_page(html) is True
        parsed = parse_oikiri_html(html)
        assert parsed.status == "stopped"
        assert parsed.reason == "captcha"
        fetch = _Fetch(html=html)
        fetched = _call(fetch)
        assert fetched.status == "stopped"
        assert fetched.reason == "captcha"
        assert len(_oikiri_urls(fetch)) == 1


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


def _call(fetch: _Fetch, now: datetime = NOW):
    return fetch_oikiri(RACE, kai=4, day_number=2, race_date=None, proof=None, fetch=fetch, now=now)


def test_a_saved_proof_does_not_send_when_the_live_asn_is_not_ocn(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    (tmp_path / "egress-proof.json").write_text(
        json.dumps(
            {
                "id": "brought-in",
                "asn": 4713,
                "org": "OCN",
                "country": "JP",
                "checked_at": NOW.isoformat(),
                "expires_at": (NOW + timedelta(minutes=10)).isoformat(),
                "matched_by": "asn",
            }
        ),
        encoding="utf-8",
    )
    fetch = _Fetch(asn="9999")
    result = _call(fetch)
    assert result.status == "stopped"
    assert result.reason == "asn_not_allowed"
    assert _oikiri_urls(fetch) == []
    saved = (tmp_path / "egress-denials.jsonl").read_text(encoding="utf-8")
    assert "203.0.113.55" not in saved
    assert "9999" in saved


def test_a_check_timeout_does_not_send(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(check_error=TimeoutError("rdap down"))
    result = _call(fetch)
    assert result.status == "stopped"
    assert result.reason == "trace_unreachable"
    assert _oikiri_urls(fetch) == []


def test_only_as4713_sends_and_a_later_request_rechecks_after_the_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(html="<html><p>空</p></html>")
    first = _call(fetch)
    assert first.status == "parse_error"
    assert len(_oikiri_urls(fetch)) == 1
    assert len(_oikiri_urls(fetch)) == 1
    rdap_after_first = sum(1 for url in fetch.urls if "rdap.org" in url)
    _call(fetch, NOW + timedelta(seconds=30))
    assert len(_oikiri_urls(fetch)) == 2
    assert sum(1 for url in fetch.urls if "rdap.org" in url) == rdap_after_first
    _call(fetch, NOW + timedelta(seconds=61))
    assert len(_oikiri_urls(fetch)) == 3
    assert sum(1 for url in fetch.urls if "rdap.org" in url) == rdap_after_first + 1


def test_refusal_stops_on_the_first_oikiri_response(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(error=ResponseRefused("returned 403", status=403, reason="http_403"))
    result = _call(fetch)
    assert result.status == "stopped"
    assert result.requests == 1
    assert len(_oikiri_urls(fetch)) == 1


def test_cached_race_is_not_fetched_again(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch()
    first = _call(fetch)
    second = _call(fetch)
    assert first.status == "ok"
    assert second.status == "ok"
    assert len(_oikiri_urls(fetch)) == 1
    assert second.by_horse["テストホース"][0].time == "52.8"


def test_import_parses_a_local_file_and_a_gate_error_propagates(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    page = tmp_path / "page.html"
    page.write_text(PAGE, encoding="utf-8")
    imported = import_oikiri(RACE, page, kai=4, day_number=2, race_date=None, proof=None, now=NOW)
    assert imported.status == "ok"
    fetch = _Fetch()
    assert _call(fetch).requests == 0

    class _Gate:
        def get(self, url: str, params=None, headers=None, encoding=None) -> str:
            raise HostStopped("netkeiba", "http_403")

    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "other"))
    with pytest.raises(HostStopped):
        fetch_oikiri(RACE, kai=4, day_number=2, race_date=None, proof=None, fetch=_Gate(), now=NOW)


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
