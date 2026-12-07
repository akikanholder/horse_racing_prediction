"""馬柱 on a JRA shutuba row. Columns are read by class, not by position."""

from __future__ import annotations

import re

from bs4 import Tag

from backend.models.race import CardPastStart
from backend.utils.date_utils import parse_japanese_date

_HORSE_REGISTRATION = re.compile(r"pw01dud[0-9A-Za-z]{2}(\d{10})")
_RANK = re.compile(r"(\d+)")
_HEADS = re.compile(r"(\d+)\s*頭")
_GATE = re.compile(r"(\d+)\s*番")
_POP = re.compile(r"(\d+)\s*番人気")
_DIST = re.compile(r"(\d+)\s*(芝|ダ|障)")
_LAST3 = re.compile(r"(\d+\.\d+)")
_MARGIN = re.compile(r"\(([^)]+)\)")
PARSE_ERROR = "parse_error"


def registration_number(link: str | None) -> str | None:
    """10-digit JRA registration number inside an accessU cname. Checksums are not computed."""
    if not link:
        return None
    match = _HORSE_REGISTRATION.search(link)
    if match is None:
        return None
    return match.group(1)


def pedigree_names(horse_cell: Tag) -> tuple[str | None, str | None, str | None]:
    """Father, dam, and dam's sire printed on the shutuba blood line."""
    sire = _labeled(horse_cell.select_one("li.sire"), "父：")
    mare = horse_cell.select_one("li.mare")
    damsire = None
    dam = None
    if mare is not None:
        blood = mare.select_one("span.bloodmare")
        if blood is not None:
            damsire = _labeled(blood, "母の父：")
            blood.extract()
        dam = _labeled(mare, "母：")
    return sire, dam, damsire


def past_starts(row: Tag) -> tuple[list[CardPastStart], str | None]:
    """Up to four earlier starts. An empty cell is skipped. A broken cell warns and continues."""
    starts: list[CardPastStart] = []
    warnings: list[str] = []
    for cell in row.select("td.past"):
        if not isinstance(cell, Tag):
            continue
        if not cell.get_text(strip=True):
            continue
        try:
            start = _one_start(cell)
        except Exception:
            warnings.append(PARSE_ERROR)
            continue
        if start is None:
            warnings.append(PARSE_ERROR)
            continue
        starts.append(start)
    note = PARSE_ERROR if warnings else None
    return starts, note


def _one_start(cell: Tag) -> CardPastStart | None:
    date_text = _text(cell.select_one(".date"))
    race_date = parse_japanese_date(date_text) if date_text else None
    if race_date is None and not _text(cell.select_one(".race_line .name")):
        return None
    distance, surface = _distance(_text(cell.select_one(".dist")))
    corners = [
        item.get_text(strip=True)
        for item in cell.select(".corner_list li")
        if item.get_text(strip=True)
    ]
    fin = _text(cell.select_one("p.fin"))
    winner = None
    margin = None
    if fin:
        margin_match = _MARGIN.search(fin)
        margin = margin_match.group(1) if margin_match else None
        winner = _MARGIN.sub("", fin).strip() or None
    last_3f = None
    f3 = _text(cell.select_one(".f3"))
    if f3:
        number = _LAST3.search(f3)
        if number:
            last_3f = float(number.group(1))
    weight = _float(_text(cell.select_one(".info_line1 .weight")))
    return CardPastStart(
        race_date=race_date,
        venue=_text(cell.select_one(".rc")) or None,
        race_name=_text(cell.select_one(".race_line .name")) or None,
        rank=_first_int(_text(cell.select_one(".place"))),
        entry_count=_first_int(_HEADS, _text(cell.select_one(".max"))),
        horse_number=_first_int(_GATE, _text(cell.select_one(".gate"))),
        popularity=_first_int(_POP, _text(cell.select_one(".pop"))),
        jockey_name=_text(cell.select_one(".info_line1 .jockey")) or None,
        weight=weight,
        distance=distance,
        track_type=surface,
        track_condition=_text(cell.select_one(".condition")) or None,
        finish_time=_text(cell.select_one("p.time")) or None,
        horse_weight=_first_int(_text(cell.select_one("p.h_weight"))),
        passing_order="-".join(corners) or None,
        last_3f=last_3f,
        margin=margin,
        winner_name=winner,
    )


def _distance(text: str) -> tuple[int | None, str | None]:
    match = _DIST.search(text.replace(",", ""))
    if match is None:
        return None, None
    surface = {"芝": "芝", "ダ": "ダート", "障": "障害"}[match.group(2)]
    return int(match.group(1)), surface


def _labeled(node: Tag | None, prefix: str) -> str | None:
    if node is None:
        return None
    text = node.get_text(" ", strip=True).strip("()")
    text = text.replace(prefix, "", 1).strip("() ")
    return text or None


def _text(node: Tag | None) -> str:
    if node is None:
        return ""
    return node.get_text(" ", strip=True)


def _first_int(pattern_or_text: re.Pattern[str] | str, text: str | None = None) -> int | None:
    if isinstance(pattern_or_text, str):
        match = _RANK.search(pattern_or_text)
    else:
        match = pattern_or_text.search(text or "")
    if match is None:
        return None
    return int(match.group(1))


def _float(text: str) -> float | None:
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if match is None:
        return None
    return float(match.group(1))
