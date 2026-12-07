"""JRA official odds (accessO), one page per bet type.

The tanpuku page links the other tickets. Those cnames are copied. They are
not rebuilt, and a missing race on the recent odds menu is not guessed.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from urllib.parse import unquote

from bs4 import BeautifulSoup, Tag

from backend.models.odds import (
    ODDS_ENCODING,
    BetType,
    NonRunner,
    OddsQuote,
    RaceOdds,
)
from backend.scrapers.base_scraper import BaseScraper
from backend.scrapers.final_odds import page_says_final_odds
from backend.scrapers.jra_gate import gate_reason, raise_if_gate
from backend.scrapers.jra_scraper import JRAScraper, _RaceLookup
from backend.scrapers.page_fallback import looks_like_login_wall
from backend.scrapers.runner_status import join_warnings, read_price_cell
from backend.utils.date_utils import tokyo_now

logger = logging.getLogger(__name__)

ACCESS_O_URL = "https://www.jra.go.jp/JRADB/accessO.html"
ODDS_INDEX_CNAME = "pw15oli00/6D"
ENCODING = "cp932"

ODDS_UNAVAILABLE = "odds_unavailable"
FINAL_ODDS_UNAVAILABLE = "final_odds_unavailable"
ODDS_SKIP_WARNING = "オッズが取れないため予想を見送り"

_ACTION = re.compile(
    r"""doAction\(\s*['"]([^'"]*accessO\.html)['"]\s*,\s*['"]([^'"]+)['"]""",
    re.IGNORECASE,
)
_RACE_CNAME = re.compile(
    r"pw151ou[0-9A-Za-z]{2}(?P<venue>\d{2})(?P<year>\d{4})(?P<kai>\d{2})"
    r"(?P<day>\d{2})(?P<race>\d{2})(?P<ymd>\d{8})Z[^/'\"\s]*/[0-9A-Fa-f]{2}"
)
_MEETING_CNAME = re.compile(
    r"pw15orl[0-9A-Za-z]{2}(?P<venue>\d{2})(?P<year>\d{4})(?P<kai>\d{2})"
    r"(?P<day>\d{2})(?P<ymd>\d{8})/[0-9A-Fa-f]{2}"
)
_BET_LABELS: tuple[tuple[str, str], ...] = (
    ("単勝・複勝", "win"),
    ("3連複", "sanrenpuku"),
    ("三連複", "sanrenpuku"),
    ("ワイド", "wide"),
    ("馬連", "umaren"),
)
_HORSE = re.compile(r"^(?:[1-9]|1[0-8])$")


class JRAOddsScraper(BaseScraper):
    """Win, place, umaren, wide, and sanrenpuku from accessO."""

    def __init__(self, http_client=None):
        super().__init__(http_client)
        self._html: dict[str, str] = {}

    def get_race_odds(
        self,
        race_id: str,
        bet_types: list[BetType] | None = None,
        *,
        fetched_at: datetime | None = None,
        final_only: bool = False,
    ) -> RaceOdds:
        """Quotes for one race. A miss is ``odds_unavailable`` and does not invent a price.

        Gate failures propagate. ``final_only`` returns ``final_odds_unavailable``
        when the race is not on the recent odds menu.
        """
        fetched = fetched_at or tokyo_now()
        selected = list(bet_types or ["win"])
        lookup = JRAScraper._lookup_from_race_id(JRAScraper, race_id)
        if lookup is None:
            return _unavailable(race_id, selected, fetched, "race id was not a JRA id", final_only)
        try:
            tanpuku = self._tanpuku_html(lookup)
        except Exception as exc:
            raise_if_gate(exc)
            reason = gate_reason(exc) or "odds fetch failed"
            return _unavailable(race_id, selected, fetched, reason, final_only)
        if tanpuku is None:
            code = FINAL_ODDS_UNAVAILABLE if final_only else "odds page was not on the menu"
            return _unavailable(race_id, selected, fetched, code, final_only)
        if looks_like_login_wall(tanpuku):
            return _unavailable(race_id, selected, fetched, "JRA odds requires login", final_only)
        quotes: list[OddsQuote] = []
        runners: list[NonRunner] = []
        notes: list[str | None] = []
        final = jra_page_is_final(tanpuku)
        if "win" in selected or "place" in selected:
            built, found, note = parse_win_place(tanpuku, race_id, fetched)
            quotes.extend(_keep(built, selected))
            runners.extend(found)
            notes.append(note)
        for bet_type in selected:
            if bet_type in {"win", "place"}:
                continue
            page = self._linked_page(tanpuku, bet_type, lookup.race_date)
            if page is None:
                notes.append(f"{bet_type} was not linked on the win page")
                continue
            if bet_type == "wide":
                extra, note = parse_matrix(page, race_id, fetched, "wide")
            elif bet_type == "umaren":
                extra, note = parse_matrix(page, race_id, fetched, "umaren")
            else:
                extra, note = parse_matrix(page, race_id, fetched, "sanrenpuku")
            quotes.extend(extra)
            notes.append(note)
            final = final or jra_page_is_final(page)
        if final_only and not final:
            return _unavailable(
                race_id, selected, fetched, FINAL_ODDS_UNAVAILABLE, True
            )
        if not quotes:
            return _unavailable(
                race_id,
                selected,
                fetched,
                join_warnings(*notes) or "odds page could not be parsed",
                final_only,
            )
        return RaceOdds(
            race_id=race_id,
            bet_types=selected,
            prefer="live",
            status="result" if final else "live",
            reason=None,
            encoding=ODDS_ENCODING,
            race_phase="post" if final else "pre",
            odds_phase="final" if final else "live",
            is_official_market=True,
            quotes=quotes,
            non_runners=runners,
            warning=join_warnings(*notes),
            fetched_at=fetched,
        )

    def race_is_listed(self, race_id: str) -> bool:
        """True when the recent odds menu links this race. A miss does not fetch a result."""
        lookup = JRAScraper._lookup_from_race_id(JRAScraper, race_id)
        if lookup is None:
            return False
        return self._tanpuku_cname(lookup) is not None

    def _tanpuku_html(self, lookup: _RaceLookup) -> str | None:
        cname = self._tanpuku_cname(lookup)
        if cname is None:
            return None
        return self._fetch(cname, lookup.race_date)

    def _tanpuku_cname(self, lookup: _RaceLookup) -> str | None:
        index = self._fetch(ODDS_INDEX_CNAME, lookup.race_date)
        direct = _matching_tanpuku(index, lookup)
        if direct is not None:
            return direct
        meeting = _matching_meeting(index, lookup)
        if meeting is None:
            return None
        return _matching_tanpuku(self._fetch(meeting, lookup.race_date), lookup)

    def _linked_page(self, tanpuku: str, bet_type: str, race_date: date | None) -> str | None:
        cname = linked_cname(tanpuku, bet_type)
        if cname is None:
            return None
        return self._fetch(cname, race_date)

    def _fetch(self, cname: str, race_date: date | None) -> str:
        cached = self._html.get(cname)
        if cached is not None:
            return cached
        from backend.scrapers.page_cache import bind_page_cache_metadata

        fields: dict[str, str] = {}
        if race_date is not None:
            fields["race_date"] = race_date.strftime("%Y%m%d")
        with bind_page_cache_metadata(self.http_client, **fields):
            html = self.http_client.post(ACCESS_O_URL, data={"cname": cname}, encoding=ENCODING)
        self._html[cname] = html
        return html


def jra_page_is_final(html: str) -> bool:
    """最終オッズ on the odds header. A link or a nav item does not count."""
    if page_says_final_odds(html):
        return True
    soup = BeautifulSoup(html, "lxml")
    for node in soup.select(".cell.time"):
        if not isinstance(node, Tag):
            continue
        if node.find_parent(["a", "nav", "button"]) is not None:
            continue
        if "最終オッズ" in node.get_text():
            return True
    return False


def linked_cname(html: str, bet_type: str) -> str | None:
    """Cname of another ticket, taken from the anchor text on this page."""
    soup = BeautifulSoup(html, "lxml")
    wanted = {label for label, kind in _BET_LABELS if kind == bet_type}
    for anchor in soup.find_all("a"):
        if not isinstance(anchor, Tag):
            continue
        text = anchor.get_text(" ", strip=True)
        if text not in wanted:
            continue
        blob = str(anchor.get("onclick") or "") + " " + str(anchor.get("href") or "")
        for token in _cnames(blob):
            if token.startswith("pw15"):
                return token
    return None


def parse_win_place(
    html: str, race_id: str, fetched_at: datetime
) -> tuple[list[OddsQuote], list[NonRunner], str | None]:
    """単勝・複勝 table. Columns come from the header. ``---`` and 取消 have no price."""
    soup = BeautifulSoup(html, "lxml")
    table = _win_table(soup)
    if table is None:
        return [], [], "parse_error"
    header_cells = [cell for cell in table.find_all("th") if isinstance(cell, Tag)]
    classes = _header_classes(header_cells)
    if "num" not in classes or "tan" not in classes or "place" not in classes:
        return [], [], "parse_error"
    quotes: list[OddsQuote] = []
    runners: list[NonRunner] = []
    note = None
    for row in table.find_all("tr"):
        if not isinstance(row, Tag) or row.find("td") is None:
            continue
        try:
            number_cell = _cell_for(row, classes["num"])
            win_cell = _cell_for(row, classes["tan"])
            place_cell = _cell_for(row, classes["place"])
            if number_cell is None or win_cell is None or place_cell is None:
                note = "parse_error"
                continue
            number = _compact(number_cell.get_text())
            if _HORSE.fullmatch(number) is None:
                note = "parse_error"
                continue
            win_quote, runner = _price_quote(win_cell, race_id, "win", number, fetched_at)
            if win_quote is not None:
                quotes.append(win_quote)
            if runner is not None:
                runners.append(runner)
            place_quote, _place_runner = _price_quote(
                place_cell, race_id, "place", number, fetched_at, win_runner=runner
            )
            if place_quote is not None:
                quotes.append(place_quote)
        except Exception:
            note = "parse_error"
    return quotes, runners, note


def parse_matrix(
    html: str,
    race_id: str,
    fetched_at: datetime,
    bet_type: BetType,
) -> tuple[list[OddsQuote], str | None]:
    """Combination grid. The caption is the anchor horse or pair. The row header is the other."""
    soup = BeautifulSoup(html, "lxml")
    quotes: list[OddsQuote] = []
    note = None
    saw = False
    for table in soup.find_all("table"):
        if not isinstance(table, Tag):
            continue
        caption = table.find("caption")
        if not isinstance(caption, Tag):
            continue
        anchor = _compact(caption.get_text())
        anchor_numbers = _numbers(anchor)
        if bet_type == "sanrenpuku" and len(anchor_numbers) != 2:
            continue
        if bet_type != "sanrenpuku" and len(anchor_numbers) != 1:
            continue
        saw = True
        for row in table.find_all("tr"):
            if not isinstance(row, Tag):
                continue
            head = row.find("th")
            price_cell = row.find("td")
            if not isinstance(head, Tag) or not isinstance(price_cell, Tag):
                continue
            other = _compact(head.get_text())
            if _HORSE.fullmatch(other) is None:
                note = "parse_error"
                continue
            parts = anchor_numbers + [int(other)]
            if len(set(parts)) != len(parts):
                continue
            combination = "-".join(str(number) for number in sorted(parts))
            try:
                quote, _runner = _price_quote(price_cell, race_id, bet_type, combination, fetched_at)
            except Exception:
                note = "parse_error"
                continue
            if quote is not None:
                quotes.append(quote)
    if not saw:
        note = join_warnings(note, "parse_error")
    return quotes, note


def _price_quote(
    cell: Tag,
    race_id: str,
    bet_type: BetType,
    combination: str,
    fetched_at: datetime,
    *,
    win_runner: NonRunner | None = None,
) -> tuple[OddsQuote | None, NonRunner | None]:
    minimum = cell.select_one(".min")
    maximum = cell.select_one(".max")
    if isinstance(minimum, Tag) and isinstance(maximum, Tag):
        left = read_price_cell(minimum.get_text(strip=True))
        right = read_price_cell(maximum.get_text(strip=True))
        if left is None or right is None or left.odds is None or right.odds is None:
            return _withheld(race_id, bet_type, combination, fetched_at, win_runner), None
        low, high = sorted((left.odds, right.odds))
        return (
            OddsQuote(
                race_id=race_id,
                bet_type=bet_type,
                combination=combination,
                odds=None,
                odds_min=low,
                odds_max=high,
                source="jra_html",
                kind="live",
                fetched_at=fetched_at,
            ),
            None,
        )
    text = cell.get_text(" ", strip=True)
    parsed = read_price_cell(text)
    if parsed is None:
        compact = _compact(text)
        if compact and set(compact) <= set("-－―."):
            return _withheld(race_id, bet_type, combination, fetched_at, win_runner), None
        return None, None
    runner = None
    if parsed.non_runner and bet_type == "win" and _HORSE.fullmatch(combination):
        runner = NonRunner(
            horse_number=int(combination),
            status=parsed.status or "unknown",
            status_label=parsed.status_label,
            source="jra_html",
            fetched_at=fetched_at,
        )
    if parsed.withheld or parsed.odds is None:
        return _withheld(race_id, bet_type, combination, fetched_at, runner or win_runner), runner
    if bet_type in {"wide", "place"}:
        return None, runner
    return (
        OddsQuote(
            race_id=race_id,
            bet_type=bet_type,
            combination=combination,
            odds=parsed.odds,
            source="jra_html",
            kind="live",
            fetched_at=fetched_at,
            non_runner=parsed.non_runner,
            withheld=False,
        ),
        runner,
    )


def _withheld(
    race_id: str,
    bet_type: BetType,
    combination: str,
    fetched_at: datetime,
    runner: NonRunner | None,
) -> OddsQuote:
    return OddsQuote(
        race_id=race_id,
        bet_type=bet_type,
        combination=combination,
        odds=None,
        odds_min=None,
        odds_max=None,
        source="jra_html",
        kind="live",
        fetched_at=fetched_at,
        non_runner=runner is not None,
        withheld=True,
    )


def _header_classes(cells: list[Tag]) -> dict[str, str]:
    """Map a logical column to the class printed on its header."""
    found: dict[str, str] = {}
    for cell in cells:
        label = _compact(cell.get_text())
        classes = [str(item) for item in (cell.get("class") or [])]
        token = classes[0] if classes else ""
        if label == "馬番" and token:
            found["num"] = token
        elif label.startswith("単勝") and token:
            found["tan"] = token
        elif "複勝" in label and token:
            found["place"] = token
    return found


def _cell_for(row: Tag, class_name: str) -> Tag | None:
    found = row.select_one(f"td.{class_name}")
    return found if isinstance(found, Tag) else None


def _win_table(soup: BeautifulSoup) -> Tag | None:
    for table in soup.find_all("table"):
        if not isinstance(table, Tag):
            continue
        labels = [_compact(cell.get_text()) for cell in table.find_all("th") if isinstance(cell, Tag)]
        if any(label.startswith("単勝") for label in labels) and any("複勝" in label for label in labels):
            return table
    return None


def _unavailable(
    race_id: str,
    bet_types: list[BetType],
    fetched: datetime,
    detail: str,
    final_only: bool,
) -> RaceOdds:
    if detail in {ODDS_UNAVAILABLE, FINAL_ODDS_UNAVAILABLE} or detail.startswith(ODDS_UNAVAILABLE):
        reason = detail
    elif final_only and detail == FINAL_ODDS_UNAVAILABLE:
        reason = detail
    elif final_only:
        reason = f"{FINAL_ODDS_UNAVAILABLE}: {detail}"
    else:
        reason = f"{ODDS_UNAVAILABLE}: {detail}"
    return RaceOdds(
        race_id=race_id,
        bet_types=bet_types,
        prefer="live",
        status="unavailable",
        reason=reason,
        encoding=ODDS_ENCODING,
        quotes=[],
        warning=ODDS_SKIP_WARNING,
        fetched_at=fetched,
    )


def _keep(quotes: list[OddsQuote], selected: list[BetType]) -> list[OddsQuote]:
    wanted = set(selected)
    if "win" in wanted:
        wanted.add("place")
    return [quote for quote in quotes if quote.bet_type in wanted]


def _cnames(html: str) -> list[str]:
    tokens = [unquote(match.group(2)).strip() for match in _ACTION.finditer(html)]
    tokens.extend(unquote(match.group(1)).strip() for match in re.finditer(r"(?:CNAME|cname)=([^'\"\s&]+)", html))
    return tokens


def _matching_tanpuku(html: str, lookup: _RaceLookup) -> str | None:
    for token in _cnames(html):
        match = _RACE_CNAME.search(token)
        if match is None or match.group("venue") != lookup.venue_code:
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


def _matching_meeting(html: str, lookup: _RaceLookup) -> str | None:
    for token in _cnames(html):
        match = _MEETING_CNAME.search(token)
        if match is None or match.group("venue") != lookup.venue_code:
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


def _numbers(text: str) -> list[int]:
    parts = re.split(r"\D+", text)
    numbers = []
    for part in parts:
        if part.isdigit() and _HORSE.fullmatch(str(int(part))):
            numbers.append(int(part))
    return numbers


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)
