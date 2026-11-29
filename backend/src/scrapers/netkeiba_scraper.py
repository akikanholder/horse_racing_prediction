"""Netkeiba website scraper."""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
from typing import Literal, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from backend.models.course import CourseCondition
from backend.models.horse import (
    PEDIGREE_ABSENT,
    PEDIGREE_FETCH_FAILED,
    PEDIGREE_FORBIDDEN,
    PEDIGREE_INCOMPLETE,
    PEDIGREE_LOGIN,
    PEDIGREE_SOURCE_BOTH,
    PEDIGREE_SOURCE_PED,
    PEDIGREE_SOURCE_PROFILE,
    PEDIGREE_TABLE_MALFORMED,
    PEDIGREE_TABLE_NOT_FOUND,
    Horse,
    HorsePerformance,
    Pedigree,
    PedigreeHorse,
)
from backend.models.race import (
    Race,
    RaceCard,
    RaceEntry,
    RacePayout,
    RaceRefund,
    RaceResult,
    RaceSchedule,
    ResultPhase,
    ResultRunnerStatus,
    ResultSource,
    SettledFinisher,
    SettledRaceResult,
)
from backend.scrapers.base_scraper import BaseScraper
from backend.scrapers.jra_payout import (
    JRA_PAYOUT_UNREACHABLE,
    JRA_REFUND_MISMATCH,
    OfficialPayoutKey,
    OfficialRefund,
    PopularityNote,
    cross_check_payouts,
    format_popularity_note,
)
from backend.scrapers.page_fallback import (
    AccessBlocked,
    FallbackFetch,
    FetchedBody,
    PageFallback,
    embedded_json_payloads,
    looks_like_login_wall,
    page_block_reason,
    same_site_horse_result_urls,
)
from backend.scrapers.race_ids import page_mismatch_warning
from backend.scrapers.runner_status import (
    HEADLESS_UNAVAILABLE,
    NETKEIBA_SHUTUBA_FORBIDDEN,
    NETKEIBA_SHUTUBA_LOGIN,
    RACE_CARD_NOT_FOUND,
    SCRATCH_STATUS_MISSING,
    apply_records,
    as_page_source,
    join_warnings,
    post_position_warning,
    records_from_entries,
    row_status,
    same_site_status_urls,
)
from backend.scrapers.runner_status import (
    page_records as _page_records,
)
from backend.scrapers.track_freshness import (
    polite_interval,
    require_finite_seconds,
    wait_budget_spent,
)
from backend.utils.date_utils import (
    get_current_week_dates,
    parse_japanese_date,
    parse_post_time,
    tokyo_now,
)
from backend.utils.http_client import HTTPClient

logger = logging.getLogger(__name__)

HORSE_RESULT_FETCH_FAILED = "horse result fetch failed"
HORSE_RESULT_TABLE_NOT_FOUND = "horse result table not found"
HORSE_RESULT_TABLE_MALFORMED = "horse result table malformed"
HORSE_RESULT_EMPTY = "no performances on horse result page"
HORSE_RESULT_FORBIDDEN = "horse result returned 403"
HORSE_RESULT_LOGIN = "horse result requires login"
HORSE_RESULT_CAPTCHA = "horse result blocked by captcha"
DEFAULT_RECENT_RUNS = 9
_RUN_LIST_KEYS = ("performances", "results", "runs", "race_results")
_LOGIN_MORE = re.compile(
    r"(?:続きの成績|全成績|過去の成績|以前の成績|続きを見る).{0,24}ログイン"
    r"|ログイン.{0,24}(?:続きの成績|全成績|過去の成績|以前の成績|続き)"
    r"|(?:会員限定|プレミアム会員).{0,16}(?:成績|競走)"
    r"|ログインが必要.{0,16}(?:成績|走)"
    r"|(?:成績|近走).{0,16}ログインが必要"
)
_LOGIN_COMPLETE = re.compile(r"ログイン不要|全成績を表示|これ以上の成績はありません")
_SKIPPED_REGION = {"script", "style", "nav", "header", "footer"}
RACE_RESULT_FETCH_FAILED = "race result fetch failed"
RACE_RESULT_NOT_FOUND = "race result not found"
RACE_RESULT_NOT_SETTLED = "race not yet settled"
RACE_RESULT_TABLE_MALFORMED = "race result table malformed"
RACE_RESULT_EMPTY = "no finishers on race result page"
RACE_RESULT_PAYOUT_MISSING = "払戻に無い馬券種は空のまま"
RACE_RESULT_PAYOUT_UNPAIRED = "払戻の対応が取れない馬券種は空のまま"
RACE_RESULT_PAYOUT_BLANK = "価格が無い払戻行は空のまま"
RACE_RESULT_PAYOUT_ABSENT = "払戻が結果ページに無い"
RACE_RESULT_FORBIDDEN = "race result returned 403"
RACE_RESULT_LOGIN = "race result requires login"
RACE_RESULT_PHASE_UNKNOWN = "result phase was not on the page"
RACE_RESULT_PHASE_DISAGREE = "result phase sources disagree"
RACE_RESULT_HEADLESS_UNAVAILABLE = "headless browser is not installed"
REFUND_NOT_NON_RUNNER = "refund horses are not scratched or excluded"

_STATUS_BY_LABEL = {
    "取消": "scratched",
    "出走取消": "scratched",
    "除外": "excluded",
    "競走除外": "excluded",
    "中止": "did_not_finish",
    "競走中止": "did_not_finish",
    "失格": "disqualified",
}
_RUNNER_LIST_KEYS = ("runners", "results", "horses", "race_result")
_HARD_RESULT_WARNINGS = frozenset(
    {
        RACE_RESULT_FETCH_FAILED,
        RACE_RESULT_NOT_FOUND,
        RACE_RESULT_NOT_SETTLED,
        RACE_RESULT_TABLE_MALFORMED,
        RACE_RESULT_EMPTY,
        RACE_RESULT_FORBIDDEN,
        RACE_RESULT_LOGIN,
    }
)
_SOURCE_ORDER = ("netkeiba_html", "netkeiba_js", "nar_html", "nar_js", "headless")

_PLACEHOLDERS = frozenset({"", "-", "--", "---", "**", "*", "----", "---.-"})
_RESULT_HEADERS = {
    "日付": "date",
    "開催": "venue",
    "天気": "weather",
    "レース名": "race_name",
    "頭数": "entry_count",
    "馬番": "horse_number",
    "オッズ": "odds",
    "人気": "popularity",
    "着順": "rank",
    "騎手": "jockey",
    "斤量": "weight",
    "距離": "distance",
    "馬場": "track_condition",
    "タイム": "finish_time",
    "着差": "margin",
    "通過": "passing_order",
    "上り": "last_3f",
    "上がり": "last_3f",
    "馬体重": "horse_weight",
    "賞金": "prize_money",
}
_SETTLED_HEADERS = {
    "着順": "rank",
    "枠": "bracket_number",
    "馬番": "horse_number",
    "馬名": "horse_name",
    "斤量": "weight",
    "騎手": "jockey_name",
    "タイム": "finish_time",
    "着差": "margin",
    "人気": "popularity",
    "単勝オッズ": "odds",
    "後3F": "last_3f",
    "上がり": "last_3f",
    "上り": "last_3f",
    "コーナー通過順": "passing_order",
    "馬体重(増減)": "horse_weight",
    "馬体重": "horse_weight",
}
_PAYOUT_BET_TYPES = ("単勝", "複勝", "枠連", "馬連", "ワイド", "馬単", "3連複", "3連単")
_PAYOUT_ALIASES = {"三連複": "3連複", "三連単": "3連単"}
_WEATHER = ("小雨", "晴", "曇", "雨", "雪")
_COAT_COLORS = (
    "黒鹿毛",
    "青鹿毛",
    "尾花栗毛",
    "栃栗毛",
    "青毛",
    "芦毛",
    "白毛",
    "栗毛",
    "鹿毛",
    "月毛",
)


@dataclass
class _HorseIdentity:
    """Fields read from a horse profile or result-page header."""

    horse_name: str | None = None
    english_name: str | None = None
    sex: str | None = None
    coat_color: str | None = None
    birth_date: date | None = None
    birth_year: int | None = None
    sire_name: str | None = None
    sire_id: str | None = None
    dam_name: str | None = None
    dam_id: str | None = None
    damsire_name: str | None = None
    damsire_id: str | None = None
    breeder_name: str | None = None
    breeder_location: str | None = None
    owner_name: str | None = None
    trainer_name: str | None = None
    training_center: str | None = None
    total_races: int | None = None
    total_wins: int | None = None
    total_earnings: int | None = None

    def fill_missing(self, fallback: "_HorseIdentity") -> "_HorseIdentity":
        """Keep values already found and fill only the blanks."""
        merged: dict[str, object] = {}
        for field in fields(self):
            current = getattr(self, field.name)
            other = getattr(fallback, field.name)
            merged[field.name] = current if current is not None else other
        return _HorseIdentity(**merged)  # type: ignore[arg-type]


def _horse_id_from_href(href: str) -> str | None:
    """Horse id from a profile link. Pedigree and progeny links are not the horse."""
    path = href.split("?")[0]
    if any(
        part in path for part in ("/horse/ped/", "/horse/sire/", "/horse/result/", "/horse/mare/")
    ):
        return None
    match = re.search(r"/horse/([0-9A-Za-z]+)/?$", path)
    if match is None:
        return None
    return match.group(1)


def _linked_ancestor(cell: Tag) -> tuple[str | None, str | None]:
    """First real horse link in a cell. Year, color, and 血統/産駒 links are skipped."""
    fallback: tuple[str | None, str | None] | None = None
    for anchor in cell.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        href = str(anchor.get("href") or "")
        name = _optional_text(anchor.get_text())
        if href:
            horse_id = _horse_id_from_href(href)
            if horse_id and name:
                return name, horse_id
            continue
        if name and fallback is None:
            fallback = (name, None)
    return fallback or (None, None)


def _ancestor_from_profile_cell(cell: Tag) -> tuple[str | None, str | None]:
    name, horse_id = _linked_ancestor(cell)
    if name:
        return name, horse_id
    return _optional_text(cell.get_text()), None


def _span(cell: Tag, attr: str) -> int:
    raw = cell.get(attr)
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    try:
        value = int(str(raw or 1))
    except (TypeError, ValueError):
        return 1
    return value if value >= 1 else 1


def _expand_table(table: Tag) -> list[list[Tag | None]]:
    """Expand rowspan and colspan so column 0 is the same generation on every row."""
    rows = [row for row in table.find_all("tr") if isinstance(row, Tag)]
    occupied: dict[tuple[int, int], Tag] = {}
    grid: list[list[Tag | None]] = []
    for row_index, row in enumerate(rows):
        cells = [
            cell for cell in row.find_all(["td", "th"], recursive=False) if isinstance(cell, Tag)
        ]
        line: list[Tag | None] = []
        column = 0
        for cell in cells:
            while (row_index, column) in occupied:
                line.append(occupied.pop((row_index, column)))
                column += 1
            rowspan = _span(cell, "rowspan")
            colspan = _span(cell, "colspan")
            for offset in range(colspan):
                line.append(cell)
                for depth in range(1, rowspan):
                    occupied[(row_index + depth, column + offset)] = cell
            column += colspan
        while (row_index, column) in occupied:
            line.append(occupied.pop((row_index, column)))
            column += 1
        grid.append(line)
    return grid


def _read_blood_table(
    table: Tag,
) -> tuple[
    str, tuple[str | None, str | None], tuple[str | None, str | None], tuple[str | None, str | None]
]:
    """Sire is row 0 col 0. Dam is halfway down column 0. Damsire is the next cell.

    An odd number of rows, or a dam cell that is the same span as the sire,
    is malformed. Names in that table are not used.
    """
    empty: tuple[str | None, str | None] = (None, None)
    grid = _expand_table(table)
    if not grid or not grid[0] or len(grid) % 2 != 0:
        return "malformed", empty, empty, empty
    mid = len(grid) // 2
    sire_cell = grid[0][0]
    if not isinstance(sire_cell, Tag) or mid >= len(grid) or not grid[mid]:
        return "malformed", empty, empty, empty
    dam_cell = grid[mid][0]
    if not isinstance(dam_cell, Tag) or dam_cell is sire_cell:
        return "malformed", empty, empty, empty
    sire = _linked_ancestor(sire_cell)
    dam = _linked_ancestor(dam_cell)
    damsire = empty
    if len(grid[mid]) > 1:
        damsire_cell = grid[mid][1]
        if (
            isinstance(damsire_cell, Tag)
            and damsire_cell is not dam_cell
            and damsire_cell is not sire_cell
        ):
            damsire = _linked_ancestor(damsire_cell)
    return "ok", sire, dam, damsire


def _apply_ancestor(
    current_name: str | None,
    current_id: str | None,
    new_name: str | None,
    new_id: str | None,
) -> tuple[str | None, str | None, bool]:
    """Fill a blank name. Attach an id only when the names match. Never replace a name."""
    if current_name is None and new_name is not None:
        return new_name, new_id, True
    if (
        current_name is not None
        and current_id is None
        and new_id
        and new_name is not None
        and _compact(current_name) == _compact(new_name)
    ):
        return current_name, new_id, True
    return current_name, current_id, False


def _apply_ancestors(
    identity: _HorseIdentity,
    sire: tuple[str | None, str | None],
    dam: tuple[str | None, str | None],
    damsire: tuple[str | None, str | None],
) -> bool:
    identity.sire_name, identity.sire_id, sire_changed = _apply_ancestor(
        identity.sire_name, identity.sire_id, sire[0], sire[1]
    )
    identity.dam_name, identity.dam_id, dam_changed = _apply_ancestor(
        identity.dam_name, identity.dam_id, dam[0], dam[1]
    )
    identity.damsire_name, identity.damsire_id, damsire_changed = _apply_ancestor(
        identity.damsire_name, identity.damsire_id, damsire[0], damsire[1]
    )
    return sire_changed or dam_changed or damsire_changed


def _merge_ped_soup(soup: BeautifulSoup, identity: _HorseIdentity) -> tuple[str, bool]:
    table = soup.find("table", class_=lambda value: bool(value) and "blood_table" in value)
    if not isinstance(table, Tag):
        return "missing", False
    status, sire, dam, damsire = _read_blood_table(table)
    if status != "ok":
        return "malformed", False
    return "found", _apply_ancestors(identity, sire, dam, damsire)


def _pedigree_satisfied(identity: _HorseIdentity) -> bool:
    return all(
        (
            identity.sire_name,
            identity.sire_id,
            identity.dam_name,
            identity.dam_id,
            identity.damsire_name,
            identity.damsire_id,
        )
    )


def _profile_has_pedigree(identity: _HorseIdentity) -> bool:
    return any(
        (
            identity.sire_name,
            identity.sire_id,
            identity.dam_name,
            identity.dam_id,
            identity.damsire_name,
            identity.damsire_id,
        )
    )


def _pedigree_member(name: str | None, horse_id: str | None) -> PedigreeHorse | None:
    if name is None and horse_id is None:
        return None
    return PedigreeHorse(name=name, horse_id=horse_id)


