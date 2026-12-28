"""接続元を確かめる。出口は変えない。IP は判定にだけ使い、残さない。

RDAP の IP 応答には、通常 BGP の ASN が無い。ASN の欄が応答にあればそれを使い、
無ければ許可リストのネットワーク名と組織名で照合する。新しい照会ホストは足さない。
"""

from __future__ import annotations

import json
import logging
import uuid
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from backend.datalab.convert import egress_asns, egress_country
from backend.scrapers.jra_gate import raise_if_gate
from backend.utils.host_policy import state_dir

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
RDAP_URL = "https://rdap.org/ip/"
PROOF_TTL = timedelta(minutes=10)
LIVE_TTL = timedelta(seconds=60)
_ALLOW_PATH = Path(__file__).with_name("egress_allow.json")
_PROOF_NAME = "egress-proof.json"
_DENIAL_NAME = "egress-denials.jsonl"
# プロセス内だけ。ファイルの proof は取得を許可しない。
# キーは ``fetch`` そのもの。``id()`` は使わない。回収後に同じ id が再利用されても、
# 前の判定は残らない。弱参照できない ``fetch`` はキャッシュしない。
_LIVE: weakref.WeakKeyDictionary[Fetch, tuple[datetime, Decision]] = weakref.WeakKeyDictionary()
_ASN_FIELDS = ("arin_originas0_originautnums", "originAutnum", "asn")
logger = logging.getLogger(__name__)


class Fetch(Protocol):
    """``HTTPClient.get`` と同じ。テストは偽の実装を渡す。"""

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str: ...


@dataclass(frozen=True)
class AllowList:
    asns: tuple[int, ...]
    country: str
    networks: tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    """許可しないときは proof を書かない。``reason`` に IP は入れない。"""

    allowed: bool
    reason: str
    asn: int | None = None
    org: str | None = None
    country: str | None = None
    matched_by: str | None = None


@dataclass(frozen=True)
class EgressProof:
    id: str
    asn: int | None
    org: str | None
    country: str
    checked_at: datetime
    expires_at: datetime
    matched_by: str

    def valid(self, now: datetime) -> bool:
        return now < self.expires_at


class _DropIp(logging.Filter):
    """この文字列を含むログは捨てる。判定が終わったら外す。"""

    def __init__(self, secret: str):
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.secret:
            return True
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        if self.secret in rendered:
            return False
        return self.secret not in str(record.args)


def load_allow() -> AllowList:
    """設定ファイル。ASN と国は仮置き P22 と一致する。"""
    raw = json.loads(_ALLOW_PATH.read_text(encoding="utf-8"))
    asns = tuple(int(item) for item in raw["asns"])
    networks = tuple(str(item) for item in raw.get("networks", []))
    return AllowList(asns=asns, country=str(raw["country"]), networks=networks)


def allow_matches_provisional(allow: AllowList | None = None) -> bool:
    current = allow or load_allow()
    return list(current.asns) == egress_asns() and current.country == egress_country()


def parse_trace(text: str) -> dict[str, str]:
    """trace の ``key=value``。読めない行は捨てる。値は加工しない。"""
    found: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            found[key] = value.strip()
    return found


def parse_rdap(text: str) -> dict[str, object]:
    """ASN が無ければ ``asn`` は None。標準の IP 応答には origin が無い。"""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"asn": None, "org": None, "name": None, "country": None, "parsed": False}
    if not isinstance(payload, dict):
        return {"asn": None, "org": None, "name": None, "country": None, "parsed": False}
    return {
        "asn": _asn_from_rdap(payload),
        "org": _org_name(payload),
        "name": payload.get("name") if isinstance(payload.get("name"), str) else None,
        "country": payload.get("country") if isinstance(payload.get("country"), str) else None,
        "parsed": True,
    }


