"""接続元の判定。外部へは出ない。IP はログと保存ファイルに残さない。"""

from __future__ import annotations

import gc
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest

from backend.datalab import provisional
from backend.utils.egress import (
    PROOF_TTL,
    AllowList,
    check_self,
    judge,
    live_allows_netkeiba,
    load_allow,
    load_proof,
    reset_live_cache,
)
from backend.utils.host_policy import HostCooldown

IP = "203.0.113.55"
NOW = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)


def _trace(*, warp: str = "off", loc: str = "JP", gateway: str = "off", ip: str = IP) -> str:
    return f"warp={warp}\nloc={loc}\ngateway={gateway}\nip={ip}\n"


def _rdap(
    *,
    asn: str | None = None,
    name: str = "EXAMPLE-NET",
    org: str = "Example Org",
    country: str = "JP",
) -> str:
    payload: dict[str, object] = {
        "objectClassName": "ip network",
        "name": name,
        "country": country,
        "entities": [{"vcardArray": ["vcard", [["fn", {}, "text", org]]]}],
    }
    if asn is not None:
        payload["arin_originas0_originautnums"] = asn
    return json.dumps(payload)


class _Fetch:
    def __init__(self, trace: str, rdap: str | None = None, *, fail_rdap: bool = False):
        self.trace = trace
        self.rdap = rdap
        self.fail_rdap = fail_rdap
        self.urls: list[str] = []

    def get(self, url: str, params=None, headers=None, encoding=None) -> str:
        logging.getLogger("backend.utils.http_client").debug("Requesting: %s", url)
        self.urls.append(url)
        if "cdn-cgi/trace" in url:
            return self.trace
        if self.fail_rdap:
            raise TimeoutError("rdap down")
        if self.rdap is None:
            raise AssertionError(url)
        return self.rdap


def test_allow_file_matches_the_provisional_default():
    allow = load_allow()
    assert allow.asns == (4713,)
    assert allow.country == "JP"
    assert allow.networks == ()


def test_swapping_p22_breaks_the_file_match(monkeypatch):
    monkeypatch.setitem(provisional._OVERRIDES, "P22", {"asns": [1], "country": "US"})
    allow = load_allow()
    assert list(allow.asns) != [1]


def test_warp_country_and_malformed_traces_are_not_allowed():
    assert judge(_trace(warp="on"), _rdap(asn="4713")).reason == "warp_egress"
    assert judge(_trace(gateway="on"), _rdap(asn="4713")).reason == "warp_egress"
    assert judge(_trace(loc="US"), _rdap(asn="4713")).reason == "country"
    assert judge("not a trace", _rdap(asn="4713")).reason == "trace_malformed"
    assert judge(_trace(), None).reason == "rdap_unreachable"
    assert judge(_trace(), "{").reason == "rdap_malformed"
    assert judge(_trace(), _rdap(asn="4713", org="Cloudflare, Inc.")).reason == "warp_egress"


def test_asn_in_an_extension_can_allow_and_a_normal_body_cannot():
    allowed = judge(_trace(), _rdap(asn="4713"))
    assert allowed.allowed is True
    assert allowed.matched_by == "asn"
    assert allowed.asn == 4713
    missing = judge(_trace(), _rdap())
    assert missing.allowed is False
    assert missing.reason == "asn_not_in_rdap"
    other = judge(_trace(), _rdap(asn="9999"))
    assert other.reason == "asn_not_allowed"
    named = judge(
        _trace(),
        _rdap(name="OCN-NET", org="NTT Communications"),
        allow=AllowList(asns=(4713,), country="JP", networks=("OCN-NET",)),
    )
    assert named.allowed is True
    assert named.matched_by == "network"
    assert named.asn is None


def test_check_self_drops_the_ip_from_logs_and_the_proof(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(_trace(), _rdap(asn="4713", org="Open Computer Network"))
    caplog.set_level(logging.DEBUG)
    proof = check_self(fetch, now=NOW)
    assert proof is not None
    assert proof.asn == 4713
    assert proof.expires_at - proof.checked_at == PROOF_TTL
    saved = (tmp_path / "egress-proof.json").read_text(encoding="utf-8")
    assert IP not in saved
    assert IP not in caplog.text
    assert load_proof(proof.id, now=NOW) is not None
    assert load_proof(proof.id, now=NOW + timedelta(minutes=11)) is None
    assert load_proof("other", now=NOW) is None
    assert any(url.startswith("https://rdap.org/ip/") for url in fetch.urls)
    assert all("netkeiba" not in url for url in fetch.urls)


def test_warp_does_not_call_rdap_and_a_gate_error_is_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    fetch = _Fetch(_trace(warp="on"), _rdap(asn="4713"))
    assert check_self(fetch, now=NOW) is None
    assert len(fetch.urls) == 1

    class _Gate:
        def get(self, url: str, params=None, headers=None, encoding=None) -> str:
            raise HostCooldown("egress-check", 10.0)

    with pytest.raises(HostCooldown):
        check_self(_Gate(), now=NOW)


def test_live_cache_is_tied_to_the_fetch_object_not_its_id(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path))
    reset_live_cache()
    allowed = _Fetch(_trace(), _rdap(asn="4713"))
    first = live_allows_netkeiba(allowed, now=NOW)
    assert first.allowed is True
    reused = live_allows_netkeiba(allowed, now=NOW + timedelta(seconds=30))
    assert reused.allowed is True
    assert sum(1 for url in allowed.urls if "rdap.org" in url) == 1

    other = _Fetch(_trace(), _rdap(asn="9999"))
    denied = live_allows_netkeiba(other, now=NOW)
    assert denied.allowed is False
    assert denied.reason == "asn_not_allowed"
    assert any("rdap.org" in url for url in other.urls)

    old_id = id(allowed)
    del allowed
    gc.collect()
    replacement = None
    held: list[_Fetch] = []
    for _ in range(20000):
        candidate = _Fetch(_trace(), _rdap(asn="9999"))
        if id(candidate) == old_id:
            replacement = candidate
            break
        held.append(candidate)
    if replacement is None:
        replacement = _Fetch(_trace(), _rdap(asn="9999"))
    after_gc = live_allows_netkeiba(replacement, now=NOW)
    assert after_gc.allowed is False
    assert after_gc.reason == "asn_not_allowed"
    assert any("cdn-cgi/trace" in url for url in replacement.urls)
    reset_live_cache()