def _pedigree_failure(exc: Exception) -> str:
    """403 and a login wall are not retried and are not labeled as a generic miss."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, AccessBlocked):
        status = exc.status
    if status == 403:
        return "forbidden"
    if status == 401:
        return "login"
    return "failed"


def _assemble_pedigree(
    identity: _HorseIdentity,
    *,
    profile_contributed: bool,
    ped_contributed: bool,
    ped_attempted: bool,
    ped_table: str,
) -> Pedigree:
    sire = _pedigree_member(identity.sire_name, identity.sire_id)
    dam = _pedigree_member(identity.dam_name, identity.dam_id)
    damsire = _pedigree_member(identity.damsire_name, identity.damsire_id)
    if profile_contributed and ped_contributed:
        source: str | None = PEDIGREE_SOURCE_BOTH
    elif ped_contributed:
        source = PEDIGREE_SOURCE_PED
    elif profile_contributed:
        source = PEDIGREE_SOURCE_PROFILE
    else:
        source = None
    if sire is not None and dam is not None:
        warning = None
    elif ped_table == "forbidden":
        warning = PEDIGREE_FORBIDDEN
    elif ped_table == "login":
        warning = PEDIGREE_LOGIN
    elif ped_table == "failed":
        warning = PEDIGREE_FETCH_FAILED
    elif ped_table == "malformed":
        warning = PEDIGREE_TABLE_MALFORMED
    elif ped_attempted and ped_table == "missing":
        warning = PEDIGREE_TABLE_NOT_FOUND
    elif sire is None and dam is None:
        warning = PEDIGREE_ABSENT
    else:
        warning = PEDIGREE_INCOMPLETE
    return Pedigree(sire=sire, dam=dam, damsire=damsire, source=source, warning=warning)


def _compact(text: str) -> str:
    """Drop whitespace so ``天<br>気`` and ``天気`` share a header name."""
    return re.sub(r"\s+", "", text)


def _clean(text: str | None) -> str:
    if not text:
        return ""
    return " ".join(text.split())


def _optional_text(text: str) -> str | None:
    cleaned = _clean(text)
    if not cleaned or cleaned in _PLACEHOLDERS:
        return None
    return cleaned


def _optional_int(text: str) -> int | None:
    compact = _compact(text)
    if re.fullmatch(r"\d+", compact):
        return int(compact)
    return None


def _optional_float(text: str) -> float | None:
    compact = _compact(text).replace(",", "").replace("，", "")
    if not compact or compact in _PLACEHOLDERS:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", compact):
        return float(compact)
    return None


def _parse_earnings_man(text: str) -> int | None:
    """Parse a 獲得賞金 cell into 万円. ``17億5,347万円`` is 175347."""
    compact = _compact(text).replace(",", "").replace("，", "")
    if not compact or compact in _PLACEHOLDERS:
        return None
    match = re.fullmatch(r"(?:(\d+)億)?(?:(\d+)万)?円", compact)
    if match is None or (match.group(1) is None and match.group(2) is None):
        return None
    return int(match.group(1) or 0) * 10_000 + int(match.group(2) or 0)


def _parse_career(text: str) -> tuple[int | None, int | None]:
    """Read ``16戦8勝``. The bracket record is not turned into extra wins."""
    match = re.search(r"(\d+)\s*戦\s*(\d+)\s*勝", text)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _parse_distance_cell(text: str) -> tuple[int | None, str | None]:
    compact = _compact(text)
    if not compact or compact in _PLACEHOLDERS:
        return None, None
    match = re.search(r"(芝|ダート|ダ|障).*?(\d{3,4})", compact)
    if match:
        surface, distance = match.group(1), int(match.group(2))
        if surface == "芝":
            track_type = "芝"
        elif surface == "障":
            track_type = "障害"
        else:
            track_type = "ダート"
        return distance, track_type
    number = re.fullmatch(r"(\d{3,4})m?", compact)
    if number:
        return int(number.group(1)), None
    return None, None


_WAKU_CLASS = re.compile(r"^Waku\d*$")
_UMABAN_CLASS = re.compile(r"^Umaban\d*$")


def _parse_going(text: str) -> str | None:
    compact = _compact(text)
    if not compact or compact in _PLACEHOLDERS:
        return None
    for condition in ("稍重", "不良", "良", "重"):
        if condition in compact:
            return condition
    if compact == "稍":
        return "稍重"
    if compact == "不":
        return "不良"
    return None


def _parse_finish_time(text: str) -> str | None:
    cleaned = _clean(text)
    if not cleaned or cleaned in _PLACEHOLDERS:
        return None
    if re.fullmatch(r"\d+:\d+\.\d+", cleaned) or re.fullmatch(r"\d+\.\d+", cleaned):
        return cleaned
    return None


def _parse_impost(text: str) -> float | None:
    compact = _compact(text)
    if not compact or compact in _PLACEHOLDERS:
        return None
    match = re.fullmatch(r"[☆△▲★◇]*(\d+(?:\.\d+)?)", compact)
    if not match:
        return None
    return float(match.group(1))


def _parse_horse_weight(text: str) -> tuple[int | None, int | None]:
    compact = _compact(text).replace("（", "(").replace("）", ")")
    match = re.fullmatch(r"(\d+)\(([+-]?\d+)\)", compact)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _settled_horse_weight(text: str | None) -> tuple[int | None, int | None, str | None]:
    """馬体重 cell. A blank stays null. A printed value keeps the raw text."""
    if text is None:
        return None, None, None
    raw = _compact(text).replace("（", "(").replace("）", ")")
    if not raw or raw in _PLACEHOLDERS:
        return None, None, None
    weight, diff = _parse_horse_weight(raw)
    if weight is not None:
        return weight, diff, raw
    bare = re.fullmatch(r"(\d+)", raw)
    if bare:
        return int(bare.group(1)), None, raw
    return None, None, raw


def _horse_weight_warning(results: list[SettledFinisher]) -> str | None:
    """Warn when a horse that ran has a blank or unreadable 馬体重. Scratches stay quiet."""
    if not any(row.horse_weight is not None or row.horse_weight_raw for row in results):
        return None
    missing: list[str] = []
    unreadable: list[str] = []
    quiet = {"scratched", "excluded", "did_not_finish", "disqualified"}
    for row in results:
        if row.status in quiet:
            continue
        if row.horse_weight is not None:
            continue
        label = str(row.horse_number) if row.horse_number is not None else (row.horse_name or "?")
        if row.horse_weight_raw:
            unreadable.append(f"{label} {row.horse_weight_raw}")
        else:
            missing.append(label)
    notes = [
        note
        for note in (
            "horse weight was not on the result row: " + "、".join(missing) if missing else None,
            "horse weight was not a number: " + "、".join(unreadable) if unreadable else None,
        )
        if note
    ]
    return "; ".join(notes) or None


def _parse_trainer(text: str) -> tuple[str | None, str | None]:
    cleaned = _clean(text)
    if not cleaned or cleaned in _PLACEHOLDERS:
        return None, None
    match = re.match(r"(.+?)\s*[（(]\s*(美浦|栗東)\s*[）)]\s*$", cleaned)
    if match:
        return match.group(1).strip(), match.group(2)
    center = None
    if "美浦" in cleaned or "(美)" in cleaned:
        center = "美浦"
    elif "栗東" in cleaned or "(栗)" in cleaned:
        center = "栗東"
    return cleaned, center


def _normalize_sex(text: str) -> str | None:
    compact = _compact(text)
    if "牡" in compact:
        return "牡"
    if "牝" in compact:
        return "牝"
    if "騸" in compact or "セ" in compact:
        return "セ"
    return None


def _header_label(text: str) -> str:
    return _compact(text)


def _profile_label(text: str) -> str:
    return _compact(text).replace("（", "(").replace("）", ")")


def _cell(cols: list[Tag], columns: dict[str, int], field: str) -> Tag | None:
    index = columns.get(field)
    if index is None or index >= len(cols):
        return None
    return cols[index]


def _cell_text(cols: list[Tag], columns: dict[str, int], field: str) -> str:
    cell = _cell(cols, columns, field)
    if cell is None:
        return ""
    return cell.get_text()


def _race_id_from_cell(cell: Tag | None) -> str | None:
    if cell is None:
        return None
    for link in cell.find_all("a", href=True):
        match = re.search(r"/race/(\d+)", str(link.get("href", "")))
        if match:
            return match.group(1)
    return None


def _canonical_payout(label: str) -> str:
    return _PAYOUT_ALIASES.get(label, label)


def _number_token(text: str) -> str | None:
    compact = _compact(text)
    if re.fullmatch(r"\d{1,2}", compact):
        return str(int(compact))
    return None


def _parse_yen(text: str) -> int | None:
    compact = _compact(text).replace(",", "").replace("，", "")
    match = re.fullmatch(r"(\d+)円", compact)
    if match is None:
        return None
    value = int(match.group(1))
    if value <= 0:
        return None
    return value


def _parse_popularity_label(text: str) -> int | None:
    match = re.fullmatch(r"(\d+)人気", _compact(text))
    if match is None:
        return None
    return int(match.group(1))


def _payout_combinations(cell: Tag) -> list[str]:
    """Group horse or bracket numbers the way the 払戻 cell groups them."""
    groups = cell.find_all("ul")
    if groups:
        combinations: list[str] = []
        for group in groups:
            numbers = [
                token
                for token in (_number_token(item.get_text()) for item in group.find_all("li"))
                if token
            ]
            if numbers:
                combinations.append("-".join(numbers))
        return combinations
    return [
        token
        for token in (_number_token(span.get_text()) for span in cell.find_all("span"))
        if token
    ]


def _yen_amounts(cell: Tag) -> list[int | None]:
    chunks: list[str] = []
    spans = cell.find_all("span")
    nodes: list[Tag] = spans or [cell]
    for node in nodes:
        for br in node.find_all("br"):
            br.replace_with("\n")
        chunks.extend(line.strip() for line in node.get_text("\n").splitlines() if line.strip())
    return [_parse_yen(chunk) for chunk in chunks]


def _payout_popularities(cell: Tag) -> list[int | None]:
    """人気 labels. One span may hold several lines separated by ``br`` (NAR wide)."""
    spans = [span for span in cell.find_all("span") if isinstance(span, Tag)]
    if not spans:
        return [_parse_popularity_label(cell.get_text())]
    labels: list[int | None] = []
    for span in spans:
        direct = _parse_popularity_label(span.get_text())
        if direct is not None:
            labels.append(direct)
            continue
        for br in span.find_all("br"):
            br.replace_with("\n")
        lines = [line.strip() for line in span.get_text("\n").splitlines() if line.strip()]
        if len(lines) > 1:
            labels.extend(_parse_popularity_label(line) for line in lines)
        elif lines:
            labels.append(_parse_popularity_label(lines[0]))
    return labels


def _dated_on_page(text: str) -> date | None:
    """Read a full Japanese date. A month-day without a year is not filled in."""
    match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _join_note(prefix: str, labels: list[str]) -> str | None:
    if not labels:
        return None
    return f"{prefix}: " + "、".join(labels)


def _join_warnings(*parts: str | None) -> str | None:
    items = [part for part in parts if part]
    if not items:
        return None
    return "; ".join(items)


def _drop_warning(warning: str | None, clause: str) -> str | None:
    if not warning:
        return None
    kept = [part for part in warning.split("; ") if part != clause]
    return "; ".join(kept) or None


def _plus_source(current: str | None, extra: str | None) -> str | None:
    if not extra:
        return current
    parts = [] if not current else [part for part in current.split("+") if part]
    if extra not in parts:
        parts.append(extra)
    return "+".join(parts) or None


def _append_payout_note(current: str | None, extra: str | None) -> str | None:
    if not extra:
        return current
    if not current:
        return extra
    return f"{current}; {extra}"


def _popularity_note_matches(note: PopularityNote, payout: RacePayout) -> bool:
    return (
        note.bet_type == payout.bet_type
        and note.combination == payout.combination
        and note.payout == payout.payout
        and note.netkeiba == payout.popularity
    )


def _adopt_jra_popularity(
    payouts: list[RacePayout],
    notes: tuple[PopularityNote, ...],
    jra_source: str,
) -> tuple[list[RacePayout], str | None]:
    """Record JRA's 人気 on matching tickets. Amounts stay on the result page."""
    pending = list(notes)
    updated: list[RacePayout] = []
    for payout in payouts:
        if not pending or not _popularity_note_matches(pending[0], payout):
            updated.append(payout)
            continue
        note = pending.pop(0)
        updated.append(
            payout.model_copy(
                update={
                    "popularity": note.official,
                    "source": _plus_source(payout.source, jra_source),
                }
            )
        )
    return updated, format_popularity_note(notes)


_REFUND_BET_NAMES = ("単勝", "複勝", "枠連", "馬連", "ワイド", "馬単", "3連複", "3連単")


def _refund_bits(text: str) -> tuple[list[int], list[int], list[str]]:
    """Horse numbers, brackets, and bet types printed in one 返還 block."""
    compact = _compact(text).replace("三連複", "3連複").replace("三連単", "3連単")
    horses: list[int] = []
    if "返還馬番" in compact:
        head = compact.split("返還馬番", 1)[1].split("返還同枠", 1)[0]
        horses = [int(number) for number in re.findall(r"\d+", head)]
    brackets = [int(number) for number in re.findall(r"返還同枠(\d+)枠", compact)]
    bets = [
        name
        for index, name in sorted(
            (compact.find(name), name) for name in _REFUND_BET_NAMES if name in compact
        )
    ]
    return horses, brackets, bets


def _html_refunds(
    soup: BeautifulSoup, source: str, fetched_at: datetime
) -> list[RaceRefund] | None:
    """返還 rows on a netkeiba result page. A page with none returns null."""
    records: list[RaceRefund] = []
    seen: set[str] = set()
    nodes: list[Tag] = []
    for row in soup.find_all("tr"):
        if not isinstance(row, Tag):
            continue
        label = row.find("th")
        if isinstance(label, Tag) and _compact(label.get_text()) == "返還":
            nodes.append(row)
    for unit in soup.select(".restoration"):
        if isinstance(unit, Tag):
            nodes.append(unit)
    for node in nodes:
        horses, brackets, bets = _refund_bits(node.get_text(" ", strip=True))
        if not horses:
            result = node.find("td", class_="Result")
            if isinstance(result, Tag):
                horses = [
                    int(token)
                    for token in (
                        _number_token(span.get_text()) for span in result.find_all("span")
                    )
                    if token
                ]
                if not horses:
                    horses = [
                        int(number) for number in re.findall(r"\d+", _compact(result.get_text()))
                    ]
        if not horses and not brackets:
            continue
        record = RaceRefund(
            horse_numbers=horses,
            bet_types=bets or None,
            bracket_numbers=brackets or None,
            source=source,
            fetched_at=fetched_at,
        )
        key = f"{horses}|{bets}|{brackets}"
        if key in seen:
            continue
        seen.add(key)
        records.append(record)
    if not records:
        return None
    return records


def _refunds_from_payload(
    payload: dict[str, object], source: str, fetched_at: datetime
) -> list[RaceRefund] | None:
    raw = payload.get("refunds")
    if not isinstance(raw, list) or not raw:
        return None
    records: list[RaceRefund] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        numbers = item.get("horse_numbers", item.get("馬番"))
        if isinstance(numbers, int):
            numbers = [numbers]
        if not isinstance(numbers, list):
            continue
        horses = [int(number) for number in numbers if isinstance(number, int)]
        bets_raw = item.get("bet_types")
        bets = [str(bet) for bet in bets_raw] if isinstance(bets_raw, list) and bets_raw else None
        brackets_raw = item.get("bracket_numbers")
        brackets = (
            [int(number) for number in brackets_raw if isinstance(number, int)]
            if isinstance(brackets_raw, list)
            else None
        )
        if not horses and not brackets:
            continue
        records.append(
            RaceRefund(
                horse_numbers=horses,
                bet_types=bets,
                bracket_numbers=brackets or None,
                source=source,
                fetched_at=fetched_at,
            )
        )
    if not records:
        return None
    return records


def _refund_horses(refunds: list[RaceRefund] | list[OfficialRefund] | None) -> set[int]:
    if not refunds:
        return set()
    numbers: set[int] = set()
    for refund in refunds:
        numbers.update(refund.horse_numbers)
    return numbers


def _refund_bets(refunds: list[RaceRefund] | list[OfficialRefund] | None) -> set[str] | None:
    if not refunds:
        return None
    found: set[str] = set()
    printed = False
    for refund in refunds:
        if refund.bet_types:
            printed = True
            found.update(refund.bet_types)
    if not printed:
        return None
    return found


def _merge_refunds(
    netkeiba: list[RaceRefund] | None,
    official: list[OfficialRefund] | None,
    fetched_at: datetime,
    *,
    jra_source: str = "jra_html",
) -> tuple[list[RaceRefund] | None, str | None]:
    """Keep the printed refund. Do not invent horses the page did not name."""
    if not official:
        return netkeiba, None
    jra_records = [
        RaceRefund(
            horse_numbers=list(item.horse_numbers),
            bet_types=list(item.bet_types) if item.bet_types else None,
            bracket_numbers=list(item.bracket_numbers) if item.bracket_numbers else None,
            source=jra_source,
            fetched_at=fetched_at,
        )
        for item in official
    ]
    if not netkeiba:
        return jra_records, None
    if _refund_horses(netkeiba) != _refund_horses(jra_records):
        return netkeiba, _refund_mismatch_text(netkeiba, jra_records)
    net_bets = _refund_bets(netkeiba)
    jra_bets = _refund_bets(jra_records)
    bet_warning = (
        JRA_REFUND_MISMATCH
        if net_bets is not None and jra_bets is not None and net_bets != jra_bets
        else None
    )
    jra_brackets = [
        number for item in jra_records if item.bracket_numbers for number in item.bracket_numbers
    ]
    merged: list[RaceRefund] = []
    for record in netkeiba:
        update: dict[str, object] = {}
        if record.bet_types is None and jra_bets:
            update["bet_types"] = sorted(jra_bets)
        if record.bracket_numbers is None and jra_brackets:
            update["bracket_numbers"] = jra_brackets
            update["source"] = "+".join(part for part in (record.source, jra_source) if part)
        if update:
            record = record.model_copy(update=update)
        merged.append(record)
    return merged, bet_warning


def _refund_mismatch_text(netkeiba: list[RaceRefund], official: list[RaceRefund]) -> str:
    only_net = sorted(_refund_horses(netkeiba) - _refund_horses(official))
    only_jra = sorted(_refund_horses(official) - _refund_horses(netkeiba))
    parts: list[str] = []
    if only_net:
        parts.append("netkeibaのみ: " + "、".join(f"{number}番" for number in only_net))
    if only_jra:
        parts.append("JRAのみ: " + "、".join(f"{number}番" for number in only_jra))
    if not parts:
        return JRA_REFUND_MISMATCH
    return f"{JRA_REFUND_MISMATCH}: " + "; ".join(parts)


def _refund_status_warning(
    results: list[SettledFinisher], refunds: list[RaceRefund] | None
) -> str | None:
    """A printed refund for a horse that was not 取消 or 除外 is a warning."""
    if not refunds:
        return None
    allowed = {
        row.horse_number
        for row in results
        if row.status in {"scratched", "excluded"} and row.horse_number is not None
    }
    bad: list[str] = []
    seen: set[int] = set()
    for refund in refunds:
        for number in refund.horse_numbers:
            if number in allowed or number in seen:
                continue
            seen.add(number)
            bad.append(str(number))
    if not bad:
        return None
    return f"{REFUND_NOT_NON_RUNNER}: " + "、".join(bad)


def _as_status(value: str | None) -> ResultRunnerStatus | None:
    if value in {"finished", "scratched", "excluded", "did_not_finish", "disqualified", "unknown"}:
        return cast(ResultRunnerStatus, value)
    return None


def _as_source(value: str) -> ResultSource:
    if value in _SOURCE_ORDER:
        return cast(ResultSource, value)
    return "netkeiba_html"


def _as_phase(value: str | None) -> ResultPhase | None:
    if value in {"provisional", "confirmed"}:
        return cast(ResultPhase, value)
    return None


def _result_source(value: str) -> str:
    if value in _SOURCE_ORDER:
        return value
    return "netkeiba_html"


def _result_block_warning(loaded: FallbackFetch) -> str:
    """Map a refused fetch onto the result warnings. The yen amount is not a status."""
    if loaded.blocked_reason == "captcha":
        return loaded.warning or "netkeiba returned a captcha"
    if loaded.blocked_reason == "challenge":
        return loaded.warning or "netkeiba returned a challenge"
    if loaded.blocked_reason == "http_429" or loaded.http_status == 429:
        return loaded.warning or "race result returned 429"
    if loaded.blocked_reason == "http_403" or (
        loaded.http_status == 403 and not loaded.login_required
    ):
        return RACE_RESULT_FORBIDDEN
    return RACE_RESULT_LOGIN