def judge(trace_text: str, rdap_text: str | None, *, allow: AllowList | None = None) -> Decision:
    """trace と RDAP の本文だけで判定する。IP は見ない（呼び出し側が捨てる）。"""
    rules = allow or load_allow()
    trace = parse_trace(trace_text)
    warp = trace.get("warp")
    loc = trace.get("loc")
    if warp is None or loc is None or "ip" not in trace:
        return Decision(False, "trace_malformed")
    if warp != "off" or trace.get("gateway") == "on":
        return Decision(False, "warp_egress")
    if loc != rules.country:
        return Decision(False, "country")
    if rdap_text is None:
        return Decision(False, "rdap_unreachable")
    rdap = parse_rdap(rdap_text)
    if rdap["parsed"] is False:
        return Decision(False, "rdap_malformed")
    rdap_country = rdap.get("country")
    if isinstance(rdap_country, str) and rdap_country != rules.country:
        return Decision(False, "country")
    org = rdap.get("org") if isinstance(rdap.get("org"), str) else None
    name = rdap.get("name") if isinstance(rdap.get("name"), str) else None
    if _looks_like_cloudflare(org, name):
        return Decision(False, "warp_egress")
    asn = rdap.get("asn") if isinstance(rdap.get("asn"), int) else None
    if asn is not None and asn in rules.asns:
        return Decision(True, "ok", asn=asn, org=org, country=loc, matched_by="asn")
    if asn is None and _network_allowed(name, org, rules.networks):
        return Decision(True, "ok", asn=None, org=org, country=loc, matched_by="network")
    if asn is None:
        return Decision(False, "asn_not_in_rdap", org=org, country=loc)
    return Decision(False, "asn_not_allowed", asn=asn, org=org, country=loc)


def reset_live_cache() -> None:
    """テスト用。プロセス内の判定キャッシュを捨てる。"""
    _LIVE.clear()


def live_allows_netkeiba(fetch: Fetch, *, now: datetime) -> Decision:
    """netkeiba を送る直前の判定。同じ ``fetch``（同じセッション）で出口を見る。

    ファイルの proof は見ない。結果はプロセスのメモリに ``LIVE_TTL`` だけ残す。
    ASN が許可リスト（P22。既定は 4713）に無ければ許可しない。判定できないときも許可しない。
    """
    cached = _cached_live(fetch, now)
    if cached is not None:
        return cached
    decision = _probe_live(fetch)
    if decision.allowed and decision.matched_by != "asn":
        decision = Decision(False, "asn_not_in_rdap", org=decision.org, country=decision.country)
    if decision.allowed and decision.asn not in egress_asns():
        decision = Decision(False, "asn_not_allowed", asn=decision.asn, org=decision.org, country=decision.country)
    _store_live(fetch, now + LIVE_TTL, decision)
    if not decision.allowed:
        record_egress_denial(decision, now)
    return decision


def _cached_live(fetch: Fetch, now: datetime) -> Decision | None:
    try:
        cached = _LIVE.get(fetch)
    except TypeError:
        return None
    if cached is not None and now < cached[0]:
        return cached[1]
    return None


def _store_live(fetch: Fetch, expires_at: datetime, decision: Decision) -> None:
    try:
        _LIVE[fetch] = (expires_at, decision)
    except TypeError:
        return


def record_egress_denial(decision: Decision, now: datetime) -> None:
    """止めた理由を残す。IP は書かない。"""
    path = state_dir() / _DENIAL_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "asn": decision.asn,
        "at": now.isoformat(),
        "reason": decision.reason,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    logger.info("egress denied reason=%s", decision.reason)


def _probe_live(fetch: Fetch) -> Decision:
    try:
        text = fetch.get(TRACE_URL)
    except Exception as exc:
        raise_if_gate(exc)
        logger.info("egress trace was not fetched")
        return Decision(False, "trace_unreachable")
    trace = parse_trace(text)
    ip = trace.get("ip")
    rdap_text = None
    if ip and trace.get("warp") == "off" and trace.get("loc"):
        rdap_text = _fetch_rdap(fetch, ip)
        if rdap_text is None:
            return Decision(False, "rdap_unreachable")
    return judge(text, rdap_text)


