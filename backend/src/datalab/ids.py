"""JRA の race id と、DB の ``race_code``（16桁）を行き来する。

回・日が無い形からは ``race_code`` を作らない。
"""

from __future__ import annotations

from datetime import date

from backend.datalab.convert import strip_fullwidth
from backend.scrapers.race_ids import VENUE_CODES, parse_race_id


def normalize_registration(value: object) -> str | None:
    """馬の登録番号を 10 桁にする。数字でなければ ``None``。"""
    text = strip_fullwidth(value)
    if not text or not text.isascii() or not text.isdigit() or len(text) > 10:
        return None
    return text.zfill(10)


def parse_race_code(race_code: object) -> dict[str, object] | None:
    """16桁を分解する。日付・場・回・日・R のどれかが取れなければ ``None``。"""
    text = strip_fullwidth(race_code)
    if len(text) != 16 or not text.isdigit():
        return None
    venue_code = text[8:10]
    if venue_code not in VENUE_CODES:
        return None
    kai = int(text[10:12])
    nichime = int(text[12:14])
    race_no = int(text[14:16])
    if not 1 <= kai <= 6 or not 1 <= nichime <= 12 or not 1 <= race_no <= 12:
        return None
    try:
        raced = date(int(text[0:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None
    return {
        "race_date": raced,
        "venue_code": venue_code,
        "venue": VENUE_CODES[venue_code],
        "kai": kai,
        "nichime": nichime,
        "race_no": race_no,
    }


def race_code_from_parts(
    *,
    race_date: date | None,
    venue_code: str | None,
    kai: int | None,
    nichime: int | None,
    race_no: int | None,
) -> str | None:
    """回または日が無ければ ``None``。"""
    if race_date is None or venue_code is None or kai is None or nichime is None or race_no is None:
        return None
    if venue_code not in VENUE_CODES:
        return None
    if not 1 <= kai <= 6 or not 1 <= nichime <= 12 or not 1 <= race_no <= 12:
        return None
    return f"{race_date:%Y%m%d}{venue_code}{kai:02d}{nichime:02d}{race_no:02d}"


def race_code_from_netkeiba(race_id: str, race_date: date | None) -> str | None:
    """netkeiba 形式は開催日が別にあれば ``race_code`` になる。日付が無ければ ``None``。"""
    parsed = parse_race_id(race_id)
    if parsed.kind != "netkeiba":
        return None
    return race_code_from_parts(
        race_date=race_date,
        venue_code=parsed.venue_code,
        kai=parsed.kai,
        nichime=parsed.day_number,
        race_no=parsed.race_number,
    )


def race_code_from_project(race_id: str) -> str | None:
    """プロジェクト形式には回・日が無いので ``race_code`` は作らない。"""
    parsed = parse_race_id(race_id)
    if parsed.kind != "project":
        return None
    return None


def netkeiba_id_from_race_code(race_code: str) -> str | None:
    """``年4+場2+回2+日2+R2``。"""
    parts = parse_race_code(race_code)
    if parts is None:
        return None
    raced = parts["race_date"]
    assert isinstance(raced, date)
    return (
        f"{raced.year}{parts['venue_code']}{int(parts['kai']):02d}"
        f"{int(parts['nichime']):02d}{int(parts['race_no']):02d}"
    )


def project_id_from_race_code(race_code: str) -> str | None:
    """``YYYYMMDD`` + 場 + R。"""
    parts = parse_race_code(race_code)
    if parts is None:
        return None
    raced = parts["race_date"]
    assert isinstance(raced, date)
    return f"{raced:%Y%m%d}{parts['venue_code']}{int(parts['race_no']):02d}"


def race_key(race_date: date | None, venue_code: str | None, race_no: int | None) -> str | None:
    """蓄積のキー。``YYYYMMDD`` + 場コード + R 2桁。"""
    if race_date is None or venue_code not in VENUE_CODES or race_no is None:
        return None
    if not 1 <= race_no <= 12:
        return None
    return f"{race_date:%Y%m%d}{venue_code}{race_no:02d}"