def _phase_label(text: str) -> str | None:
    compact = _compact(text)
    if compact in {"確定前", "結果確定前", "未確定", "暫定", "provisional"}:
        return "provisional"
    if compact in {"結果確定", "確定", "confirmed"}:
        return "confirmed"
    return None


_CLASS_LABELS = (
    "新馬",
    "未勝利",
    "1勝クラス",
    "2勝クラス",
    "3勝クラス",
    "１勝クラス",
    "２勝クラス",
    "３勝クラス",
    "オープン",
    "リステッド",
    "L",
    "G1",
    "G2",
    "G3",
    "ＧⅠ",
    "ＧⅡ",
    "ＧⅢ",
    "Jpn1",
    "Jpn2",
    "Jpn3",
    "500万下",
    "1000万下",
    "1600万下",
)


def _race_class_on_page(data02: Tag) -> str | None:
    """Class printed in its own span. The race name and age condition are not a class."""
    for span in data02.find_all("span"):
        if not isinstance(span, Tag):
            continue
        text = _compact(span.get_text())
        if text in _CLASS_LABELS:
            return text
    return None


def _result_phase_on_page(soup: BeautifulSoup) -> str | None:
    """Printed phase, or confirmed when payouts and the full order are both on the page.

    A printed 確定前 wins over the payout table. The title 「結果・払戻」, the
    meta 「速報」, and the nav 「ゴール後 30秒速報」 are not a phase.
    """
    labeled = _labeled_result_phase(soup)
    if labeled is not None:
        return labeled
    if _confirmed_by_payout_and_full_order(soup):
        return "confirmed"
    return None


def _labeled_result_phase(soup: BeautifulSoup) -> str | None:
    """Phase only from a status label on the race header, not from nav or meta text."""
    for node in soup.select(".RaceResultState, [data-result-phase]"):
        if not isinstance(node, Tag):
            continue
        raw = node.get("data-result-phase")
        label = raw if isinstance(raw, str) and raw.strip() else node.get_text()
        phase = _phase_label(str(label))
        if phase is not None:
            return phase
    header = soup.select_one(".RaceList_Item02")
    if not isinstance(header, Tag):
        return None
    if header.select_one(".Race_Provisional") is not None:
        return "provisional"
    if header.select_one(".Race_Fixed") is not None:
        return "confirmed"
    for node in header.find_all(True):
        if not isinstance(node, Tag):
            continue
        own = "".join(str(piece) for piece in node.find_all(string=True, recursive=False))
        phase = _phase_label(own)
        if phase is not None:
            return phase
    return None


_YEN_MARK = re.compile(r"\d[\d,]*円")


def _confirmed_by_payout_and_full_order(soup: BeautifulSoup) -> bool:
    """Payout yen plus every starter. The early five-row flash is not this."""
    if _is_flash_table(soup):
        return False
    if not any(
        isinstance(table, Tag) and _YEN_MARK.search(table.get_text())
        for table in soup.select("table.Payout_Detail_Table")
    ):
        return False
    table = _result_table(soup)
    if table is None:
        return False
    rows = _data_rows(table)
    header = soup.select_one(".RaceData02")
    if not rows or not isinstance(header, Tag):
        return False
    match = re.search(r"(\d+)\s*頭", header.get_text(" ", strip=True))
    if match is None:
        return False
    return len(rows) == int(match.group(1))


def _race_number_on_page(soup: BeautifulSoup) -> int | None:
    """Race number printed in the title. The race id's last digits are not used."""
    if soup.title is None:
        return None
    match = re.search(r"(\d{1,2})\s*[RＲ]", soup.title.get_text())
    if match is None:
        return None
    number = int(match.group(1))
    if 1 <= number <= 12:
        return number
    return None


def _finish_status(rank_text: str) -> tuple[int | None, str | None, str | None, bool]:
    """Rank, status code, printed label, and whether the row says 降着.

    Non-finishers keep a null rank. A demoted horse keeps the official placing.
    """
    demoted = "降着" in rank_text
    compact = _compact(rank_text.replace("降着", ""))
    dead_heat = re.fullmatch(r"(\d+)(?:同着|（同着）|\(同着\)|同)?", compact)
    if dead_heat is not None:
        return int(dead_heat.group(1)), "finished", None, demoted
    code = _STATUS_BY_LABEL.get(compact)
    if code is not None:
        return None, code, compact, demoted
    printed = _compact(rank_text)
    if printed and printed not in _PLACEHOLDERS:
        return None, "unknown", printed, demoted
    return None, None, None, demoted


_NON_RUNNER_STATUS = frozenset({"scratched", "excluded"})
_FLASH_MARK = re.compile(r"5着まで|上位5頭|全着順を見|全着順を表示")
_EARLY_ORDER = "runners on the early result, full order not on the page"


def _class_tokens(tag: Tag) -> set[str]:
    raw = tag.get("class") or []
    if isinstance(raw, str):
        return set(raw.split())
    return {str(token) for token in raw}


def _result_tables(soup: BeautifulSoup) -> list[Tag]:
    """Every 全着順 table. A payout block with another summary is not one."""
    found: list[Tag] = []
    for table in soup.find_all("table"):
        if not isinstance(table, Tag):
            continue
        summary = table.get("summary")
        if isinstance(summary, list):
            summary = " ".join(str(part) for part in summary)
        if isinstance(summary, str) and "全着順" in summary:
            found.append(table)
    return found


def _result_table(soup: BeautifulSoup) -> Tag | None:
    """The full order when the page also prints a shorter 全着順 block.

    The early page can put a 5-row table before the full one. The full table
    wins. A flash table loses to any longer table that is not itself a flash.
    """
    tables = _result_tables(soup)
    if not tables:
        return None

    def rank(table: Tag) -> tuple[int, int]:
        flash = 1 if _table_is_flash(table, soup) else 0
        return (-flash, len(_data_rows(table)))

    return max(tables, key=rank)


def _data_rows(table: Tag) -> list[Tag]:
    return [
        row for row in table.find_all("tr") if isinstance(row, Tag) and row.find("td") is not None
    ]


def _table_is_flash(table: Tag, soup: BeautifulSoup) -> bool:
    """True when this table is the early top rows, not the full order.

    ``Table_Show_All`` with any row that is not ``FirstDisplay`` is the full
    order. The same class on a table whose every row is ``FirstDisplay`` and
    that still says 全着順を見る is the early block with the class copied on.
    A real 5-runner ``HorseList`` table is not this case.
    """
    rows = _data_rows(table)
    if not rows or not all("FirstDisplay" in _class_tokens(row) for row in rows):
        return False
    marked = _FLASH_MARK.search(soup.get_text(" ", strip=True)) is not None
    if "Table_Show_All" in _class_tokens(table):
        return marked
    if marked:
        return True
    # A real 5-runner field that is only FirstDisplay rows, with no
    # Table_Show_All, looks the same as the early flash. The page does not
    # say which it is, so this stays incomplete (fail closed). An ordinary
    # HorseList table of five runners is not this case and stays complete.
    return len(rows) == 5


def _is_flash_table(soup: BeautifulSoup) -> bool:
    """True when the order we would read is still the early 速報 table."""
    table = _result_table(soup)
    if table is None:
        return False
    return _table_is_flash(table, soup)


def result_html_is_partial(html: str) -> bool:
    """True when a result page would undercount a same-day trend.

    The early flash is partial. So is a table whose rows that ran are short
    of the printed ``N頭`` after 取消 and 除外. A page with no finish table
    is unsettled. A five-horse ``HorseList`` table that matches ``N頭`` is
    not partial. Neither an unsettled page nor a partial page is a final
    result; ``result_html_is_final`` is what the cache may replay.
    """
    soup = BeautifulSoup(html, "lxml")
    if _is_flash_table(soup):
        return True
    table = _result_table(soup)
    if table is None:
        return False
    rows = _data_rows(table)
    if not rows:
        return False
    header = soup.select_one(".RaceData02")
    text = header.get_text(" ", strip=True) if header is not None else ""
    match = re.search(r"(\d+)\s*頭", text)
    if match is None:
        return False
    starters = int(match.group(1))
    non_runners = 0
    for row in rows:
        label = re.sub(r"\s+", "", row.get_text())
        if "取消" in label or "除外" in label:
            non_runners += 1
    return len(rows) - non_runners < starters - non_runners