def check_trace_file(path: Path, fetch: Fetch, *, now: datetime) -> EgressProof | None:
    """保存した trace の診断。ここで書いた proof は netkeiba の取得を許可しない。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return _check_text(text, fetch, now=now)


def check_self(fetch: Fetch, *, now: datetime) -> EgressProof | None:
    """box の出口を trace で見る。通常は WARP で未接続になる。"""
    try:
        text = fetch.get(TRACE_URL)
    except Exception as exc:
        raise_if_gate(exc)
        logger.info("egress trace was not fetched")
        return None
    return _check_text(text, fetch, now=now)


def load_proof(proof_id: str | None = None, *, now: datetime | None = None) -> EgressProof | None:
    """診断用。この戻り値で netkeiba を送ってはいけない。"""
    path = state_dir() / _PROOF_NAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    proof = _proof_from_json(raw)
    if proof is None:
        return None
    if proof_id is not None and proof.id != proof_id:
        return None
    if now is not None and not proof.valid(now):
        return None
    return proof


def _check_text(text: str, fetch: Fetch, *, now: datetime) -> EgressProof | None:
    trace = parse_trace(text)
    ip = trace.get("ip")
    rdap_text = None
    if ip and trace.get("warp") == "off" and trace.get("loc"):
        rdap_text = _fetch_rdap(fetch, ip)
    decision = judge(text, rdap_text)
    if not decision.allowed or decision.country is None or decision.matched_by is None:
        return None
    proof = EgressProof(
        id=uuid.uuid4().hex,
        asn=decision.asn,
        org=decision.org,
        country=decision.country,
        checked_at=now,
        expires_at=now + PROOF_TTL,
        matched_by=decision.matched_by,
    )
    _write_proof(proof)
    return proof


def _fetch_rdap(fetch: Fetch, ip: str) -> str | None:
    """IP を URL に入れる。ログに残ったらその行は捨てる。"""
    drop = _DropIp(ip)
    root = logging.getLogger()
    named = logging.getLogger("backend.utils.http_client")
    root.addFilter(drop)
    named.addFilter(drop)
    try:
        return fetch.get(RDAP_URL + ip)
    except Exception as exc:
        raise_if_gate(exc)
        logger.info("egress rdap was not fetched")
        return None
    finally:
        root.removeFilter(drop)
        named.removeFilter(drop)


def _write_proof(proof: EgressProof) -> None:
    path = state_dir() / _PROOF_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": proof.id,
        "asn": proof.asn,
        "org": proof.org,
        "country": proof.country,
        "checked_at": proof.checked_at.isoformat(),
        "expires_at": proof.expires_at.isoformat(),
        "matched_by": proof.matched_by,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _proof_from_json(raw: object) -> EgressProof | None:
    if not isinstance(raw, dict):
        return None
    try:
        checked = datetime.fromisoformat(str(raw["checked_at"]))
        expires = datetime.fromisoformat(str(raw["expires_at"]))
    except (KeyError, ValueError):
        return None
    asn = raw.get("asn")
    org = raw.get("org")
    return EgressProof(
        id=str(raw.get("id") or ""),
        asn=int(asn) if isinstance(asn, int) else None,
        org=org if isinstance(org, str) else None,
        country=str(raw.get("country") or ""),
        checked_at=checked,
        expires_at=expires,
        matched_by=str(raw.get("matched_by") or ""),
    )


def _asn_from_rdap(payload: dict[str, object]) -> int | None:
    for field in _ASN_FIELDS:
        parsed = _one_asn(payload.get(field))
        if parsed is not None:
            return parsed
    remarks = payload.get("remarks")
    if isinstance(remarks, list):
        for remark in remarks:
            if isinstance(remark, dict):
                parsed = _one_asn(remark.get("title"))
                if parsed is not None:
                    return parsed
    return None


def _one_asn(raw: object) -> int | None:
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    if isinstance(raw, list) and raw:
        return _one_asn(raw[0])
    return None


def _org_name(payload: dict[str, object]) -> str | None:
    entities = payload.get("entities")
    if not isinstance(entities, list):
        return None
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        vcard = entity.get("vcardArray")
        if not isinstance(vcard, list) or len(vcard) < 2 or not isinstance(vcard[1], list):
            continue
        for row in vcard[1]:
            if (
                isinstance(row, list)
                and len(row) >= 4
                and row[0] == "fn"
                and isinstance(row[3], str)
            ):
                return row[3]
    return None


def _network_allowed(name: str | None, org: str | None, networks: tuple[str, ...]) -> bool:
    if not networks:
        return False
    for label in (name, org):
        if label and label in networks:
            return True
    return False


def _looks_like_cloudflare(*names: str | None) -> bool:
    for name in names:
        if name and "cloudflare" in name.casefold():
            return True
    return False
