"""JRA official results (accessS).

Cnames are copied from the menu. Checksums are not computed. The past-race
search form builds checksums in page script; this client does not call it.
Meetings that are not linked from the result menu are
``history_beyond_menu_unavailable``.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from datetime import date, datetime
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

from backend.models.race import (
    Race,
    RacePayout,
    SettledFinisher,
    SettledRaceResult,
)
from backend.scrapers.base_scraper import BaseScraper
from backend.scrapers.jra_gate import raise_if_gate
from backend.scrapers.jra_past_runs import registration_number
from backend.scrapers.jra_scraper import JRAScraper, _RaceLookup
from backend.scrapers.page_fallback import looks_like_login_wall
from backend.scrapers.runner_status import join_warnings, status_from_token
from backend.scrapers.track_freshness import (
    polite_interval,
    require_finite_seconds,
    wait_budget_spent,
)
from backend.utils.date_utils import parse_japanese_date, parse_post_time, tokyo_now

logger = logging.getLogger(__name__)

ACCESS_S_URL = "https://www.jra.go.jp/JRADB/accessS.html"
RESULT_INDEX_CNAME = "pw01sli00/AF"
HISTORY_SEARCH_CNAME = "pw01skl00999999/B3"
ENCODING = "cp932"

HISTORY_BEYOND_MENU = "history_beyond_menu_unavailable"
RESULT_NOT_FOUND = "not_found"
RESULT_PARSE_ERROR = "parse_error"
RESULT_NOT_SETTLED = "race not yet settled"
RESULT_FETCH_FAILED = "race result fetch failed"

_ACTION = re.compile(
    r"""doAction\(\s*['"]([^'"]*accessS\.html)['"]\s*,\s*['"]([^'"]+)['"]""",
    re.IGNORECASE,
)
_CNAME_PARAM = re.compile(r"(?:CNAME|cname)=([^'\"\s&]+)")
_RACE_CNAME = re.compile(
    r"pw01sde[0-9A-Za-z]{2}(?P<venue>\d{2})(?P<year>\d{4})(?P<kai>\d{2})"
    r"(?P<day>\d{2})(?P<race>\d{2})(?P<ymd>\d{8})/[0-9A-Fa-f]{2}"
)
_MEETING_CNAME = re.compile(
    r"pw01srl[0-9A-Za-z]{2}(?P<venue>\d{2})(?P<year>\d{4})(?P<kai>\d{2})"
    r"(?P<day>\d{2})(?P<ymd>\d{8})/[0-9A-Fa-f]{2}"
)
_YEN = re.compile(r"([\d,]+)")
_GOING = ("稍重", "不良", "重", "良")
_HEADER_KEYS = {
    "着順": "place",
    "枠": "waku",
    "馬番": "num",
    "馬名": "horse",
    "性齢": "age",
    "負担重量": "weight",
    "騎手名": "jockey",
    "タイム": "time",
    "着差": "margin",
    "コーナー通過順位": "corner",
    "推定上り": "f3",
    "馬体重（増減）": "hweight",
    "馬体重": "hweight",
    "調教師名": "trainer",
    "単勝人気": "pop",
}


def result_html_is_partial(html: str) -> bool:
    """True when a result page must not be stored.

    A page with no finish table is partial. So is a table whose ranks are
    blank, and a page that prints 頭数 but fewer rows. Payouts are not required
    for this check; finality is separate.
    """
    if not html or not html.strip():
        return True
    soup = BeautifulSoup(html, "lxml")
    units = soup.select("div.race_result_unit") or [soup]
    saw_table = False
    for unit in units:
        table = _result_table(unit)
        if table is None:
            continue
        saw_table = True
        rows = _data_rows(table)
        if not rows:
            return True
        ranked = [row for row in rows if _cell(row, "place").strip()]
        if len(ranked) < len(rows):
            return True
        printed = _printed_field(unit)
        if printed is not None and len(rows) < printed:
            return True
    return not saw_table


def result_page_is_replayable(html: str) -> bool:
    """Menus may be stored. A result page is stored only when it is final."""
    soup = BeautifulSoup(html, "lxml")
    if _result_table(soup) is None:
        return True
    return result_html_is_final(html)


def result_html_is_final(html: str) -> bool:
    """Confirmed and complete. An unsettled page is not replayed."""
    if result_html_is_partial(html):
        return False
    soup = BeautifulSoup(html, "lxml")
    units = soup.select("div.race_result_unit") or [soup]
    for unit in units:
        if _result_table(unit) is None:
            continue
        if not _unit_is_confirmed(unit):
            return False
    return True


class JRAResultScraper(BaseScraper):
    """Results from accessS. Confirmed HTML is reused inside the process."""

    def __init__(self, http_client=None):
        super().__init__(http_client)
        self._html: dict[str, str] = {}

    def list_races(self, meeting: date) -> list[Race]:
        """Races linked from the result menu for ``meeting``. An unlisted day is empty."""
        pages = self._meeting_pages(meeting)
        races: list[Race] = []
        for html in pages:
            races.extend(_races_on_page(html, meeting))
        return races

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
        """One race from accessS. Unsettled HTML is not cached. Gate errors propagate."""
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
            settled = self._load(race_id, fetched)
            attempt += 1
            if not wait_complete or settled.complete or _stopped(settled):
                return settled
            if wait_budget_spent(started, mono(), interval, max_wait):
                return settled
            self._drop_unsettled(race_id)
            pause(interval)

    def _load(self, race_id: str, fetched: datetime) -> SettledRaceResult:
        lookup = JRAScraper._lookup_from_race_id(JRAScraper, race_id)
        if lookup is None:
            return _empty(race_id, fetched, RESULT_NOT_FOUND)
        try:
            html = self._race_html(lookup)
        except Exception as exc:
            raise_if_gate(exc)
            logger.warning("JRA result fetch failed for %s: %s", race_id, exc)
            return _empty(race_id, fetched, RESULT_FETCH_FAILED)
        if html is None:
            return _empty(race_id, fetched, HISTORY_BEYOND_MENU)
        if looks_like_login_wall(html):
            return _empty(race_id, fetched, "race result requires login", login_required=True)
        try:
            settled = parse_result_html(html, race_id, fetched_at=fetched, race_number=lookup.race_number)
        except Exception as exc:
            raise_if_gate(exc)
            logger.warning("JRA result parse failed for %s: %s", race_id, exc)
            return _empty(race_id, fetched, RESULT_PARSE_ERROR)
        if not result_html_is_final(html):
            self._drop_unsettled(race_id)
        return settled

    def _drop_unsettled(self, race_id: str) -> None:
        """Forget an unsettled body so the next attempt posts again."""
        lookup = JRAScraper._lookup_from_race_id(JRAScraper, race_id)
        if lookup is None:
            return
        drop = [
            cname
            for cname, html in self._html.items()
            if not result_html_is_final(html) and _page_matches(html, lookup)
        ]
        for cname in drop:
            self._html.pop(cname, None)

    def _race_html(self, lookup: _RaceLookup) -> str | None:
        index = self._fetch(RESULT_INDEX_CNAME, lookup.race_date)
        direct = _matching_race_cname(index, lookup)
        if direct is not None:
            return self._fetch(direct, lookup.race_date)
        meeting = _matching_meeting_cname(index, lookup)
        if meeting is None:
            return None
        meeting_html = self._fetch(meeting, lookup.race_date)
        direct = _matching_race_cname(meeting_html, lookup)
        if direct is not None:
            return self._fetch(direct, lookup.race_date)
        all_races = _all_races_cname(meeting_html)
        if all_races is None:
            return meeting_html
        return self._fetch(all_races, lookup.race_date)

    def _meeting_pages(self, meeting: date) -> list[str]:
        index = self._fetch(RESULT_INDEX_CNAME, meeting)
        pages: list[str] = []
        for cname in _meeting_cnames(index):
            parsed = _parse_meeting(cname)
            if parsed is None or parsed[0] != meeting:
                continue
            meeting_html = self._fetch(cname, meeting)
            all_races = _all_races_cname(meeting_html)
            pages.append(self._fetch(all_races, meeting) if all_races else meeting_html)
        return pages

    def _fetch(self, cname: str, race_date: date | None) -> str:
        if cname == HISTORY_SEARCH_CNAME:
            raise RuntimeError("past-race search checksums are not computed")
        cached = self._html.get(cname)
        if cached is not None:
            return cached
        from backend.scrapers.page_cache import bind_page_cache_metadata

        fields: dict[str, str] = {}
        if race_date is not None:
            fields["race_date"] = race_date.strftime("%Y%m%d")
        with bind_page_cache_metadata(self.http_client, **fields):
            html = self.http_client.post(
                ACCESS_S_URL, data={"cname": cname}, encoding=ENCODING
            )
        if result_page_is_replayable(html):
            self._html[cname] = html
        return html


def parse_result_html(
    html: str,
    race_id: str,
    *,
    fetched_at: datetime,
    race_number: int | None = None,
) -> SettledRaceResult:
    """Read one race. A bad row becomes ``parse_error`` and the rest continue."""
    soup = BeautifulSoup(html, "lxml")
    unit = _select_unit(soup, race_number)
    header = unit.select_one("div.race_header") or unit
    notes: list[str | None] = []
    finishers: list[SettledFinisher] = []
    table = _result_table(unit)
    if table is None:
        notes.append(RESULT_PARSE_ERROR)
    else:
        columns = _header_index(table)
        for row in _data_rows(table):
            try:
                finisher = _finisher(row, columns, fetched_at)
            except Exception:
                notes.append(RESULT_PARSE_ERROR)
                continue
            if finisher is not None:
                finishers.append(finisher)
    payouts, payout_note = _payouts(unit, fetched_at)
    if payout_note:
        notes.append(payout_note)
    confirmed = _unit_is_confirmed(unit)
    printed = _printed_field(unit)
    scratches = sum(1 for row in finishers if row.status in {"scratched", "excluded"})
    ran = sum(1 for row in finishers if row.status == "finished")
    complete = bool(finishers) and all(row.status is not None for row in finishers)
    if printed is not None:
        complete = complete and (ran + scratches) >= printed and len(finishers) >= printed
    if not confirmed:
        notes.append(RESULT_NOT_SETTLED)
        complete = False
    furlongs, last_4f, last_3f = _laps(unit)
    distance, surface, direction = _course(header)
    going, going_raw = _going(header)
    weather = _weather(header)
    race_name = _text(header.select_one(".race_name")) or None
    race_date = parse_japanese_date(_text(header.select_one(".cell.date"))) or parse_japanese_date(
        header.get_text(" ", strip=True)
    )
    venue = _venue(header)
    return SettledRaceResult(
        race_id=race_id,
        race_name=race_name,
        race_date=race_date,
        venue=venue,
        distance=distance,
        track_type=surface,
        track_condition=going,
        track_condition_raw=going_raw,
        weather=weather,
        race_class=_text(header.select_one(".cell.class")) or None,
        race_grade=None,
        entry_count=printed if printed is not None else (len(finishers) or None),
        fetched_at=fetched_at,
        source="jra_html" if finishers else None,
        complete=complete and confirmed,
        result_phase="confirmed" if confirmed else "provisional",
        results=finishers,
        payouts=payouts if confirmed else [],
        race_furlongs=furlongs,
        race_last_3f=last_3f,
        race_last_4f=last_4f,
        corner_passage=_corner_passage(unit),
        warning=join_warnings(*notes),
    )


def _select_unit(soup: BeautifulSoup, race_number: int | None) -> Tag:
    units = [unit for unit in soup.select("div.race_result_unit") if isinstance(unit, Tag)]
    if not units:
        return soup
    if race_number is None:
        return units[0]
    for unit in units:
        image = unit.select_one(".race_number img")
        alt = str(image.get("alt") or "") if image else ""
        match = re.search(r"(\d+)\s*レース", alt)
        if match and int(match.group(1)) == race_number:
            return unit
    return units[0]


def _result_table(unit: Tag) -> Tag | None:
    for table in unit.find_all("table"):
        if not isinstance(table, Tag):
            continue
        labels = _header_labels(table)
        if "着順" in labels and "馬名" in labels:
            return table
    return None


def _header_labels(table: Tag) -> list[str]:
    labels = []
    for cell in table.find_all("th"):
        if isinstance(cell, Tag):
            labels.append(_compact(cell.get_text(" ", strip=True)))
    return labels


def _header_index(table: Tag) -> dict[str, int]:
    found: dict[str, int] = {}
    for index, label in enumerate(_header_labels(table)):
        for key, name in _HEADER_KEYS.items():
            if key in label and name not in found:
                found[name] = index
    return found


def _data_rows(table: Tag) -> list[Tag]:
    rows = []
    for row in table.find_all("tr"):
        if isinstance(row, Tag) and row.find("td"):
            rows.append(row)
    return rows


def _finisher(row: Tag, columns: dict[str, int], fetched_at: datetime) -> SettledFinisher | None:
    cells = [cell for cell in row.find_all("td") if isinstance(cell, Tag)]
    if not cells:
        return None
    place = _at(cells, columns.get("place"))
    horse = _at(cells, columns.get("horse"))
    if not place and not horse:
        return None
    status_hit = status_from_token(place)
    rank = None
    status = "finished"
    status_label = None
    if status_hit is not None:
        status, status_label = status_hit
    else:
        match = re.search(r"\d+", place)
        rank = int(match.group(0)) if match else None
        if rank is None:
            status = "unknown"
            status_label = place or None
    number = _int_or_none(_at(cells, columns.get("num")))
    link = ""
    horse_cell = cells[columns["horse"]] if "horse" in columns and columns["horse"] < len(cells) else None
    if horse_cell is not None:
        anchor = horse_cell.find("a")
        if isinstance(anchor, Tag):
            link = str(anchor.get("href") or "")
    sex, age = _sex_age(_at(cells, columns.get("age")))
    del age
    weight_text = _at(cells, columns.get("hweight"))
    body, diff = _body_weight(weight_text)
    corners = []
    if "corner" in columns and columns["corner"] < len(cells):
        for item in cells[columns["corner"]].select(".corner_list li"):
            text = item.get_text(strip=True)
            if text:
                corners.append(text)
    last_3f = _float_or_none(_at(cells, columns.get("f3")))
    return SettledFinisher(
        rank=rank,
        status=status,  # type: ignore[arg-type]
        status_label=status_label,
        bracket_number=_bracket(cells, columns.get("waku")),
        horse_number=number,
        horse_name=horse or None,
        horse_id=registration_number(link),
        weight=_float_or_none(_at(cells, columns.get("weight"))),
        jockey_name=_at(cells, columns.get("jockey")) or None,
        finish_time=_at(cells, columns.get("time")) or None,
        margin=_at(cells, columns.get("margin")) or None,
        last_3f=last_3f,
        popularity=_int_or_none(_at(cells, columns.get("pop"))),
        passing_order="-".join(corners) or None,
        horse_weight=body,
        horse_weight_diff=diff,
        horse_weight_raw=weight_text or None,
        source="jra_html",
        fetched_at=fetched_at,
    )


def _payouts(unit: Tag, fetched_at: datetime) -> tuple[list[RacePayout], str | None]:
    area = unit.select_one("div.refund_area")
    if area is None:
        return [], None
    payouts: list[RacePayout] = []
    note = None
    for block in area.select("li"):
        if not isinstance(block, Tag):
            continue
        label = _text(block.find("dt"))
        if not label:
            continue
        for line in block.select("div.line"):
            if not isinstance(line, Tag):
                continue
            try:
                combo = _text(line.select_one(".num"))
                yen_text = _text(line.select_one(".yen"))
                pop_text = _text(line.select_one(".pop"))
                match = _YEN.search(yen_text.replace(",", ""))
                if not combo or match is None:
                    note = RESULT_PARSE_ERROR
                    continue
                payouts.append(
                    RacePayout(
                        bet_type=label,
                        combination=combo,
                        payout=int(match.group(1).replace(",", "")),
                        popularity=_int_or_none(pop_text),
                        source="jra_html",
                        fetched_at=fetched_at,
                    )
                )
            except Exception:
                note = RESULT_PARSE_ERROR
    return payouts, note


def _unit_is_confirmed(unit: Tag) -> bool:
    text = unit.get_text(" ", strip=True)
    if "確定前" in text or "未確定" in text:
        if unit.select_one("div.refund_area div.yen") is None:
            return False
    area = unit.select_one("div.refund_area")
    if area is None:
        return False
    return "円" in area.get_text()


def _laps(unit: Tag) -> tuple[str | None, str | None, str | None]:
    node = unit.select_one("div.result_time_data")
    if node is None:
        return None, None, None
    text = node.get_text(" ", strip=True)
    furlongs = None
    match = re.search(r"ハロンタイム\s*(.+?)(?:上り|$)", text)
    if match:
        furlongs = match.group(1).strip(" -") or None
    last_4f = _after(text, "4F")
    last_3f = _after(text, "3F")
    return furlongs, last_4f, last_3f


def _after(text: str, label: str) -> str | None:
    match = re.search(rf"{label}\s*([0-9.]+)", text)
    if match is None:
        return None
    return match.group(1)


def _corner_passage(unit: Tag) -> str | None:
    node = unit.select_one("div.result_corner_place")
    if node is None:
        return None
    text = node.get_text(" ", strip=True)
    text = text.replace("コーナー通過順位", "").strip()
    return text or None


def _course(header: Tag) -> tuple[int | None, str | None, str | None]:
    course = _text(header.select_one(".cell.course")) or header.get_text(" ", strip=True)
    distance = None
    match = re.search(r"([\d,]+)\s*メートル", course)
    if match:
        distance = int(match.group(1).replace(",", ""))
    if "障" in course:
        surface = "障害"
    elif "ダート" in course or "ダ" in course:
        surface = "ダート"
    elif "芝" in course:
        surface = "芝"
    else:
        surface = None
    direction = "直線" if "直線" in course else "右" if "右" in course else "左" if "左" in course else None
    return distance, surface, direction


def _going(header: Tag) -> tuple[str | None, str | None]:
    baba = _text(header.select_one(".cell.baba"))
    for token in _GOING:
        if token in baba:
            raw = "不" if token == "不良" and "不良" not in baba else token
            return token, raw
    return None, None


def _weather(header: Tag) -> str | None:
    node = header.select_one(".weather .txt")
    text = _text(node)
    return text or None


def _venue(header: Tag) -> str | None:
    text = _text(header.select_one(".cell.date")) or header.get_text(" ", strip=True)
    for name in JRAScraper.VENUE_CODES:
        if name in text:
            return name
    return None


def _printed_field(unit: Tag) -> int | None:
    text = unit.get_text(" ", strip=True)
    match = re.search(r"(\d+)\s*頭", text)
    if match is None:
        return None
    return int(match.group(1))


def _races_on_page(html: str, meeting: date) -> list[Race]:
    soup = BeautifulSoup(html, "lxml")
    units = soup.select("div.race_result_unit")
    races: list[Race] = []
    if not units:
        return races
    for unit in units:
        if not isinstance(unit, Tag):
            continue
        image = unit.select_one(".race_number img")
        alt = str(image.get("alt") or "") if image else ""
        match = re.search(r"(\d+)\s*レース", alt)
        if match is None:
            continue
        number = int(match.group(1))
        header = unit.select_one("div.race_header") or unit
        venue = _venue(header) or ""
        code = JRAScraper.VENUE_CODES.get(venue)
        distance, surface, direction = _course(header)
        race_id = f"{meeting.strftime('%Y%m%d')}{code or '00'}{number:02d}"
        races.append(
            Race(
                race_id=race_id,
                race_name=_text(header.select_one(".race_name")) or f"{number}R",
                race_number=number,
                race_date=meeting,
                post_time=parse_post_time(_text(header.select_one(".cell.time"))),
                venue=venue or "不明",
                venue_code=code,
                distance=distance or 0,
                track_type=surface or "不明",
                direction=direction,
                race_class=_text(header.select_one(".cell.class")) or None,
            )
        )
    return races


def _empty(
    race_id: str,
    fetched: datetime,
    warning: str,
    *,
    login_required: bool = False,
) -> SettledRaceResult:
    return SettledRaceResult(
        race_id=race_id,
        fetched_at=fetched,
        complete=False,
        results=[],
        payouts=[],
        login_required=login_required,
        warning=warning,
    )


def _stopped(settled: SettledRaceResult) -> bool:
    warning = settled.warning or ""
    return settled.login_required or "403" in warning or "429" in warning or RESULT_NOT_FOUND in warning


def _page_matches(html: str, lookup: _RaceLookup) -> bool:
    return _matching_race_cname(html, lookup) is not None or lookup.race_number is not None and str(
        lookup.race_number
    ) in html


def extract_cnames(html: str) -> list[str]:
    tokens: list[str] = []
    for match in _ACTION.finditer(html):
        tokens.append(unquote(match.group(2)).strip())
    for match in _CNAME_PARAM.finditer(html):
        tokens.append(unquote(match.group(1)).strip())
    return tokens


def _matching_race_cname(html: str, lookup: _RaceLookup) -> str | None:
    for token in extract_cnames(html):
        match = _RACE_CNAME.search(token)
        if match is None:
            continue
        if match.group("venue") != lookup.venue_code:
            continue
        if int(match.group("race")) != lookup.race_number:
            continue
        if lookup.netkeiba_format:
            if (
                int(match.group("year")) == lookup.year
                and int(match.group("kai")) == lookup.kai
                and int(match.group("day")) == lookup.day_number
            ):
                return token
            continue
        ymd = match.group("ymd")
        try:
            raced = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
        except ValueError:
            continue
        if raced == lookup.race_date:
            return token
    return None


def _matching_meeting_cname(html: str, lookup: _RaceLookup) -> str | None:
    for token in extract_cnames(html):
        parsed = _parse_meeting(token)
        if parsed is None:
            continue
        raced, venue, year, kai, day = parsed
        if venue != lookup.venue_code:
            continue
        if lookup.netkeiba_format:
            if year == lookup.year and kai == lookup.kai and day == lookup.day_number:
                return token
        elif raced == lookup.race_date:
            return token
    return None


def _parse_meeting(token: str) -> tuple[date, str, int, int, int] | None:
    match = _MEETING_CNAME.search(token)
    if match is None:
        return None
    ymd = match.group("ymd")
    try:
        raced = date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8]))
    except ValueError:
        return None
    return (
        raced,
        match.group("venue"),
        int(match.group("year")),
        int(match.group("kai")),
        int(match.group("day")),
    )


def _meeting_cnames(html: str) -> list[str]:
    found = []
    for token in extract_cnames(html):
        if _MEETING_CNAME.search(token) and token not in found:
            found.append(token)
    return found


def _all_races_cname(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for anchor in soup.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        if "全てのレース" not in anchor.get_text(" ", strip=True):
            continue
        blob = str(anchor.get("onclick") or "") + str(anchor.get("href") or "")
        for token in extract_cnames(blob):
            if token.startswith("pw01ses"):
                return token
    for token in extract_cnames(html):
        if token.startswith("pw01ses"):
            return token
    return None


def _cell(row: Tag, class_name: str) -> str:
    node = row.select_one(f"td.{class_name}")
    return _text(node)


def _at(cells: list[Tag], index: int | None) -> str:
    if index is None or index >= len(cells):
        return ""
    return cells[index].get_text(" ", strip=True)


def _bracket(cells: list[Tag], index: int | None) -> int | None:
    if index is None or index >= len(cells):
        return None
    image = cells[index].find("img")
    alt = str(image.get("alt") or "") if isinstance(image, Tag) else ""
    match = re.search(r"枠\s*(\d)", alt) or re.search(r"(\d)", cells[index].get_text())
    if match is None:
        return None
    number = int(match.group(1))
    return number if 1 <= number <= 8 else None


def _body_weight(text: str) -> tuple[int | None, int | None]:
    match = re.search(r"(\d+)", text)
    body = int(match.group(1)) if match else None
    diff = None
    change = re.search(r"\(([+-]?\d+)\)", text)
    if change:
        diff = int(change.group(1))
    return body, diff


def _sex_age(text: str) -> tuple[str | None, int | None]:
    match = re.search(r"([牡牝セ])\s*(\d+)", text)
    if match is None:
        return None, None
    return match.group(1), int(match.group(2))


def _int_or_none(text: str) -> int | None:
    match = re.search(r"\d+", text or "")
    if match is None:
        return None
    return int(match.group(0))


def _float_or_none(text: str) -> float | None:
    match = re.search(r"\d+(?:\.\d+)?", text or "")
    if match is None:
        return None
    return float(match.group(0))


def _text(node: Tag | None) -> str:
    if node is None:
        return ""
    return node.get_text(" ", strip=True)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)