class _NoFetch:
    """Stand-in client so a finality check cannot open a URL."""

    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str:
        raise RuntimeError("result finality does not fetch")

    def post(
        self,
        url: str,
        data: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str:
        raise RuntimeError("result finality does not fetch")

    def close(self) -> None:
        return None


def result_html_is_final(html: str) -> bool:
    """True only when this result document is confirmed and complete.

    A flash table, a short order, an unsettled page, and a provisional label
    are not final. The check parses the HTML already in hand. It does not
    fetch, and it does not read a cached copy.
    """
    if result_html_is_partial(html):
        return False
    scraper = NetkeibaScraper(http_client=cast(HTTPClient, _NoFetch()), headless_render="off")
    settled = scraper._parse_settled_race_result(
        BeautifulSoup(html, "lxml"),
        race_id="",
        fetched_at=datetime.min,
    )
    return settled.complete is True and settled.result_phase == "confirmed"


def _non_runner_count(results: list[SettledFinisher]) -> int:
    """取消 and 除外 did not start. 中止 and 失格 did."""
    return sum(1 for row in results if row.status in _NON_RUNNER_STATUS)


def _assess_complete(
    results: list[SettledFinisher],
    entry_count: int | None,
    *,
    flash_only: bool = False,
) -> tuple[bool, str | None]:
    """Incomplete when the rows that ran are short of the starters who ran.

    ``entry_count`` is the printed ``N頭``. Scratched and excluded rows are
    taken off both sides. A flash table whose own ``N頭`` was rewritten to the
    visible five is still incomplete.
    """
    if entry_count is None:
        return False, "race result incomplete: card runner count was not on the page"
    non_runners = _non_runner_count(results)
    ran = len(results) - non_runners
    expected = entry_count - non_runners
    if ran < expected:
        return False, f"race result incomplete: {ran} of {expected} runners"
    if flash_only:
        return False, f"race result incomplete: {ran} {_EARLY_ORDER}"
    if len(results) != entry_count:
        return False, f"race result incomplete: {len(results)} of {entry_count} runners"
    missing = [
        str(row.horse_number) if row.horse_number is not None else "?"
        for row in results
        if row.status is None
    ]
    if missing:
        return False, "race result incomplete: runner missing status: " + "、".join(missing)
    return True, None


def _result_stopped(settled: SettledRaceResult) -> bool:
    """HTTP 401/403, a login wall, a captcha, or a challenge.

    ``--wait-complete`` must not open the URL again. A payout of 403円 or
    1403円 is not a refusal. Only the fetch flags are.
    """
    if settled.blocked_reason in {"captcha", "challenge", "login", "http_403", "http_429"}:
        return True
    return bool(settled.login_required or settled.http_status in {401, 403, 429})


def _merged_flash(pages: list[FetchedBody], runner_count: int) -> bool:
    """True when every HTML document is still the early table and nothing was added."""
    html_pages = [page for page in pages if page.body.lstrip().startswith("<")]
    if not html_pages:
        return False
    soups = [BeautifulSoup(page.body, "lxml") for page in html_pages]
    if not _is_flash_table(soups[0]):
        return False
    table = _result_table(soups[0])
    if table is None or len(_data_rows(table)) != runner_count:
        return False
    return all(_is_flash_table(soup) for soup in soups)


def _merge_phase(current: str | None, new: str | None) -> tuple[str | None, bool]:
    if new is None:
        return current, False
    if current is None:
        return new, False
    if current != new:
        return None, True
    return current, False


def _runner_key(row: SettledFinisher) -> str:
    if row.horse_number is not None:
        return f"n:{row.horse_number}"
    return f"name:{row.horse_name}"


def _merge_runners(
    base: list[SettledFinisher], extra: list[SettledFinisher]
) -> list[SettledFinisher]:
    """Keep HTML rows, then append runners the table did not have."""
    order: list[str] = []
    rows: dict[str, SettledFinisher] = {}
    for row in base:
        key = _runner_key(row)
        if key not in rows:
            order.append(key)
        rows[key] = row
    for row in extra:
        key = _runner_key(row)
        if key not in rows:
            order.append(key)
            rows[key] = row
            continue
        current = rows[key]
        if current.status is None and row.status is not None:
            rows[key] = current.model_copy(
                update={
                    "rank": row.rank,
                    "status": row.status,
                    "status_label": row.status_label,
                    "demoted": row.demoted or current.demoted,
                    "source": row.source,
                }
            )
    return [rows[key] for key in order]


def _race_source(results: list[SettledFinisher], payouts: list[RacePayout]) -> str | None:
    found = [
        source
        for source in _SOURCE_ORDER
        if any(row.source == source for row in results)
        or any(payout.source == source for payout in payouts)
    ]
    if not found:
        return None
    return "+".join(found)


def _mapping_text(row: dict[str, object], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if value is None or value == "":
            continue
        return str(value)
    return ""


def _finisher_from_mapping(
    row: dict[str, object], source: str, fetched_at: datetime
) -> SettledFinisher | None:
    """One runner object embedded in the page's JSON."""
    rank_text = _mapping_text(row, "rank", "着順", "Rank")
    label_text = _mapping_text(row, "status_label", "区分")
    status_text = _mapping_text(row, "status")
    probe = (
        label_text if label_text and not re.fullmatch(r"\d+", _compact(rank_text)) else rank_text
    )
    if not probe and label_text:
        probe = label_text
    rank, status, status_label, demoted = _finish_status(probe or label_text)
    if "降着" in label_text or "降着" in rank_text or row.get("demoted") is True:
        demoted = True
    explicit = _as_status(status_text)
    if explicit is not None:
        status = explicit
        if explicit in {"scratched", "excluded", "did_not_finish", "disqualified"}:
            rank = None
            if isinstance(label_text, str) and label_text:
                status_label = _compact(label_text)
        elif explicit == "finished":
            status_label = None
    horse_number = _optional_int(_mapping_text(row, "horse_number", "馬番", "Umaban"))
    horse_name = _optional_text(_mapping_text(row, "horse_name", "馬名", "Bamei"))
    if horse_name is None and horse_number is None:
        return None
    horse_id_text = _optional_text(_mapping_text(row, "horse_id", "馬ID"))
    return SettledFinisher(
        rank=rank,
        status=_as_status(status),
        status_label=status_label,
        demoted=demoted,
        bracket_number=_optional_int(_mapping_text(row, "bracket_number", "枠", "Wakuban")),
        horse_number=horse_number,
        horse_name=horse_name,
        horse_id=horse_id_text,
        weight=_optional_float(_mapping_text(row, "weight", "斤量")),
        jockey_name=_optional_text(_mapping_text(row, "jockey_name", "騎手")),
        finish_time=_parse_finish_time(_mapping_text(row, "finish_time", "タイム")),
        margin=_optional_text(_mapping_text(row, "margin", "着差")),
        last_3f=_optional_float(_mapping_text(row, "last_3f", "後3F")),
        popularity=_optional_int(_mapping_text(row, "popularity", "人気")),
        odds=_optional_float(_mapping_text(row, "odds", "単勝オッズ")),
        passing_order=_optional_text(_mapping_text(row, "passing_order", "コーナー通過順")),
        source=_as_source(source),
        fetched_at=fetched_at,
    )


def _venue_code(codes: dict[str, str], name: str) -> str | None:
    for code, venue in codes.items():
        if venue == name:
            return code
    return None


def _official_payout_key(
    header: "_SettledHeader", venue_codes: dict[str, str]
) -> OfficialPayoutKey | None:
    """Match a JRA payout day from values printed on the result page."""
    if (
        header.venue is None
        or header.race_date is None
        or header.kai is None
        or header.meeting_day is None
        or header.race_number is None
    ):
        return None
    code = _venue_code(venue_codes, header.venue)
    if code is None:
        return None
    return OfficialPayoutKey(
        venue_code=code,
        year=header.race_date.year,
        kai=header.kai,
        meeting_day=header.meeting_day,
        race_date=header.race_date,
        race_number=header.race_number,
    )


@dataclass
class _SettledHeader:
    """Race header read from the result page. Missing pieces stay null."""

    race_name: str | None = None
    race_date: date | None = None
    venue: str | None = None
    distance: int | None = None
    track_type: str | None = None
    track_condition: str | None = None
    weather: str | None = None
    race_class: str | None = None
    entry_count: int | None = None
    kai: int | None = None
    meeting_day: int | None = None
    race_number: int | None = None
    result_phase: str | None = None
    track_condition_raw: str | None = None
    race_class_raw: str | None = None
    race_grade: str | None = None


def fewer_recent_runs_warning(requested: int) -> str:
    """Warning when the public page has fewer runs than the caller asked for."""
    return f"fewer than {requested} recent runs available without login"


@dataclass
class PublicHorseRuns:
    """Runs visible on the horse result page without a netkeiba login.

    This object does not carry cookies or credentials. A later login wall is
    recorded on ``login_required_for_more`` and is not fetched.
    """

    performances: list[HorsePerformance]
    runs_fetched: int
    login_required_for_more: bool | None
    source: str | None
    fetched_at: datetime
    warning: str | None


def _login_flag_value(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    return None


def _merge_login(current: bool | None, extra: bool | None) -> bool | None:
    if current is True or extra is True:
        return True
    if current is False or extra is False:
        return False
    return None


def _in_skipped_region(node: Tag) -> bool:
    current: Tag | None = node
    while current is not None:
        if current.name in _SKIPPED_REGION:
            return True
        role = str(current.get("role") or "")
        if role in {"navigation", "banner", "contentinfo"}:
            return True
        classes = " ".join(str(part) for part in (current.get("class") or []))
        if re.search(r"\b(header|footer|globalnav|gnav)\b", classes, re.IGNORECASE):
            return True
        parent = current.parent
        current = parent if isinstance(parent, Tag) else None
    return False


def _login_required_from_html(soup: BeautifulSoup) -> bool | None:
    """True, false, or None from notes on the result page. Nav login links are ignored."""
    flag: bool | None = None
    for node in soup.select("[data-login-required-for-more]"):
        if not isinstance(node, Tag):
            continue
        raw = str(node.get("data-login-required-for-more") or "").strip().lower()
        if raw in {"true", "1", "yes"}:
            return True
        if raw in {"false", "0", "no"}:
            flag = False
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag) or _in_skipped_region(anchor):
            continue
        href = str(anchor.get("href") or "")
        label = _compact(anchor.get_text())
        if re.search(r"login|signin|regist", href, re.IGNORECASE) and re.search(
            r"続き|全成績|もっと見る", label
        ):
            return True
    saw_false = flag is False
    for node in soup.find_all(["p", "div", "span", "li", "td", "th"]):
        if not isinstance(node, Tag) or _in_skipped_region(node):
            continue
        compact = _compact(node.get_text(" ", strip=True))
        if not compact or len(compact) > 80:
            continue
        if _LOGIN_MORE.search(compact):
            return True
        if _LOGIN_COMPLETE.search(compact):
            saw_false = True
    return False if saw_false else None


def _horse_captcha_wall(html: str) -> bool:
    """True when the document is a captcha challenge and not a result table."""
    soup = BeautifulSoup(html, "lxml")
    if soup.select_one("table.db_h_race_results, table.nk_tb_common"):
        return False
    if soup.select_one(
        ".g-recaptcha, .h-captcha, iframe[src*='recaptcha'], iframe[src*='hcaptcha']"
    ):
        return True
    title = soup.title.get_text(" ", strip=True) if soup.title is not None else ""
    heading = ""
    h1 = soup.find("h1")
    if h1 is not None:
        heading = h1.get_text(" ", strip=True)
    label = f"{title} {heading}".lower()
    return "captcha" in label or "ロボット" in label


def _horse_page_offers_network_fallback(html: str, page_url: str) -> bool:
    """True when the page itself points at more public data or has not rendered."""
    if same_site_horse_result_urls(html, page_url):
        return True
    soup = BeautifulSoup(html, "lxml")
    if soup.select_one("[data-horse-results='partial'], .horse_result_loading"):
        return True
    for node in soup.find_all(string=re.compile(r"読み込み中")):
        parent = node.parent
        if isinstance(parent, Tag) and not _in_skipped_region(parent):
            return True
    return False


def _run_key(run: HorsePerformance) -> tuple[str, ...]:
    if run.race_id:
        return ("id", run.race_id)
    return ("name", run.race_date.isoformat(), run.race_name, run.venue)


def _merge_tagged(
    base: list[tuple[HorsePerformance, str]],
    extra: list[tuple[HorsePerformance, str]],
) -> list[tuple[HorsePerformance, str]]:
    seen = {_run_key(run) for run, _source in base}
    merged = list(base)
    for run, source in extra:
        key = _run_key(run)
        if key in seen:
            continue
        seen.add(key)
        merged.append((run, source))
    return merged


def _runs_source(sources: list[str]) -> str | None:
    found = [name for name in _SOURCE_ORDER if name in sources]
    if not found:
        return None
    return "+".join(found)


def _performance_from_mapping(row: dict[str, object]) -> HorsePerformance | None:
    """One public run from JSON the result page already contained or called."""
    race_date = parse_japanese_date(_mapping_text(row, "race_date", "日付", "date"))
    if race_date is None:
        return None
    raw_distance = row.get("distance")
    if isinstance(raw_distance, int | float) and not isinstance(raw_distance, bool):
        distance: int | None = int(raw_distance)
        track_type = _optional_text(_mapping_text(row, "track_type"))
    else:
        distance, track_type = _parse_distance_cell(_mapping_text(row, "distance", "距離"))
        named_surface = _optional_text(_mapping_text(row, "track_type"))
        if track_type is None and named_surface:
            track_type = named_surface
    horse_weight, horse_weight_diff = _parse_horse_weight(
        _mapping_text(row, "horse_weight", "馬体重")
    )
    going = _mapping_text(row, "track_condition", "馬場")
    return HorsePerformance(
        race_date=race_date,
        race_id=_optional_text(_mapping_text(row, "race_id", "レースID")),
        race_name=_optional_text(_mapping_text(row, "race_name", "レース名")) or "",
        venue=_optional_text(_mapping_text(row, "venue", "開催")) or "",
        distance=distance,
        track_type=track_type,
        track_condition=_parse_going(going),
        weather=_optional_text(_mapping_text(row, "weather", "天気")),
        entry_count=_optional_int(_mapping_text(row, "entry_count", "頭数")),
        horse_number=_optional_int(_mapping_text(row, "horse_number", "馬番")),
        rank=_optional_int(_mapping_text(row, "rank", "着順")),
        odds=_optional_float(_mapping_text(row, "odds", "オッズ")),
        popularity=_optional_int(_mapping_text(row, "popularity", "人気")),
        jockey_name=_optional_text(_mapping_text(row, "jockey_name", "騎手")),
        weight=_parse_impost(_mapping_text(row, "weight", "斤量")),
        horse_weight=horse_weight,
        horse_weight_diff=horse_weight_diff,
        finish_time=_parse_finish_time(_mapping_text(row, "finish_time", "タイム")),
        margin=_optional_text(_mapping_text(row, "margin", "着差")),
        passing_order=_optional_text(_mapping_text(row, "passing_order", "通過")),
        last_3f=_optional_float(_mapping_text(row, "last_3f", "上り", "上がり")),
        prize_money=_optional_float(_mapping_text(row, "prize_money", "賞金")),
    )


def _tagged_from_json(
    body: str, source: str
) -> tuple[list[tuple[HorsePerformance, str]], bool | None]:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return [], None
    login: bool | None = None
    rows: list[object] | None = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        login = _login_flag_value(payload.get("login_required_for_more"))
        for key in _RUN_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                rows = value
                break
    else:
        return [], None
    tagged: list[tuple[HorsePerformance, str]] = []
    if rows is not None:
        for item in rows:
            if not isinstance(item, dict):
                continue
            perf = _performance_from_mapping(item)
            if perf is not None:
                tagged.append((perf, source))
    return tagged, login


def _compose_horse_run_warning(
    *,
    available: int,
    target: int,
    hard: str | None,
    extra: str | None,
) -> str | None:
    """Hard failures stay as they are. A short public list names the request."""
    if available == 0:
        if extra == HORSE_RESULT_LOGIN:
            return HORSE_RESULT_LOGIN
        if extra in {HORSE_RESULT_FORBIDDEN, HORSE_RESULT_FETCH_FAILED} and hard is None:
            return extra
        if hard:
            return _join_warnings(hard, extra)
        return extra or HORSE_RESULT_FETCH_FAILED
    parts: list[str | None] = []
    if available < target:
        parts.append(fewer_recent_runs_warning(target))
    if extra and extra != HORSE_RESULT_LOGIN:
        parts.append(extra)
    return _join_warnings(*parts)


def _horse_chain_extra(loaded: FallbackFetch) -> str | None:
    if loaded.status == "failed":
        return HORSE_RESULT_FETCH_FAILED
    if loaded.blocked_reason == "captcha":
        return loaded.warning or HORSE_RESULT_CAPTCHA
    if loaded.blocked_reason == "challenge":
        return loaded.warning or "horse result returned a challenge"
    warning = loaded.warning
    if not warning:
        return None
    if "403" in warning:
        return HORSE_RESULT_FORBIDDEN
    if "login" in warning:
        return HORSE_RESULT_LOGIN
    if warning == HEADLESS_UNAVAILABLE:
        return HEADLESS_UNAVAILABLE
    return None


class NetkeibaScraper(BaseScraper):
    """Scraper for netkeiba website (https://race.netkeiba.com)."""

    BASE_URL = "https://race.netkeiba.com"
    DB_URL = "https://db.netkeiba.com"
    ENCODING = "euc-jp"
    # Same browser UA as the odds client. Accept stays HTML because this is a page.
    BROWSER_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/140.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    }

    VENUE_CODES = {
        "01": "札幌",
        "02": "函館",
        "03": "福島",
        "04": "新潟",
        "05": "東京",
        "06": "中山",
        "07": "中京",
        "08": "京都",
        "09": "阪神",
        "10": "小倉",
    }

    def __init__(
        self,
        http_client: HTTPClient | None = None,
        *,
        headless_render: Callable[[str], str] | Literal["auto", "off"] = "auto",
    ):
        """Create a scraper.

        ``headless_render="off"`` skips the browser step and does not warn.
        ``"auto"`` uses Playwright when the browser is installed.
        """
        super().__init__(http_client)
        self._headless_render = headless_render
        self.fetch_mode = "html"
        self._last_loaded: FallbackFetch | None = None
        self._active_client: object | None = None

    def _document_client(self) -> object:
        """HTTP client for one page. NAR uses the browser when fetch_mode is headless."""
        self._active_client = self.http_client
        return self.http_client

    def _document_render(self) -> Callable[[str], str] | Literal["auto", "off"]:
        """Headless step of the fallback chain. ``off`` does not open a browser."""
        return self._headless_render

    def _fetch_site(self) -> str:
        return "netkeiba"

    def _page_encoding(self) -> str | None:
        return "utf-8"

    def _finish_settled(
        self, settled: SettledRaceResult, header: _SettledHeader
    ) -> SettledRaceResult:
        """JRA payout cross-check. NAR overrides this and does not call JRA."""
        return self._with_official_payouts(settled, header)

    def get_weekly_races(self) -> RaceSchedule:
        """Get this week's race schedule from netkeiba.

        The top page is not the race list. Each day of the weekend is the
        date list. A 403 or a login wall stops the remaining days.

        Returns:
            RaceSchedule containing this week's races
        """
        week_start, week_end = get_current_week_dates()
        races: list[Race] = []
        day = week_start
        while day <= week_end:
            try:
                races.extend(self.get_races_by_date(day))
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if isinstance(e, AccessBlocked) or status in {401, 403}:
                    logger.error("Weekly race list stopped on %s: %s", day, e)
                    break
                logger.error("Failed to fetch races for %s: %s", day, e)
            day += timedelta(days=1)

        unique_races = {race.race_id: race for race in races}
        return RaceSchedule(
            week_start=week_start,
            week_end=week_end,
            races=list(unique_races.values()),
            fetched_at=datetime.now(),
        )

    def get_races_by_date(self, target_date: date) -> list[Race]:
        """Get all races held on a specific date.

        Args:
            target_date: Race date to fetch

        Returns:
            Races found on the netkeiba race list for that date
        """
        date_str = target_date.strftime("%Y%m%d")
        races: list[Race] = []

        try:
            list_url = f"{self.BASE_URL}/top/race_list.html"
            headers = {**self.BROWSER_HEADERS, "Referer": f"{self.BASE_URL}/top/"}
            html = self.http_client.get(
                list_url,
                params={"kaisai_date": date_str},
                headers=headers,
                encoding="utf-8",
            )
            if looks_like_login_wall(html):
                raise AccessBlocked(401, "requires login")
            blocked = page_block_reason(html)
            if blocked == "captcha":
                raise AccessBlocked(None, "returned a captcha", reason="captcha")
            if blocked == "challenge":
                raise AccessBlocked(None, "returned a challenge", reason="challenge")
            if blocked == "http_403":
                raise AccessBlocked(403, "returned 403", reason="http_403")
            if blocked == "login":
                raise AccessBlocked(401, "requires login", reason="login")
            races = self._races_on_date(
                BeautifulSoup(html, "lxml"), target_date, date_str, list_url
            )
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if isinstance(e, AccessBlocked) or status in {401, 403}:
                raise
            logger.error(f"Failed to fetch races for {target_date}: {e}")

        unique_races = {race.race_id: race for race in races}
        return sorted(
            unique_races.values(),
            key=lambda race: (race.venue, race.race_number, race.race_id),
        )

    def _races_on_date(
        self, soup: BeautifulSoup, target_date: date, date_str: str, list_url: str
    ) -> list[Race]:
        """The card for ``target_date``.

        ``li.RaceList_DataItem`` rows are the card. A shell that calls the
        date list is not, even when a pickup link carries a race id. Follow
        that URL, and use the sub-list when it has races. A 403 or a login
        wall propagates. If the date list has no sub-list, the inline links
        are the card.
        """
        items = [node for node in soup.select("li.RaceList_DataItem") if isinstance(node, Tag)]
        if items:
            return self._races_from_data_items(items, target_date)
        if self._shell_calls_date_list(soup):
            sub = self._fetch_race_list_sub(date_str, list_url)
            if sub is not None:
                listed = self._races_from_list_soup(sub, target_date)
                if listed:
                    return listed
        return self._races_from_links(soup, target_date)

    def _shell_calls_date_list(self, soup: BeautifulSoup) -> bool:
        """True when the shell's own script asks for the date list."""
        for script in soup.find_all("script"):
            text = script.string if script.string is not None else script.get_text()
            if text and "race_list_get_date_list.html" in text:
                return True
        return False

    def _fetch_race_list_sub(self, date_str: str, list_url: str) -> BeautifulSoup | None:
        """Follow the date-list URL the shell calls, then its sub-list link.

        ``current_group`` is copied from that page. It is not invented.
        A 403 propagates. A login wall stops the chain.
        """
        referer = f"{list_url}?kaisai_date={date_str}"
        headers = {**self.BROWSER_HEADERS, "Referer": referer}
        html = self.http_client.get(
            f"{self.BASE_URL}/top/race_list_get_date_list.html",
            params={"kaisai_date": date_str, "encoding": "UTF-8"},
            headers=headers,
            encoding="utf-8",
        )
        if looks_like_login_wall(html):
            raise AccessBlocked(401, "requires login")
        sub_url = self._sub_list_url(BeautifulSoup(html, "lxml"), date_str)
        if sub_url is None:
            return None
        body = self.http_client.get(sub_url, headers=headers, encoding="utf-8")
        if looks_like_login_wall(body):
            raise AccessBlocked(401, "requires login")
        return BeautifulSoup(body, "lxml")

    def _sub_list_url(self, soup: BeautifulSoup, date_str: str) -> str | None:
        """The ``race_list_sub.html`` link for this date. Prefer ``li.Active``."""
        matches: list[tuple[bool, str]] = []
        for link in soup.find_all("a", href=True):
            if not isinstance(link, Tag):
                continue
            href = str(link.get("href") or "")
            if "race_list_sub.html" not in href or f"kaisai_date={date_str}" not in href:
                continue
            parent = link.find_parent("li")
            classes = parent.get("class") if isinstance(parent, Tag) else []
            if isinstance(classes, str):
                classes = classes.split()
            active = "Active" in [str(token) for token in (classes or [])]
            matches.append((active, href.split("#", 1)[0]))
        if not matches:
            return None
        href = next((item for active, item in matches if active), matches[0][1])
        return urljoin(f"{self.BASE_URL}/top/race_list.html", href)

    def _races_from_list_soup(self, soup: BeautifulSoup, target_date: date) -> list[Race]:
        """Structured race rows, or the older link list when those rows are absent."""
        items = [node for node in soup.select("li.RaceList_DataItem") if isinstance(node, Tag)]
        if items:
            return self._races_from_data_items(items, target_date)
        return self._races_from_links(soup, target_date)

    def _races_from_data_items(self, items: list[Tag], target_date: date) -> list[Race]:
        """One race per ``li.RaceList_DataItem``. Movie links are not races."""
        races: list[Race] = []
        seen: set[str] = set()
        for item in items:
            link = self._card_link(item)
            if link is None:
                continue
            race_id = self._extract_race_id_from_url(str(link.get("href") or ""))
            if not race_id or race_id in seen:
                continue
            seen.add(race_id)
            race = self._race_from_data_item(item, link, race_id, target_date)
            if race is not None:
                races.append(race)
        return races

    def _card_link(self, item: Tag) -> Tag | None:
        """The shutuba or result link. A movie link is not the race."""
        for anchor in item.find_all("a", href=True):
            if not isinstance(anchor, Tag):
                continue
            href = str(anchor.get("href") or "")
            if "race_id=" not in href or "movie" in href.lower():
                continue
            return anchor
        return None

    def _race_from_data_item(
        self, item: Tag, link: Tag, race_id: str, target_date: date
    ) -> Race | None:
        """Copy name, distance, and venue from the list row. A clock is not 発走."""
        try:
            title = item.select_one(".ItemTitle")
            race_number = self._extract_race_number(race_id)
            race_name = self.clean_text(title.get_text()) if isinstance(title, Tag) else ""
            if not race_name:
                race_name = f"{race_number}R"
            distance, track_type = self._extract_distance_info(self._distance_text(item))
            venue_code, venue, round_number, day_number = self._meeting_from_item(
                item, link, race_id
            )
            heads = item.select_one(".RaceList_Itemnumber")
            entry_count = None
            if isinstance(heads, Tag):
                match = re.search(r"(\d+)", heads.get_text())
                if match:
                    entry_count = int(match.group(1))
            return Race(
                race_id=race_id,
                race_name=race_name,
                race_number=race_number,
                race_date=target_date,
                venue=venue,
                venue_code=venue_code,
                round_number=round_number,
                day_number=day_number,
                distance=distance or 0,
                track_type=track_type or "不明",
                entry_count=entry_count,
            )
        except Exception as e:
            logger.warning("Failed to parse race list item %s: %s", race_id, e)
            return None

    def _distance_text(self, item: Tag) -> str:
        """The distance span. ``障2910m`` is not always classed ``RaceList_ItemLong``."""
        for span in item.select(".RaceData span"):
            text = self.clean_text(span.get_text())
            if re.search(r"\d{3,4}\s*m", text):
                return text
        long = item.select_one(".RaceList_ItemLong")
        if isinstance(long, Tag):
            return self.clean_text(long.get_text())
        return ""

    def _meeting_from_item(
        self, item: Tag, link: Tag, race_id: str
    ) -> tuple[str | None, str, int | None, int | None]:
        """Venue, kai, and day from the meeting title, else the race id."""
        meeting = item.find_parent("dl")
        title = meeting.select_one(".RaceList_DataTitle") if isinstance(meeting, Tag) else None
        text = self.clean_text(title.get_text(" ", strip=True)) if isinstance(title, Tag) else ""
        venue_code: str | None = None
        venue = "不明"
        for code, name in self.VENUE_CODES.items():
            if name in text:
                venue_code, venue = code, name
                break
        if venue == "不明":
            venue_code, venue = self._resolve_venue(link, race_id)
        round_number = None
        day_number = None
        round_match = re.search(r"(\d+)\s*回", text)
        day_match = re.search(r"(\d+)\s*日目", text)
        if round_match:
            round_number = int(round_match.group(1))
        if day_match:
            day_number = int(day_match.group(1))
        return venue_code, venue, round_number, day_number

    def _races_from_links(self, soup: BeautifulSoup, target_date: date) -> list[Race]:
        """Race links already present on the shell. Used when the sub list is absent."""
        containers = soup.find_all(
            ["div", "table", "section"],
            class_=re.compile(r"RaceList|race_list|RaceData"),
        )
        search_roots: list[Tag] = containers or [soup]
        races: list[Race] = []
        seen_ids: set[str] = set()
        for root in search_roots:
            for link in root.find_all("a", href=re.compile(r"race_id=\d+")):
                if not isinstance(link, Tag):
                    continue
                race_id = self._extract_race_id_from_url(str(link.get("href", "")))
                if not race_id or race_id in seen_ids:
                    continue
                seen_ids.add(race_id)
                race = self._parse_race_link(link, race_id)
                if not race:
                    continue
                venue_code, venue_name = self._resolve_venue(link, race_id)
                races.append(
                    race.model_copy(
                        update={
                            "race_date": target_date,
                            "venue": venue_name,
                            "venue_code": venue_code,
                        }
                    )
                )
        return races

    def get_race_card(self, race_id: str) -> RaceCard | None:
        """Get race card (shutuba-hyou) for a specific race.

        Args:
            race_id: Race ID

        Returns:
            RaceCard with entries or None
        """
        fetched = tokyo_now()
        fallback = PageFallback(
            self._document_client(),
            site=self._fetch_site(),
            headless_render=self._document_render(),
            url_finder=same_site_status_urls,
        )
        loaded = fallback.load(
            url=f"{self.BASE_URL}/race/shutuba.html",
            params={"race_id": race_id},
            headers={**self.BROWSER_HEADERS, "Referer": f"{self.BASE_URL}/top/"},
            encoding=self._page_encoding(),
            fetched_at=fetched,
            should_fallback=self._shutuba_needs_fallback,
            still_incomplete=lambda pages: self._shutuba_pages_incomplete(pages, race_id),
        )
        self._last_loaded = loaded
        if loaded.status == "blocked" and not loaded.pages:
            logger.warning("Shutuba blocked for %s: %s", race_id, loaded.warning)
            return None
        if loaded.status == "failed" or not loaded.pages:
            logger.error("Failed to fetch race card for %s", race_id)
            return None
        try:
            card = self._card_from_shutuba_pages(loaded.pages, race_id)
        except Exception as e:
            logger.error(f"Failed to fetch race card for {race_id}: {e}")
            return None
        if card is None:
            return None
        warning = self._shutuba_warning(card, loaded.warning, loaded.status)
        page_note = None
        if card.race is not None:
            page_venue = None
            if loaded.pages:
                page_venue = self._meeting_header_venue(
                    BeautifulSoup(loaded.pages[0].body, "lxml")
                )
            page_note = page_mismatch_warning(
                race_id,
                venue=page_venue or card.race.venue,
                round_number=card.race.round_number,
                day_number=card.race.day_number,
                race_number=None,
            )
        warning = join_warnings(warning, page_note)
        if warning != card.warning:
            card = card.model_copy(update={"warning": warning})
        return card

    def get_race_result(self, race_id: str) -> list[RaceResult] | None:
        """Get race result rows for CSV export.

        Settlement for ``cli result`` is ``get_settled_race_result``.
        This older reader is not the post-race payout payload.

        Args:
            race_id: Race ID

        Returns:
            List of RaceResult or None
        """
        try:
            url = f"{self.BASE_URL}/race/result.html"
            soup = self.fetch_page(url, params={"race_id": race_id})

            return self._parse_race_results(soup)

        except Exception as e:
            logger.error(f"Failed to fetch race result for {race_id}: {e}")
            return None

    def get_settled_race_result(
        self,
        race_id: str,
        *,
        fetched_at: datetime | None = None,
        wait_complete: bool = False,
        retry_interval: float = 60,
        max_wait: float = 600,
        sleeper: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> SettledRaceResult:
        """Settled finish and payouts for one race.

        Source is ``https://race.netkeiba.com/race/result.html?race_id=``.
        That page is UTF-8. The horse DB pages stay EUC-JP.
        The Session uses the same Chrome UA as odds and horse fetches.
        This is the settlement of this race, not ``/horse/result/{horse_id}/``.
        A failed fetch, a missing race, or a race that has no finish table
        returns empty finishers and payouts with ``warning``. Prices are not made up.

        When the HTML table is shorter than the printed field, or it is only
        the early five-row flash, JSON embedded in the page or a same-site
        result URL the page calls is read next, then an optional headless
        render. HTTP 403 and a login wall stop that chain and are not retried.
        A payout amount that contains 403 is not that refusal.

        ``wait_complete`` refetches until the order covers the starters who
        ran, or ``max_wait`` seconds pass. The gap is at least 60 seconds.
        The caller's ``fetched_at`` is kept on the first attempt. A later
        attempt stores a new timestamp.

        Args:
            race_id: Race ID
            fetched_at: Timestamp stored on the first payload. Defaults to now.
            wait_complete: Refetch while the order is short of the field.
            retry_interval: Seconds between refetches. Raised to 60 when shorter.
            max_wait: Stop once another wait would pass this many seconds.
            sleeper: Pause used between attempts. Defaults to ``time.sleep``.
            clock: Monotonic clock for the wait budget.
            now: Timestamp factory for attempts after the first.

        Returns:
            Settled race result. ``warning`` is set when it is not usable.
        """
        if wait_complete:
            retry_interval = require_finite_seconds(retry_interval, "retry_interval")
            max_wait = require_finite_seconds(max_wait, "max_wait")
        interval = polite_interval(retry_interval)
        mono = clock or time.monotonic
        pause = sleeper or time.sleep
        stamp = now or tokyo_now
        started = mono()
        attempt = 0
        while True:
            fetched = fetched_at if attempt == 0 and fetched_at is not None else stamp()
            settled = self._load_settled_result(race_id, fetched)
            attempt += 1
            if not wait_complete or settled.complete or _result_stopped(settled):
                return settled
            if wait_budget_spent(started, mono(), interval, max_wait):
                return settled
            pause(interval)

    def _load_settled_result(self, race_id: str, fetched: datetime) -> SettledRaceResult:
        """One fetch of the result page, including JSON and headless when short."""
        fallback = PageFallback(
            self._document_client(),
            site=self._fetch_site(),
            headless_render=self._document_render(),
        )
        loaded = fallback.load(
            url=f"{self.BASE_URL}/race/result.html",
            params={"race_id": race_id},
            headers={**self.BROWSER_HEADERS, "Referer": f"{self.BASE_URL}/top/"},
            encoding=self._page_encoding(),
            fetched_at=fetched,
            should_fallback=self._result_html_needs_fallback,
            still_incomplete=lambda pages: self._result_pages_incomplete(pages, race_id, fetched),
        )
        self._last_loaded = loaded
        if loaded.status == "blocked" and not loaded.pages:
            return self._empty_settled_result(
                race_id,
                fetched,
                _result_block_warning(loaded),
                http_status=loaded.http_status,
                login_required=loaded.login_required,
                blocked_reason=loaded.blocked_reason,
            )
        if loaded.status == "failed" or not loaded.pages:
            return self._empty_settled_result(race_id, fetched, RACE_RESULT_FETCH_FAILED)

        settled = self._settled_from_pages(loaded.pages, race_id, fetched)
        if loaded.status == "blocked":
            settled = settled.model_copy(
                update={
                    "warning": _join_warnings(settled.warning, _result_block_warning(loaded)),
                    "http_status": loaded.http_status,
                    "login_required": loaded.login_required,
                    "blocked_reason": loaded.blocked_reason,
                }
            )
        elif (
            loaded.warning == RACE_RESULT_HEADLESS_UNAVAILABLE
            and not settled.complete
            and settled.warning not in _HARD_RESULT_WARNINGS
        ):
            settled = settled.model_copy(
                update={
                    "warning": _join_warnings(settled.warning, RACE_RESULT_HEADLESS_UNAVAILABLE)
                }
            )
        header = self._settled_header(BeautifulSoup(loaded.pages[0].body, "lxml"))
        return self._finish_settled(settled, header)

    def _fetch_race_result_page(self, race_id: str) -> BeautifulSoup:
        """Fetch the race result page with the browser UA and UTF-8."""
        headers = {**self.BROWSER_HEADERS, "Referer": f"{self.BASE_URL}/top/"}
        html = self.http_client.get(
            f"{self.BASE_URL}/race/result.html",
            params={"race_id": race_id},
            headers=headers,
            encoding="utf-8",
        )
        return BeautifulSoup(html, "lxml")

    def _empty_settled_result(
        self,
        race_id: str,
        fetched_at: datetime,
        warning: str,
        header: _SettledHeader | None = None,
        *,
        http_status: int | None = None,
        login_required: bool = False,
        blocked_reason: str | None = None,
    ) -> SettledRaceResult:
        identity = header or _SettledHeader()
        return SettledRaceResult(
            race_id=race_id,
            race_name=identity.race_name,
            race_date=identity.race_date,
            venue=identity.venue,
            distance=identity.distance,
            track_type=identity.track_type,
            track_condition=identity.track_condition,
            weather=identity.weather,
            race_class=identity.race_class,
            entry_count=identity.entry_count,
            fetched_at=fetched_at,
            source=None,
            complete=False,
            result_phase=None,
            results=[],
            payouts=[],
            payout_note=None,
            warning=warning,
            http_status=http_status,
            login_required=login_required,
            blocked_reason=blocked_reason,  # type: ignore[arg-type]
        )

    def _parse_settled_race_result(
        self,
        soup: BeautifulSoup,
        race_id: str,
        fetched_at: datetime,
        *,
        source: str = "netkeiba_html",
    ) -> SettledRaceResult:
        """Read one result page. Do not fill blanks from the race id."""
        header = self._settled_header(soup)
        table = _result_table(soup)
        if not isinstance(table, Tag):
            if header.race_name is None and header.race_date is None and header.venue is None:
                return self._empty_settled_result(race_id, fetched_at, RACE_RESULT_NOT_FOUND)
            return self._empty_settled_result(race_id, fetched_at, RACE_RESULT_NOT_SETTLED, header)

        columns = self._settled_columns(table)
        if any(name not in columns for name in ("rank", "horse_number", "horse_name")):
            return self._empty_settled_result(
                race_id, fetched_at, RACE_RESULT_TABLE_MALFORMED, header
            )

        results = self._settled_finishers(table, columns, source=source, fetched_at=fetched_at)
        if not results:
            return self._empty_settled_result(race_id, fetched_at, RACE_RESULT_EMPTY, header)

        payouts, payout_note = self._settled_payouts(soup, source=source, fetched_at=fetched_at)
        return self._result_from_parts(
            race_id,
            fetched_at,
            header,
            results,
            payouts,
            payout_note,
            refunds=_html_refunds(soup, source, fetched_at),
        )

    def _settled_header(self, soup: BeautifulSoup) -> _SettledHeader:
        """Name, date, venue, course, and going as printed on the result page."""
        header = _SettledHeader(race_name=self._settled_race_name(soup))
        header.race_date = self._settled_race_date(soup)
        data02 = soup.select_one(".RaceData02")
        if isinstance(data02, Tag):
            venues = set(self.VENUE_CODES.values())
            data_text = data02.get_text(" ", strip=True)
            for span in data02.find_all("span"):
                venue = _clean(span.get_text())
                if venue in venues:
                    header.venue = venue
                    break
            kai_match = re.search(r"(\d+)回", data_text)
            day_match = re.search(r"(\d+)日目", data_text)
            count_match = re.search(r"(\d+)頭", data_text)
            if kai_match:
                header.kai = int(kai_match.group(1))
            if day_match:
                header.meeting_day = int(day_match.group(1))
            if count_match:
                header.entry_count = int(count_match.group(1))
            header.race_class = _race_class_on_page(data02)
        header.race_number = _race_number_on_page(soup)
        header.result_phase = _result_phase_on_page(soup)
        data01 = soup.select_one(".RaceData01")
        if isinstance(data01, Tag):
            header.distance, header.track_type = self._settled_surface(data01)
            data_text = data01.get_text(" ", strip=True)
            weather_match = re.search(r"天候[:：]\s*(\S+)", data_text)
            if weather_match and weather_match.group(1) in _WEATHER:
                header.weather = weather_match.group(1)
            going_match = re.search(r"馬場[:：]\s*(\S+)", data_text)
            if going_match:
                header.track_condition = _parse_going(going_match.group(1))
            if header.track_condition is None:
                item = data01.select_one(".Item03")
                if isinstance(item, Tag):
                    header.track_condition = _parse_going(item.get_text(" ", strip=True))
        return header

    def _settled_race_name(self, soup: BeautifulSoup) -> str | None:
        node = soup.select_one("h1.RaceName")
        if not isinstance(node, Tag):
            return None
        for icon in node.select(".Icon_GradeType"):
            icon.extract()
        return _optional_text(node.get_text())

    def _settled_race_date(self, soup: BeautifulSoup) -> date | None:
        """Prefer the kaisai_date link. Never decode the date from race_id."""
        active = soup.select_one("#RaceList_DateList dd.Active a")
        if isinstance(active, Tag):
            match = re.search(r"kaisai_date=(\d{4})(\d{2})(\d{2})", str(active.get("href", "")))
            if match:
                try:
                    return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                except ValueError:
                    pass
        texts = []
        if soup.title is not None:
            texts.append(soup.title.get_text())
        description = soup.find("meta", attrs={"name": "description"})
        if isinstance(description, Tag):
            content = description.get("content", "")
            texts.append(content if isinstance(content, str) else "")
        for text in texts:
            found = _dated_on_page(text)
            if found is not None:
                return found
        return None

    def _settled_surface(self, data01: Tag) -> tuple[int | None, str | None]:
        for span in data01.find_all("span"):
            distance, track_type = _parse_distance_cell(span.get_text())
            if distance is not None:
                return distance, track_type
        return _parse_distance_cell(data01.get_text())

    def _settled_columns(self, table: Tag) -> dict[str, int]:
        header_row = table.find("tr")
        columns: dict[str, int] = {}
        if not isinstance(header_row, Tag):
            return columns
        cells = [
            cell
            for cell in header_row.find_all(["th", "td"], recursive=False)
            if isinstance(cell, Tag)
        ]
        for index, cell in enumerate(cells):
            field_name = _SETTLED_HEADERS.get(_header_label(cell.get_text()))
            if field_name is not None and field_name not in columns:
                columns[field_name] = index
        return columns

    def _settled_finishers(
        self,
        table: Tag,
        columns: dict[str, int],
        *,
        source: str,
        fetched_at: datetime,
    ) -> list[SettledFinisher]:
        finishers: list[SettledFinisher] = []
        previous_rank: int | None = None
        for row in table.find_all("tr")[1:]:
            if not isinstance(row, Tag):
                continue
            cols = [cell for cell in row.find_all("td", recursive=False) if isinstance(cell, Tag)]
            if not cols:
                continue
            finisher = self._settled_finisher(
                cols, columns, row=row, source=source, fetched_at=fetched_at
            )
            if finisher is None:
                continue
            rank_text = _compact(_cell_text(cols, columns, "rank"))
            if finisher.rank is None and rank_text in {"同着", "（同着）", "(同着)"}:
                if previous_rank is not None:
                    finisher = finisher.model_copy(
                        update={"rank": previous_rank, "status": "finished", "status_label": None}
                    )
            if finisher.rank is not None:
                previous_rank = finisher.rank
            finishers.append(finisher)
        return finishers

    def _settled_finisher(
        self,
        cols: list[Tag],
        columns: dict[str, int],
        *,
        row: Tag | None = None,
        source: str,
        fetched_at: datetime,
    ) -> SettledFinisher | None:
        horse_cell = _cell(cols, columns, "horse_name")
        horse_name = _optional_text(horse_cell.get_text()) if horse_cell is not None else None
        horse_number = _optional_int(_cell_text(cols, columns, "horse_number"))
        if horse_name is None and horse_number is None:
            return None
        horse_id = None
        if horse_cell is not None:
            for link in horse_cell.find_all("a", href=True):
                match = re.search(r"horse/(\d+)", str(link.get("href", "")))
                if match:
                    horse_id = match.group(1)
                    break
        rank, status, status_label, demoted = _finish_status(_cell_text(cols, columns, "rank"))
        if row is not None and "降着" in row.get_text():
            demoted = True
        horse_weight, horse_weight_diff, horse_weight_raw = _settled_horse_weight(
            _cell_text(cols, columns, "horse_weight") if "horse_weight" in columns else None
        )
        return SettledFinisher(
            rank=rank,
            status=_as_status(status),
            status_label=status_label,
            demoted=demoted,
            bracket_number=_optional_int(_cell_text(cols, columns, "bracket_number")),
            horse_number=horse_number,
            horse_name=horse_name,
            horse_id=horse_id,
            weight=_parse_impost(_cell_text(cols, columns, "weight")),
            jockey_name=_optional_text(_cell_text(cols, columns, "jockey_name")),
            finish_time=_parse_finish_time(_cell_text(cols, columns, "finish_time")),
            margin=_optional_text(_cell_text(cols, columns, "margin")),
            last_3f=_optional_float(_cell_text(cols, columns, "last_3f")),
            popularity=_optional_int(_cell_text(cols, columns, "popularity")),
            odds=_optional_float(_cell_text(cols, columns, "odds")),
            passing_order=_optional_text(_cell_text(cols, columns, "passing_order")),
            horse_weight=horse_weight,
            horse_weight_diff=horse_weight_diff,
            horse_weight_raw=horse_weight_raw,
            source=_as_source(source),
            fetched_at=fetched_at,
        )

    def _settled_payouts(
        self,
        soup: BeautifulSoup,
        *,
        source: str,
        fetched_at: datetime,
    ) -> tuple[list[RacePayout], str | None]:
        """Read 払戻 rows. A missing or unpaired price is omitted, not invented."""
        tables = soup.select("table.Payout_Detail_Table")
        if not tables:
            return [], RACE_RESULT_PAYOUT_ABSENT

        payouts: list[RacePayout] = []
        seen: set[str] = set()
        unpaired: list[str] = []
        blank: list[str] = []
        for table in tables:
            for row in table.find_all("tr"):
                if not isinstance(row, Tag):
                    continue
                label_cell = row.find("th")
                if not isinstance(label_cell, Tag):
                    continue
                label = _clean(label_cell.get_text())
                if not label or _compact(label) == "返還":
                    continue
                result_cell = row.find("td", class_="Result")
                payout_cell = row.find("td", class_="Payout")
                if not isinstance(result_cell, Tag) or not isinstance(payout_cell, Tag):
                    unpaired.append(label)
                    continue
                combinations = _payout_combinations(result_cell)
                amounts = _yen_amounts(payout_cell)
                if not combinations or len(combinations) != len(amounts):
                    unpaired.append(label)
                    continue
                popularity_cell = row.find("td", class_="Ninki")
                popularities = (
                    _payout_popularities(popularity_cell)
                    if isinstance(popularity_cell, Tag)
                    else []
                )
                popularity_ok = len(popularities) == len(combinations)
                tickets: list[RacePayout] = []
                dropped_price = False
                for index, (combination, amount) in enumerate(
                    zip(combinations, amounts, strict=True)
                ):
                    if amount is None:
                        dropped_price = True
                        continue
                    popularity = popularities[index] if popularity_ok else None
                    tickets.append(
                        RacePayout(
                            bet_type=label,
                            combination=combination,
                            payout=amount,
                            popularity=popularity,
                            source=_as_source(source),
                            fetched_at=fetched_at,
                        )
                    )
                if not tickets:
                    unpaired.append(label)
                    continue
                payouts.extend(tickets)
                seen.add(_canonical_payout(label))
                if dropped_price:
                    blank.append(label)

        unpaired_keys = {_canonical_payout(label) for label in unpaired}
        blank_keys = {_canonical_payout(label) for label in blank}
        missing = [
            name
            for name in _PAYOUT_BET_TYPES
            if name not in seen and name not in unpaired_keys and name not in blank_keys
        ]
        notes = [
            note
            for note in (
                _join_note(RACE_RESULT_PAYOUT_MISSING, missing),
                _join_note(RACE_RESULT_PAYOUT_UNPAIRED, unpaired),
                _join_note(RACE_RESULT_PAYOUT_BLANK, blank),
            )
            if note
        ]
        return payouts, " ".join(notes) or None

    def _result_html_needs_fallback(self, html: str) -> bool:
        """True when the result table is missing columns, empty, or short of the card."""
        soup = BeautifulSoup(html, "lxml")
        table = _result_table(soup)
        if not isinstance(table, Tag):
            return False
        columns = self._settled_columns(table)
        if any(name not in columns for name in ("rank", "horse_number", "horse_name")):
            return True
        header = self._settled_header(soup)
        rows = self._settled_finishers(
            table,
            columns,
            source="netkeiba_html",
            fetched_at=datetime.min,
        )
        if not rows:
            return True
        if _is_flash_table(soup):
            return True
        if header.entry_count is None:
            return False
        return len(rows) < header.entry_count

    def _result_pages_incomplete(
        self, pages: list[FetchedBody], race_id: str, fetched_at: datetime
    ) -> bool:
        """True when HTML plus JSON still does not cover the card."""
        settled = self._settled_from_pages(pages, race_id, fetched_at)
        if settled.warning in {
            RACE_RESULT_NOT_FOUND,
            RACE_RESULT_NOT_SETTLED,
            RACE_RESULT_FETCH_FAILED,
            RACE_RESULT_FORBIDDEN,
            RACE_RESULT_LOGIN,
        }:
            return False
        return not settled.complete

    def _settled_from_pages(
        self, pages: list[FetchedBody], race_id: str, fetched_at: datetime
    ) -> SettledRaceResult:
        """Merge the HTML table with later JSON or headless documents."""
        first = pages[0]
        soup = BeautifulSoup(first.body, "lxml")
        base = self._parse_settled_race_result(
            soup, race_id, first.fetched_at, source=_result_source(first.source)
        )
        header = self._settled_header(soup)
        runners = list(base.results)
        phase = header.result_phase
        phase_disagree = False
        entry_count = header.entry_count
        payouts = list(base.payouts)
        payout_note = base.payout_note
        refunds = base.refunds
        for page in pages[1:]:
            extra_runners, extra_phase, extra_count, extra_payouts, extra_note, extra_refunds = (
                self._supplement_from_page(page, race_id)
            )
            if extra_runners:
                runners = _merge_runners(runners, extra_runners)
            if extra_count is not None and entry_count is None:
                entry_count = extra_count
            phase, disagreed = _merge_phase(phase, extra_phase)
            phase_disagree = phase_disagree or disagreed
            if extra_payouts and not payouts:
                payouts = extra_payouts
                payout_note = extra_note
            if extra_refunds and refunds is None:
                refunds = extra_refunds
        if not runners:
            return base
        header.entry_count = entry_count
        header.result_phase = None if phase_disagree else phase
        return self._result_from_parts(
            race_id,
            fetched_at,
            header,
            runners,
            payouts,
            payout_note,
            refunds=refunds,
            phase_disagree=phase_disagree,
            flash_only=_merged_flash(pages, len(runners)),
        )

    def _supplement_from_page(
        self, page: FetchedBody, race_id: str
    ) -> tuple[
        list[SettledFinisher],
        str | None,
        int | None,
        list[RacePayout],
        str | None,
        list[RaceRefund] | None,
    ]:
        text = page.body.lstrip()
        source = _result_source(page.source)
        if not text.startswith("<"):
            runners, phase, entry_count, refunds = self._runners_from_json(
                page.body, source, page.fetched_at
            )
            return runners, phase, entry_count, [], None, refunds
        soup = BeautifulSoup(page.body, "lxml")
        parsed = self._parse_settled_race_result(soup, race_id, page.fetched_at, source=source)
        header = self._settled_header(soup)
        return (
            list(parsed.results),
            header.result_phase,
            header.entry_count,
            list(parsed.payouts),
            parsed.payout_note,
            parsed.refunds,
        )

    def _runners_from_json(
        self, body: str, source: str, fetched_at: datetime
    ) -> tuple[list[SettledFinisher], str | None, int | None, list[RaceRefund] | None]:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return [], None, None, None
        if not isinstance(payload, dict):
            return [], None, None, None
        raw_rows: list[object] | None = None
        for key in _RUNNER_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                raw_rows = value
                break
        runners: list[SettledFinisher] = []
        if raw_rows is not None:
            for item in raw_rows:
                if not isinstance(item, dict):
                    continue
                runner = _finisher_from_mapping(item, source, fetched_at)
                if runner is not None:
                    runners.append(runner)
        phase = _phase_label(str(payload.get("result_phase") or ""))
        count = payload.get("entry_count")
        entry_count = count if isinstance(count, int) else None
        return runners, phase, entry_count, _refunds_from_payload(payload, source, fetched_at)

    def _result_from_parts(
        self,
        race_id: str,
        fetched_at: datetime,
        header: _SettledHeader,
        results: list[SettledFinisher],
        payouts: list[RacePayout],
        payout_note: str | None,
        *,
        refunds: list[RaceRefund] | None = None,
        phase_disagree: bool = False,
        flash_only: bool = False,
    ) -> SettledRaceResult:
        complete, incomplete = _assess_complete(results, header.entry_count, flash_only=flash_only)
        phase_warning: str | None = None
        phase = None if phase_disagree else header.result_phase
        if phase_disagree:
            phase_warning = RACE_RESULT_PHASE_DISAGREE
        elif phase is None:
            # A full order is not a confirmed result. Keep the warning until a
            # label, payouts plus the full order, or the JRA payout table sets a phase.
            phase_warning = RACE_RESULT_PHASE_UNKNOWN
        return SettledRaceResult(
            race_id=race_id,
            race_name=header.race_name,
            race_date=header.race_date,
            venue=header.venue,
            distance=header.distance,
            track_type=header.track_type,
            track_condition=header.track_condition,
            weather=header.weather,
            race_class=header.race_class,
            race_class_raw=header.race_class_raw,
            race_grade=header.race_grade,
            entry_count=header.entry_count,
            fetched_at=fetched_at,
            source=_race_source(results, payouts),
            complete=complete,
            result_phase=_as_phase(phase),
            results=results,
            payouts=payouts,
            refunds=refunds,
            payout_note=payout_note,
            warning=_join_warnings(incomplete, phase_warning, _horse_weight_warning(results)),
        )

    def _with_official_payouts(
        self, settled: SettledRaceResult, header: _SettledHeader
    ) -> SettledRaceResult:
        """Warn when JRA's public payout list is missing or disagrees. Do not invent prices.

        A popularity-only difference records JRA's 人気 and a light note. When
        the result page did not expose a phase, the JRA payout table can.
        """
        if settled.warning in _HARD_RESULT_WARNINGS:
            return settled
        refunds = settled.refunds
        payouts = list(settled.payouts)
        payout_note = settled.payout_note
        phase = settled.result_phase
        source = settled.source
        notes: list[str | None] = []
        payout_status: int | None = None
        payout_login = False
        payout_reason: str | None = None
        if settled.payouts or settled.refunds:
            key = _official_payout_key(header, self.VENUE_CODES)
            if key is None:
                notes.append(JRA_PAYOUT_UNREACHABLE)
                official: list[OfficialRefund] | None = None
                jra_source = "jra_html"
            else:
                checked = cross_check_payouts(
                    self.http_client,
                    key,
                    [
                        (payout.bet_type, payout.combination, payout.payout, payout.popularity)
                        for payout in settled.payouts
                    ],
                    fetch_mode=self.fetch_mode,
                )
                official = checked.refunds
                jra_source = checked.source
                notes.append(checked.warning)
                payouts, popularity_note = _adopt_jra_popularity(
                    payouts, checked.popularity, jra_source
                )
                payout_note = _append_payout_note(payout_note, popularity_note)
                if phase is None and checked.phase is not None:
                    phase = _as_phase(checked.phase)
                    source = _plus_source(source, jra_source)
                if checked.http_status in {401, 403} or checked.login_required:
                    payout_status = checked.http_status
                    payout_login = checked.login_required
                if checked.blocked_reason in {"captcha", "challenge", "login", "http_403"}:
                    payout_reason = checked.blocked_reason
            refunds, refund_note = _merge_refunds(
                settled.refunds, official, settled.fetched_at, jra_source=jra_source
            )
            notes.append(refund_note)
        notes.append(_refund_status_warning(settled.results, refunds))
        warning = _join_warnings(settled.warning, *notes)
        # Drop the phase warning only after a phase is known. complete alone,
        # including a full order with no payouts and JRA unread, is not enough.
        if phase is not None:
            warning = _drop_warning(warning, RACE_RESULT_PHASE_UNKNOWN)
        update: dict[str, object] = {}
        if warning != settled.warning:
            update["warning"] = warning
        if refunds != settled.refunds:
            update["refunds"] = refunds
        if payouts != list(settled.payouts):
            update["payouts"] = payouts
        if payout_note != settled.payout_note:
            update["payout_note"] = payout_note
        if phase != settled.result_phase:
            update["result_phase"] = phase
        if source != settled.source:
            update["source"] = source
        if payout_status in {401, 403} or payout_login:
            update["http_status"] = payout_status
            update["login_required"] = payout_login
        if payout_reason is not None and settled.blocked_reason is None:
            update["blocked_reason"] = payout_reason
        if not update:
            return settled
        return settled.model_copy(update=update)

    def get_horse_info(
        self,
        horse_id: str,
        *,
        fetched_at: datetime | None = None,
        recent_limit: int = DEFAULT_RECENT_RUNS,
    ) -> Horse | None:
        """Get horse identity and the near runs that are public without login.

        Performances come from ``/horse/result/{horse_id}/``. Every public run
        is returned. ``recent_limit`` (default 9) is the count that avoids a
        shortfall warning and the point at which a same-site URL or headless
        render is no longer tried. Name and 通算成績 come from
        ``/horse/{horse_id}/`` when that page has them, with the result-page
        header as a fallback for the name.

        This is past-race history for near-run evaluation, not the result of the
        race being predicted. Missing cells stay null. A failed or empty result
        page returns no rows and sets ``warning``. HTTP 403, a captcha, and a
        login wall stop the fetch. This method does not read netkeiba
        credentials, cookies, or environment variables.

        Args:
            horse_id: Horse ID
            fetched_at: Timestamp stored on the horse. Defaults to now.
            recent_limit: Public runs required before the shortfall warning.

        Returns:
            Horse information, or None when neither page identifies the horse
        """
        fetched = fetched_at or datetime.now()
        profile_url = f"{self.DB_URL}/horse/{horse_id}/"
        profile_soup: BeautifulSoup | None = None

        try:
            profile_soup = self._fetch_horse_page(profile_url, referer=f"{self.DB_URL}/")
        except Exception as e:
            logger.error("Failed to fetch horse profile for %s: %s", horse_id, e)

        public, result_html = self._load_public_runs(
            horse_id,
            referer=profile_url,
            fetched_at=fetched,
            target=recent_limit,
            limit=None,
        )
        result_soup = (
            BeautifulSoup(result_html, "lxml")
            if result_html is not None and result_html.lstrip().startswith("<")
            else None
        )

        performances = public.performances
        warning = public.warning

        if profile_soup is None and result_soup is None and not performances:
            return None

        identity = (
            self._parse_horse_identity(profile_soup)
            if profile_soup is not None
            else _HorseIdentity()
        )
        if result_soup is not None:
            identity = identity.fill_missing(self._parse_horse_identity(result_soup))

        if identity.horse_name is None and identity.total_races is None and not performances:
            return None

        pedigree = self._resolve_pedigree(
            horse_id,
            identity,
            profile_contributed=_profile_has_pedigree(identity),
        )
        return Horse(
            horse_id=horse_id,
            horse_name=identity.horse_name or "不明",
            english_name=identity.english_name,
            sex=identity.sex or "不明",
            birth_date=identity.birth_date,
            birth_year=identity.birth_year,
            coat_color=identity.coat_color,
            sire_name=pedigree.sire.name if pedigree.sire else None,
            sire_id=pedigree.sire.horse_id if pedigree.sire else None,
            dam_name=pedigree.dam.name if pedigree.dam else None,
            dam_id=pedigree.dam.horse_id if pedigree.dam else None,
            damsire_name=pedigree.damsire.name if pedigree.damsire else None,
            damsire_id=pedigree.damsire.horse_id if pedigree.damsire else None,
            breeder_name=identity.breeder_name,
            breeder_location=identity.breeder_location,
            owner_name=identity.owner_name,
            trainer_name=identity.trainer_name,
            training_center=identity.training_center,
            total_races=identity.total_races,
            total_wins=identity.total_wins,
            total_earnings=identity.total_earnings,
            performances=performances,
            runs_fetched=public.runs_fetched,
            login_required_for_more=public.login_required_for_more,
            source=public.source,
            fetched_at=fetched,
            warning=warning,
            pedigree=pedigree,
        )

    def get_pedigree(self, horse_id: str) -> Pedigree:
        """Pedigree from ``/horse/ped/{horse_id}/`` only.

        The race-horses payload does not open the profile page. A miss stays
        null and sets ``warning``. Names are not taken from other tables.
        """
        return self._resolve_pedigree(horse_id, _HorseIdentity(), profile_contributed=False)

    def _resolve_pedigree(
        self,
        horse_id: str,
        identity: _HorseIdentity,
        *,
        profile_contributed: bool,
    ) -> Pedigree:
        """Fill blanks from the ped page. Names already found are kept."""
        ped_attempted = False
        ped_table = "skipped"
        ped_contributed = False
        if not _pedigree_satisfied(identity):
            ped_attempted = True
            url = f"{self.DB_URL}/horse/ped/{horse_id}/"
            try:
                soup = self._fetch_horse_page(url, referer=f"{self.DB_URL}/horse/{horse_id}/")
            except Exception as e:
                logger.error("Failed to fetch pedigree for %s: %s", horse_id, e)
                ped_table = _pedigree_failure(e)
            else:
                ped_table, ped_contributed = _merge_ped_soup(soup, identity)
        return _assemble_pedigree(
            identity,
            profile_contributed=profile_contributed,
            ped_contributed=ped_contributed,
            ped_attempted=ped_attempted,
            ped_table=ped_table,
        )

    def get_horse_performances(
        self,
        horse_id: str,
        limit: int = DEFAULT_RECENT_RUNS,
        *,
        fetched_at: datetime | None = None,
    ) -> PublicHorseRuns:
        """Public past runs from ``/horse/result/{horse_id}/``, capped at ``limit``.

        The default request is 9. Fewer public runs set ``warning`` and leave
        ``login_required_for_more`` as the page indicated. No netkeiba login is
        attempted. Rows are not invented.
        """
        fetched = fetched_at or datetime.now()
        public, _html = self._load_public_runs(
            horse_id,
            referer=f"{self.DB_URL}/horse/{horse_id}/",
            fetched_at=fetched,
            target=limit,
            limit=limit,
        )
        return public

    def _load_public_runs(
        self,
        horse_id: str,
        *,
        referer: str,
        fetched_at: datetime,
        target: int,
        limit: int | None,
    ) -> tuple[PublicHorseRuns, str | None]:
        """HTML, then JSON in that page, then a same-site URL, then headless.

        A 403, captcha, or login wall stops the chain. Runs already visible
        stay. The same-site step uses only a URL the page itself calls.
        """
        result_url = f"{self.DB_URL}/horse/result/{horse_id}/"
        fallback = PageFallback(
            self.http_client,
            site="netkeiba",
            headless_render=self._headless_render,
            url_finder=same_site_horse_result_urls,
        )
        loaded = fallback.load(
            url=result_url,
            params=None,
            headers={**self.BROWSER_HEADERS, "Referer": referer},
            encoding=self.ENCODING,
            fetched_at=fetched_at,
            should_fallback=lambda html: self._horse_result_needs_fallback(
                html, result_url, target
            ),
            still_incomplete=lambda pages: self._horse_runs_still_short(pages, target),
        )
        if loaded.status == "blocked" and not loaded.pages:
            logger.warning("Horse result blocked for %s: %s", horse_id, loaded.warning)
        elif loaded.status == "failed":
            logger.error("Failed to fetch horse performances for %s", horse_id)
        return self._public_runs_from_fetch(loaded, target, limit, fetched_at)

    def _horse_result_needs_fallback(self, html: str, page_url: str, target: int) -> bool:
        """Network fallback only when the public HTML is short and offers more."""
        if looks_like_login_wall(html) or _horse_captcha_wall(html):
            return False
        tagged, login, _hard = self._tagged_from_html_document(
            html, row_source="netkeiba_html", json_source="netkeiba_js"
        )
        if login is True or len(tagged) >= target:
            return False
        return _horse_page_offers_network_fallback(html, page_url)

    def _horse_runs_still_short(self, pages: list[FetchedBody], target: int) -> bool:
        tagged, login, _hard = self._tagged_runs_from_pages(pages)
        if login is True:
            return False
        return len(tagged) < target

    def _public_runs_from_fetch(
        self,
        loaded: FallbackFetch,
        target: int,
        limit: int | None,
        fetched_at: datetime,
    ) -> tuple[PublicHorseRuns, str | None]:
        extra = _horse_chain_extra(loaded)
        html = loaded.pages[0].body if loaded.pages else None
        if html is not None and not html.lstrip().startswith("<"):
            html = None
        if not loaded.pages:
            login = True if extra == HORSE_RESULT_LOGIN else None
            warning = _compose_horse_run_warning(available=0, target=target, hard=None, extra=extra)
            return (
                PublicHorseRuns([], 0, login, None, fetched_at, warning),
                None,
            )
        tagged, login, hard = self._tagged_runs_from_pages(loaded.pages)
        if extra == HORSE_RESULT_LOGIN:
            login = True
        available = len(tagged)
        if limit is not None:
            tagged = tagged[:limit]
        warning = _compose_horse_run_warning(
            available=available, target=target, hard=hard, extra=extra
        )
        source = _runs_source([row_source for _run, row_source in tagged])
        return (
            PublicHorseRuns(
                performances=[run for run, _row_source in tagged],
                runs_fetched=len(tagged),
                login_required_for_more=login,
                source=source,
                fetched_at=fetched_at,
                warning=warning,
            ),
            html,
        )

    def _tagged_runs_from_pages(
        self, pages: list[FetchedBody]
    ) -> tuple[list[tuple[HorsePerformance, str]], bool | None, str | None]:
        tagged: list[tuple[HorsePerformance, str]] = []
        login: bool | None = None
        hard: str | None = None
        for index, page in enumerate(pages):
            page_tagged, page_login, page_hard = self._tagged_from_fetched(page)
            if index == 0:
                hard = page_hard
            if page_tagged:
                tagged = _merge_tagged(tagged, page_tagged)
                hard = None
            login = _merge_login(login, page_login)
        return tagged, login, hard

    def _tagged_from_fetched(
        self, page: FetchedBody
    ) -> tuple[list[tuple[HorsePerformance, str]], bool | None, str | None]:
        source = page.source if page.source in _SOURCE_ORDER else "netkeiba_html"
        text = page.body.lstrip()
        if source == "headless" or text.startswith("<"):
            if source == "netkeiba_html":
                return self._tagged_from_html_document(
                    page.body, row_source="netkeiba_html", json_source="netkeiba_js"
                )
            row_source = "headless" if source == "headless" else "netkeiba_js"
            return self._tagged_from_html_document(
                page.body, row_source=row_source, json_source=row_source
            )
        extra, login = _tagged_from_json(page.body, "netkeiba_js")
        return extra, login, None

    def _tagged_from_html_document(
        self, html: str, *, row_source: str, json_source: str
    ) -> tuple[list[tuple[HorsePerformance, str]], bool | None, str | None]:
        if _horse_captcha_wall(html):
            return [], None, HORSE_RESULT_CAPTCHA
        soup = BeautifulSoup(html, "lxml")
        runs, hard = self._parse_horse_performances(soup)
        tagged = [(run, row_source) for run in runs]
        login = _login_required_from_html(soup)
        for payload in embedded_json_payloads(html):
            extra, extra_login = _tagged_from_json(payload, json_source)
            tagged = _merge_tagged(tagged, extra)
            login = _merge_login(login, extra_login)
        if tagged:
            hard = None
        return tagged, login, hard

    def _fetch_horse_page(self, url: str, *, referer: str) -> BeautifulSoup:
        """Fetch a db.netkeiba horse page with the odds client's browser UA."""
        headers = {**self.BROWSER_HEADERS, "Referer": referer}
        return self.fetch_page(url, headers=headers)

    def get_track_condition(self, venue_code: str) -> CourseCondition | None:
        """Get current track condition for a venue.

        Args:
            venue_code: Venue code (01-10)

        Returns:
            CourseCondition or None
        """
        try:
            soup = self.fetch_page(f"{self.BASE_URL}/top/")

            venue_name = self.VENUE_CODES.get(venue_code, "")
            condition_section = soup.find(
                string=re.compile(rf"{venue_name}.*馬場|馬場.*{venue_name}")
            )

            if condition_section:
                return self._parse_track_condition(condition_section, venue_name)

            return None

        except Exception as e:
            logger.error(f"Failed to fetch track condition for {venue_code}: {e}")
            return None

    def _extract_race_id_from_url(self, url: str) -> str | None:
        """Extract race ID from URL."""
        match = re.search(r"race_id=(\d+)", url)
        if match:
            return match.group(1)

        match = re.search(r"/race/(\d+)", url)
        if match:
            return match.group(1)

        return None

    def _parse_race_link(self, link: Tag, race_id: str) -> Race | None:
        """Parse race from link element."""
        try:
            text = self.clean_text(link.get_text())

            race_number = self._extract_race_number(race_id)
            race_date = self._extract_date_from_race_id(race_id)
            venue_code = self._extract_venue_code_from_race_id(race_id)
            venue = self.VENUE_CODES.get(venue_code, "不明")

            race_name = self._extract_race_name(text) or f"{race_number}R"
            distance, track_type = self._extract_distance_info(text)

            return Race(
                race_id=race_id,
                race_name=race_name,
                race_number=race_number,
                race_date=race_date or date.today(),
                venue=venue,
                venue_code=venue_code,
                distance=distance or 0,
                track_type=track_type or "不明",
            )

        except Exception as e:
            logger.warning(f"Failed to parse race link: {e}")
            return None

    def _parse_race_table(self, table: Tag, default_date: date) -> list[Race]:
        """Parse race table for race information."""
        races = []

        rows = table.find_all("tr")
        for row in rows:
            link = row.find("a", href=re.compile(r"race_id="))
            if link:
                href = link.get("href", "")
                race_id = self._extract_race_id_from_url(href)
                if race_id:
                    race = self._parse_race_link(link, race_id)
                    if race:
                        races.append(race)

        return races

    def _parse_race_list_div(self, div: Tag, default_date: date) -> list[Race]:
        """Parse race list div for race information."""
        races = []

        links = div.find_all("a", href=re.compile(r"race_id=|/race/\d+"))
        for link in links:
            href = link.get("href", "")
            race_id = self._extract_race_id_from_url(href)
            if race_id:
                race = self._parse_race_link(link, race_id)
                if race:
                    races.append(race)

        return races

    def _parse_race_info(self, soup: BeautifulSoup, race_id: str) -> Race | None:
        """Parse race information from race page."""
        try:
            race_name_elem = soup.find(class_=re.compile(r"RaceName|race_name"))
            race_name = (
                self.clean_text(race_name_elem.get_text()) if race_name_elem else f"Race {race_id}"
            )

            race_number = self._extract_race_number(race_id)
            race_date = self._extract_date_from_race_id(race_id) or date.today()
            venue_code, venue, race_data_text = self._confirmed_meeting(soup, race_id)
            round_number, day_number = self._meeting_numbers(soup)
            if venue == "不明":
                distance, track_type = None, None
                track_condition = None
                weather = None
                post_time = None
            else:
                distance, track_type = self._extract_distance_info(race_data_text)
                track_condition = None
                going_match = re.search(r"馬場[:：]\s*(\S+)", race_data_text)
                if going_match:
                    track_condition = _parse_going(going_match.group(1))
                weather = None
                for w in ["晴", "曇", "雨", "小雨", "雪"]:
                    if w in race_data_text:
                        weather = w
                        break
                post_time = parse_post_time(race_data_text)

            return Race(
                race_id=race_id,
                race_name=race_name,
                race_number=race_number,
                race_date=race_date,
                venue=venue,
                venue_code=venue_code,
                round_number=round_number,
                day_number=day_number,
                distance=distance or 0,
                track_type=track_type or "不明",
                track_condition=track_condition,
                weather=weather,
                post_time=post_time,
                post_time_source="netkeiba_html" if post_time else None,
                post_time_fetched_at=tokyo_now() if post_time else None,
            )

        except Exception as e:
            logger.warning(f"Failed to parse race info: {e}")
            return None

    def _meeting_numbers(self, soup: BeautifulSoup) -> tuple[int | None, int | None]:
        """回 and 日目 printed in RaceData02. Absent text stays null."""
        data02 = soup.select_one(".RaceData02")
        if not isinstance(data02, Tag):
            return None, None
        text = self.clean_text(data02.get_text(" ", strip=True))
        round_match = re.search(r"(\d+)\s*回", text)
        day_match = re.search(r"(\d+)\s*日目", text)
        round_number = int(round_match.group(1)) if round_match else None
        day_number = int(day_match.group(1)) if day_match else None
        return round_number, day_number

    def _confirmed_meeting(self, soup: BeautifulSoup, race_id: str) -> tuple[str | None, str, str]:
        """Return venue code, name, and RaceData01 text when the page is that meeting.

        The name is copied only from a ``RaceData02`` span. Nav chrome and a
        403 body are ignored. A netkeiba id's day field is not a venue code:
        day 2 is ``02``, which is 函館 only when the header actually says so.
        """
        page_venue = self._meeting_header_venue(soup)
        requested_code, requested_name = self._venue_requested_by_race_id(race_id)
        if page_venue is None:
            return None, "不明", ""
        if requested_name is not None and page_venue != requested_name:
            return None, "不明", ""
        code = requested_code
        if code is None:
            code = next(
                (venue_code for venue_code, name in self.VENUE_CODES.items() if name == page_venue),
                None,
            )
        data01 = soup.select_one(".RaceData01")
        text = self.clean_text(data01.get_text()) if isinstance(data01, Tag) else ""
        return code, page_venue, text

    def _meeting_header_venue(self, soup: BeautifulSoup) -> str | None:
        """Venue printed in the meeting header. One name, or none."""
        data02 = soup.select_one(".RaceData02")
        if not isinstance(data02, Tag):
            return None
        venues = set(self.VENUE_CODES.values())
        found: list[str] = []
        for span in data02.find_all("span"):
            name = self.clean_text(span.get_text())
            if name in venues and name not in found:
                found.append(name)
        if len(found) == 1:
            return found[0]
        return None

    def _venue_requested_by_race_id(self, race_id: str) -> tuple[str | None, str | None]:
        """Venue of a netkeiba id (year+venue+kai+day+race) or a project id.

        Netkeiba is used when kai is 1-6 and the day is 1-12. The day digits
        are not read as a venue code.
        """
        if len(race_id) < 12 or not race_id[:12].isdigit():
            return None, None
        body = race_id[:12]
        netkeiba_code = body[4:6]
        kai = int(body[6:8])
        day_number = int(body[8:10])
        if netkeiba_code in self.VENUE_CODES and 1 <= kai <= 6 and 1 <= day_number <= 12:
            return netkeiba_code, self.VENUE_CODES[netkeiba_code]
        try:
            date(int(body[:4]), int(body[4:6]), int(body[6:8]))
        except ValueError:
            return None, None
        project_code = body[8:10]
        if project_code in self.VENUE_CODES:
            return project_code, self.VENUE_CODES[project_code]
        return None, None

    def _find_shutuba_table(self, soup: BeautifulSoup) -> Tag | None:
        """Starter table. A results table is not the card."""
        table = soup.find("table", class_=re.compile(r"Shutuba|shutuba|race_table"))
        if not isinstance(table, Tag):
            found = soup.find("table", id=re.compile(r"shutuba"))
            table = found if isinstance(found, Tag) else None
        return table

    def _shutuba_needs_fallback(self, html: str) -> bool:
        """True when the starter table is there but status was not on it."""
        soup = BeautifulSoup(html, "lxml")
        if self._find_shutuba_table(soup) is None:
            return False
        entries = self._parse_race_entries(soup, source="netkeiba_html", fetched_at=datetime.min)
        if not entries:
            return True
        return any(entry.status is None for entry in entries)

    def _shutuba_pages_incomplete(self, pages: list[FetchedBody], race_id: str) -> bool:
        card = self._card_from_shutuba_pages(pages, race_id)
        if card is None or not card.entries:
            return bool(
                card is None or self._find_shutuba_table(BeautifulSoup(pages[0].body, "lxml"))
            )
        return any(entry.status is None for entry in card.entries)

    def _card_from_shutuba_pages(self, pages: list[FetchedBody], race_id: str) -> RaceCard | None:
        """Merge the shutuba table with later JSON. Missing status stays null."""
        card: RaceCard | None = None
        for page in pages:
            source = as_page_source(page.source)
            if not page.body.lstrip().startswith(("{", "[")):
                soup = BeautifulSoup(page.body, "lxml")
                race = self._parse_race_info(soup, race_id)
                entries = self._parse_race_entries(soup, source=source, fetched_at=page.fetched_at)
                if race is not None and card is None:
                    card = RaceCard(race=race, entries=entries)
                elif card is not None and entries:
                    card = card.model_copy(
                        update={
                            "entries": apply_records(
                                card.entries,
                                records_from_entries(entries),
                                source=page.source,
                                fetched_at=page.fetched_at,
                            )
                        }
                    )
            records = _page_records(page.body)
            if card is not None and records:
                card = card.model_copy(
                    update={
                        "entries": apply_records(
                            card.entries,
                            records,
                            source=page.source,
                            fetched_at=page.fetched_at,
                        )
                    }
                )
        return card

    def _shutuba_warning(
        self, card: RaceCard, chain_warning: str | None, status: str
    ) -> str | None:
        """A printed status for every starter drops the fallback warning."""
        positions = post_position_warning(card.entries)
        if card.entries and all(entry.status is not None for entry in card.entries):
            return positions
        blocked = None
        if status == "blocked":
            blocked = (
                NETKEIBA_SHUTUBA_FORBIDDEN
                if chain_warning and "403" in chain_warning
                else NETKEIBA_SHUTUBA_LOGIN
            )
        headless = HEADLESS_UNAVAILABLE if chain_warning == HEADLESS_UNAVAILABLE else None
        if not card.entries and blocked is None and headless is None:
            return RACE_CARD_NOT_FOUND
        missing = SCRATCH_STATUS_MISSING if card.entries else None
        absent = RACE_CARD_NOT_FOUND if not card.entries and blocked is None else None
        return join_warnings(blocked, headless, missing, absent, positions)

    def _parse_race_entries(
        self,
        soup: BeautifulSoup,
        *,
        source: str = "netkeiba_html",
        fetched_at: datetime | None = None,
    ) -> list[RaceEntry]:
        """Parse race entries from shutuba page."""
        entries = []
        fetched = fetched_at or tokyo_now()
        page_source = as_page_source(source)

        table = self._find_shutuba_table(soup)
        if not table:
            return entries

        rows = table.find_all("tr")
        for row in rows:
            if not isinstance(row, Tag):
                continue
            cols = row.find_all(["td", "th"])
            if len(cols) < 2:
                continue
            if len(cols) < 4 and row.find("a", href=re.compile(r"horse/")) is None:
                continue

            try:
                entry = self._parse_entry_row(row, cols, source=page_source, fetched_at=fetched)
                if entry:
                    entries.append(entry)
            except Exception as e:
                logger.warning(f"Failed to parse entry row: {e}")

        return entries

    def _td_by_class(self, row: Tag, pattern: re.Pattern[str]) -> Tag | None:
        """A cell whose class token is ``Waku``, ``Waku1`` … ``Waku8``, or ``Umaban`` / ``Umaban1``."""
        for cell in row.find_all("td"):
            if not isinstance(cell, Tag):
                continue
            classes = cell.get("class") or []
            if isinstance(classes, str):
                classes = classes.split()
            if any(pattern.fullmatch(str(token)) for token in classes):
                return cell
        return None

    def _bounded_number(self, text: str, low: int, high: int) -> int | None:
        """A cell that is only an integer in range. ``取消`` and blanks stay null."""
        cleaned = self.clean_text(text)
        if not cleaned.isdigit():
            return None
        number = int(cleaned)
        if low <= number <= high:
            return number
        return None

    def _entry_identity(
        self, row: Tag, cols: list[Tag]
    ) -> tuple[int | None, int | None, Tag | None]:
        """Frame, number, and the horse cell.

        Before 枠順 the frame and number cells are blank. The horse stays,
        and those fields stay null. A number is not filled in from the row order.
        """
        waku = self._td_by_class(row, _WAKU_CLASS)
        umaban = self._td_by_class(row, _UMABAN_CLASS)
        info = row.select_one("td.HorseInfo")
        if isinstance(info, Tag) or waku is not None or umaban is not None:
            if not isinstance(info, Tag):
                link = row.find("a", href=re.compile(r"horse/\d+"))
                parent = link.find_parent("td") if isinstance(link, Tag) else None
                info = parent if isinstance(parent, Tag) else None
            if isinstance(info, Tag):
                bracket = self._bounded_number(
                    waku.get_text() if isinstance(waku, Tag) else "", 1, 8
                )
                number = self._bounded_number(
                    umaban.get_text() if isinstance(umaban, Tag) else "", 1, 18
                )
                return bracket, number, info
        bracket = self._bounded_number(cols[0].get_text(), 1, 8) if cols else None
        number = self._bounded_number(cols[1].get_text(), 1, 18) if len(cols) > 1 else None
        if bracket is not None and number is not None:
            horse_cell = cols[3] if len(cols) > 3 else cols[2]
            return bracket, number, horse_cell
        link = row.find("a", href=re.compile(r"horse/\d+"))
        if isinstance(link, Tag):
            parent = link.find_parent(["td", "th"])
            cell = parent if isinstance(parent, Tag) else link
            return bracket, number, cell
        return None, None, None

    def _parse_entry_row(
        self,
        row: Tag,
        cols: list[Tag],
        *,
        source: str,
        fetched_at: datetime,
    ) -> RaceEntry | None:
        """Parse a single entry row."""
        try:
            bracket_number, horse_number, horse_cell = self._entry_identity(row, cols)
            if horse_cell is None:
                return None
            horse_link = horse_cell.find("a", href=re.compile(r"horse/"))
            if horse_link is None:
                horse_link = horse_cell.find("a")
            horse_name = self.clean_text(
                horse_link.get_text() if isinstance(horse_link, Tag) else horse_cell.get_text()
            )
            if not horse_name or horse_name in {"馬名", "枠", "馬番"}:
                return None

            horse_id = None
            if horse_link:
                href = horse_link.get("href", "")
                match = re.search(r"horse/(\d+)", href)
                if match:
                    horse_id = match.group(1)

            sex = None
            age = None
            if len(cols) > 4:
                sex_age_text = self.clean_text(cols[4].get_text())
                sex_match = re.match(r"([牡牝セ騸])", sex_age_text)
                if sex_match:
                    sex = sex_match.group(1)
                age_match = re.search(r"(\d+)", sex_age_text)
                if age_match:
                    age = int(age_match.group(1))

            weight = None
            if len(cols) > 5:
                weight = self.extract_float(cols[5].get_text())

            jockey_name = None
            jockey_id = None
            if len(cols) > 6:
                jockey_cell = cols[6]
                jockey_link = jockey_cell.find("a")
                jockey_name = self.clean_text(jockey_cell.get_text())
                if jockey_link:
                    href = jockey_link.get("href", "")
                    match = re.search(r"jockey/(\d+)", href)
                    if match:
                        jockey_id = match.group(1)

            trainer_name = None
            trainer_id = None
            if len(cols) > 7:
                trainer_cell = cols[7]
                trainer_link = trainer_cell.find("a")
                trainer_name = self.clean_text(trainer_cell.get_text())
                if trainer_link:
                    href = trainer_link.get("href", "")
                    match = re.search(r"trainer/(\d+)", href)
                    if match:
                        trainer_id = match.group(1)

            printed = row_status(row)
            status = printed[0] if printed is not None else "entered"
            status_label = printed[1] if printed is not None else None
            return RaceEntry(
                bracket_number=bracket_number,
                horse_number=horse_number,
                horse_name=horse_name,
                horse_id=horse_id,
                sex=sex,
                age=age,
                weight=weight,
                jockey_name=jockey_name,
                jockey_id=jockey_id,
                trainer_name=trainer_name,
                trainer_id=trainer_id,
                status=status,
                status_label=status_label,
                source=as_page_source(source),
                fetched_at=fetched_at,
            )

        except Exception as e:
            logger.warning(f"Failed to parse entry: {e}")
            return None

    def _parse_race_results(self, soup: BeautifulSoup) -> list[RaceResult]:
        """Parse race results from result page."""
        results = []

        table = soup.find("table", class_=re.compile(r"Result|result|race_table"))
        if not table:
            return results

        rows = table.find_all("tr")
        for row in rows:
            cols = row.find_all(["td"])
            if len(cols) < 4:
                continue

            try:
                result = self._parse_result_row(cols)
                if result:
                    results.append(result)
            except Exception as e:
                logger.warning(f"Failed to parse result row: {e}")

        return results

    def _parse_result_row(self, cols: list[Tag]) -> RaceResult | None:
        """Parse a single result row."""
        try:
            rank_text = self.clean_text(cols[0].get_text())
            rank = self.extract_number(rank_text)

            bracket_text = self.clean_text(cols[1].get_text())
            bracket_number = self.extract_number(bracket_text)
            if not bracket_number:
                return None

            horse_number_text = self.clean_text(cols[2].get_text())
            horse_number = self.extract_number(horse_number_text)
            if not horse_number:
                return None

            horse_cell = cols[3]
            horse_link = horse_cell.find("a")
            horse_name = self.clean_text(horse_cell.get_text())

            horse_id = None
            if horse_link:
                href = horse_link.get("href", "")
                match = re.search(r"horse/(\d+)", href)
                if match:
                    horse_id = match.group(1)

            finish_time = None
            if len(cols) > 7:
                finish_time = self.clean_text(cols[7].get_text())

            margin = None
            if len(cols) > 8:
                margin = self.clean_text(cols[8].get_text())

            passing_order = None
            if len(cols) > 10:
                passing_order = self.clean_text(cols[10].get_text())

            last_3f = None
            if len(cols) > 11:
                last_3f = self.extract_float(cols[11].get_text())

            jockey_name = None
            if len(cols) > 6:
                jockey_name = self.clean_text(cols[6].get_text())

            odds = None
            popularity = None
            if len(cols) > 12:
                odds = self.extract_float(cols[12].get_text())
            if len(cols) > 13:
                popularity = self.extract_number(cols[13].get_text())

            return RaceResult(
                rank=rank,
                bracket_number=bracket_number,
                horse_number=horse_number,
                horse_name=horse_name,
                horse_id=horse_id,
                finish_time=finish_time,
                margin=margin,
                passing_order=passing_order,
                last_3f=last_3f,
                jockey_name=jockey_name,
                odds=odds,
                popularity=popularity,
            )

        except Exception as e:
            logger.warning(f"Failed to parse result: {e}")
            return None

    def _parse_horse_identity(self, soup: BeautifulSoup) -> _HorseIdentity:
        """Read name, profile, and 通算成績. Does not count result rows."""
        identity = _HorseIdentity(
            horse_name=self._horse_name(soup),
            english_name=self._english_name(soup),
        )
        identity.sex, identity.coat_color = self._sex_and_coat(soup)
        profile, ancestors = self._profile_table(soup)
        table_sex = _normalize_sex(profile.get("性別", ""))
        if table_sex:
            identity.sex = table_sex
        birth = parse_japanese_date(profile.get("生年月日", ""))
        if birth:
            identity.birth_date = birth
            identity.birth_year = birth.year
        identity.trainer_name, identity.training_center = _parse_trainer(profile.get("調教師", ""))
        identity.owner_name = _optional_text(profile.get("馬主", ""))
        identity.breeder_name = _optional_text(profile.get("生産者", ""))
        identity.breeder_location = _optional_text(profile.get("産地", ""))
        identity.sire_name, identity.sire_id = ancestors.get("父", (None, None))
        identity.dam_name, identity.dam_id = ancestors.get("母", (None, None))
        identity.damsire_name, identity.damsire_id = ancestors.get("母父", (None, None))
        self._fill_blood(soup, identity)
        identity.total_races, identity.total_wins = _parse_career(profile.get("通算成績", ""))
        central = _parse_earnings_man(profile.get("獲得賞金(中央)", ""))
        local = _parse_earnings_man(profile.get("獲得賞金(地方)", ""))
        if central is None and local is None:
            identity.total_earnings = None
        elif central is None:
            identity.total_earnings = local
        elif local is None:
            identity.total_earnings = central
        else:
            identity.total_earnings = central + local
        return identity

    def _horse_name(self, soup: BeautifulSoup) -> str | None:
        for node in soup.select(".horse_title h1"):
            name = _optional_text(node.get_text())
            if name:
                return name
        legacy = soup.find(class_=re.compile(r"horse_name|HorseName"))
        if isinstance(legacy, Tag):
            name = _optional_text(legacy.get_text())
            if name:
                return name
        for node in soup.find_all("h1"):
            name = _optional_text(node.get_text())
            if name:
                return name
        return None

    def _english_name(self, soup: BeautifulSoup) -> str | None:
        node = soup.select_one(".horse_title .eng_name")
        if node is None:
            return None
        return _optional_text(node.get_text())

    def _sex_and_coat(self, soup: BeautifulSoup) -> tuple[str | None, str | None]:
        node = soup.select_one(".horse_title .txt_01")
        compact = _compact(node.get_text()) if node else ""
        coat = next((color for color in _COAT_COLORS if color in compact), None)
        return _normalize_sex(compact), coat

    def _profile_table(
        self, soup: BeautifulSoup
    ) -> tuple[dict[str, str], dict[str, tuple[str | None, str | None]]]:
        table = soup.find("table", class_=re.compile(r"db_prof_table|profile"))
        data: dict[str, str] = {}
        ancestors: dict[str, tuple[str | None, str | None]] = {}
        if not isinstance(table, Tag):
            return data, ancestors
        for row in table.find_all("tr"):
            header = row.find("th")
            value = row.find("td")
            if isinstance(header, Tag) and isinstance(value, Tag):
                label = _profile_label(header.get_text())
                data[label] = value.get_text()
                if label in {"父", "母", "母父"}:
                    ancestors[label] = _ancestor_from_profile_cell(value)
        return data, ancestors

    def _fill_blood(self, soup: BeautifulSoup, identity: _HorseIdentity) -> None:
        table = soup.find("table", class_=lambda value: bool(value) and "blood_table" in value)
        if isinstance(table, Tag):
            status, sire, dam, damsire = _read_blood_table(table)
            if status == "ok":
                _apply_ancestors(identity, sire, dam, damsire)
            return
        blood = soup.find(
            "table",
            class_=lambda value: bool(value) and "blood" in value and "blood_table" not in value,
        )
        if not isinstance(blood, Tag):
            return
        ancestors: list[tuple[str | None, str | None]] = []
        for anchor in blood.find_all("a"):
            if not isinstance(anchor, Tag):
                continue
            href = str(anchor.get("href") or "")
            horse_id = _horse_id_from_href(href) if href else None
            if href and horse_id is None:
                continue
            name = _optional_text(anchor.get_text())
            if name:
                ancestors.append((name, horse_id))
        # Two links in one cell are sire then dam. A third link is not damsire.
        if len(ancestors) >= 1:
            _apply_ancestors(identity, ancestors[0], (None, None), (None, None))
        if len(ancestors) >= 2:
            _apply_ancestors(identity, (None, None), ancestors[1], (None, None))

    def _parse_horse_performances(
        self, soup: BeautifulSoup, limit: int | None = None
    ) -> tuple[list[HorsePerformance], str | None]:
        """Parse ``/horse/result/{id}/`` by header name, not column index.

        The live table inserts 水分量 before 馬場 and pace/index columns before 上り.
        Fixed indexes read those cells as going, time, and last 3F.
        """
        table = self._find_result_table(soup)
        if table is None:
            return [], HORSE_RESULT_TABLE_NOT_FOUND
        columns = self._result_columns(table)
        if "date" not in columns or "rank" not in columns:
            return [], HORSE_RESULT_TABLE_MALFORMED
        performances: list[HorsePerformance] = []
        for row in table.find_all("tr"):
            cols = [cell for cell in row.find_all("td", recursive=False) if isinstance(cell, Tag)]
            if not cols:
                continue
            try:
                perf = self._parse_performance_row(cols, columns)
            except Exception as e:
                logger.warning("Failed to parse performance row: %s", e)
                continue
            if perf is not None:
                performances.append(perf)
        if not performances:
            return [], HORSE_RESULT_EMPTY
        if limit is not None:
            performances = performances[:limit]
        return performances, None

    def _find_result_table(self, soup: BeautifulSoup) -> Tag | None:
        table = soup.find("table", class_="db_h_race_results")
        if isinstance(table, Tag):
            return table
        fallback = soup.find("table", class_=re.compile(r"nk_tb_common|db_h_race"))
        if isinstance(fallback, Tag):
            return fallback
        return None

    def _result_columns(self, table: Tag) -> dict[str, int]:
        for row in table.find_all("tr"):
            cells = [
                cell
                for cell in row.find_all(["th", "td"], recursive=False)
                if isinstance(cell, Tag)
            ]
            labels = [_header_label(cell.get_text()) for cell in cells]
            if "日付" not in labels or "着順" not in labels:
                continue
            columns: dict[str, int] = {}
            for index, label in enumerate(labels):
                field = _RESULT_HEADERS.get(label)
                if field and field not in columns:
                    columns[field] = index
            return columns
        return {}

    def _parse_performance_row(
        self, cols: list[Tag], columns: dict[str, int]
    ) -> HorsePerformance | None:
        """Parse one result row. Unreadable cells stay null."""
        date_cell = _cell(cols, columns, "date")
        if date_cell is None:
            return None
        race_date = parse_japanese_date(_clean(date_cell.get_text()))
        if race_date is None:
            return None

        distance, track_type = _parse_distance_cell(_cell_text(cols, columns, "distance"))
        horse_weight, horse_weight_diff = _parse_horse_weight(
            _cell_text(cols, columns, "horse_weight")
        )
        return HorsePerformance(
            race_date=race_date,
            race_id=_race_id_from_cell(_cell(cols, columns, "race_name")),
            race_name=_optional_text(_cell_text(cols, columns, "race_name")) or "",
            venue=_optional_text(_cell_text(cols, columns, "venue")) or "",
            distance=distance,
            track_type=track_type,
            track_condition=_parse_going(_cell_text(cols, columns, "track_condition")),
            weather=_optional_text(_cell_text(cols, columns, "weather")),
            entry_count=_optional_int(_cell_text(cols, columns, "entry_count")),
            horse_number=_optional_int(_cell_text(cols, columns, "horse_number")),
            rank=_optional_int(_cell_text(cols, columns, "rank")),
            odds=_optional_float(_cell_text(cols, columns, "odds")),
            popularity=_optional_int(_cell_text(cols, columns, "popularity")),
            jockey_name=_optional_text(_cell_text(cols, columns, "jockey")),
            weight=_parse_impost(_cell_text(cols, columns, "weight")),
            horse_weight=horse_weight,
            horse_weight_diff=horse_weight_diff,
            finish_time=_parse_finish_time(_cell_text(cols, columns, "finish_time")),
            margin=_optional_text(_cell_text(cols, columns, "margin")),
            passing_order=_optional_text(_cell_text(cols, columns, "passing_order")),
            last_3f=_optional_float(_cell_text(cols, columns, "last_3f")),
            prize_money=_optional_float(_cell_text(cols, columns, "prize_money")),
        )

    def _parse_track_condition(self, element: Tag, venue: str) -> CourseCondition | None:
        """Parse track condition from element."""
        text = self.clean_text(str(element))

        turf_condition = None
        dirt_condition = None

        for condition in ["良", "稍重", "重", "不良"]:
            if f"芝{condition}" in text:
                turf_condition = condition
            if f"ダート{condition}" in text or f"ダ{condition}" in text:
                dirt_condition = condition

        return CourseCondition(
            venue=venue,
            condition_date=date.today(),
            turf_condition=turf_condition,
            dirt_condition=dirt_condition,
        )

    def _extract_race_number(self, race_id: str) -> int:
        """Extract race number from race ID."""
        if len(race_id) >= 12:
            try:
                return int(race_id[10:12])
            except ValueError:
                pass
        return 1

    def _extract_date_from_race_id(self, race_id: str) -> date | None:
        """Extract date from race ID."""
        if len(race_id) >= 8:
            try:
                year = int(race_id[:4])
                month = int(race_id[4:6])
                day = int(race_id[6:8])
                return date(year, month, day)
            except ValueError:
                pass
        return None

    def _extract_venue_code_from_race_id(self, race_id: str) -> str:
        """Extract venue code from race ID."""
        if len(race_id) >= 10:
            return race_id[8:10]
        return "00"

    def _resolve_venue(self, link: Tag, race_id: str) -> tuple[str, str]:
        """Resolve venue code and name from link text or race ID.

        Netkeiba race IDs are YYYY + venue + kai + day + race.
        IDs generated in this project are YYYYMMDD + venue + race.
        """
        text = self.clean_text(link.get_text())
        for code, name in self.VENUE_CODES.items():
            if name in text:
                return code, name

        if len(race_id) >= 12 and race_id.isdigit():
            netkeiba_venue = race_id[4:6]
            kai = int(race_id[6:8])
            day_number = int(race_id[8:10])
            if netkeiba_venue in self.VENUE_CODES and 1 <= kai <= 6 and 1 <= day_number <= 12:
                return netkeiba_venue, self.VENUE_CODES[netkeiba_venue]

            project_venue = race_id[8:10]
            if project_venue in self.VENUE_CODES:
                return project_venue, self.VENUE_CODES[project_venue]

        code = self._extract_venue_code_from_race_id(race_id)
        return code, self.VENUE_CODES.get(code, "不明")

    def _extract_race_name(self, text: str) -> str | None:
        """Extract race name from text."""
        text = re.sub(r"^\d+R\s*", "", text)
        text = re.sub(r"\s*(芝|ダート?)\s*\d+m.*$", "", text)
        return text.strip() if text.strip() else None

    def _extract_distance_info(self, text: str) -> tuple[int | None, str | None]:
        """Extract distance and track type from text."""
        distance = None
        track_type = None

        distance_match = re.search(r"(\d{3,4})\s*m", text)
        if distance_match:
            distance = int(distance_match.group(1))

        if "障" in text:
            track_type = "障害"
        elif "芝" in text:
            track_type = "芝"
        elif "ダート" in text or re.search(r"ダ\d", text):
            track_type = "ダート"

        return distance, track_type
