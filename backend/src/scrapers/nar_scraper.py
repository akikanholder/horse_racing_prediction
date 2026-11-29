"""南関 (NAR) cards, track, and results from nar.netkeiba.com.

The HTML matches race.netkeiba.com (``RaceData01``, ``ShutubaTable``,
``Payout_Detail_Table``), so the netkeiba parsers are reused. This client
does not open JRA accessD, JRA baba, or the JRA payout list. A 401, 403,
429, captcha, or challenge stops this host and is not retried.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal

from bs4 import BeautifulSoup, Tag

from backend.models.race import Race, RaceCard, SettledRaceResult, TrackBias
from backend.models.track import (
    CourseInfo,
    CourseType,
    TrackCondition,
    TrackInfo,
    Weather,
    empty_track_info,
)
from backend.scrapers.jra_headless import HeadlessTransport
from backend.scrapers.netkeiba_scraper import (
    NetkeibaScraper,
    _join_warnings,
    _optional_text,
    _parse_going,
    _SettledHeader,
)
from backend.scrapers.page_fallback import FallbackFetch
from backend.scrapers.race_ids import NAR_VENUE_CODES, page_mismatch_warning, parse_race_id
from backend.scrapers.runner_status import join_warnings
from backend.utils.date_utils import TOKYO, tokyo_now
from backend.utils.http_client import HTTPClient

NAR_BASE_URL = "https://nar.netkeiba.com"
NAR_BIAS_UNPUBLISHED = "day-of inside/outside and pace bias are not published for NAR"
NAR_CARD_FETCH_FAILED = "nar race card fetch failed"
NAR_TRACK_NEEDS_RACE = "NAR track condition needs a race_id"
NAR_NO_CUSHION = "NAR race header does not publish cushion or moisture"
NAR_GOING_ABSENT = "馬場 was not on the NAR race header"
# Class token inside a longer span. Notes and a trailing division stay on the token:
# 「C3(一)(二)」, 「C1 選抜」, 「C2三」. The span text itself is race_class_raw.
_NAR_CLASS_TOKEN = re.compile(
    r"(?:[ABC][1-4]){1,4}"
    r"(?:[（(][^）)]{1,8}[）)])*"
    r"(?:[ \u3000]*選抜)?"
    r"(?:[一二三四五六七八九十]+)?"
    r"|選抜|オープン|新馬|未勝利|OP"
)
_DIRECTION = re.compile(r"[（(]\s*(右|左|直線)\s*[）)]")


def nar_client() -> HTTPClient:
    """HTTP client for nar.netkeiba.com. At least 1.5s apart. 429 is not retried."""
    return HTTPClient(
        min_request_interval=1.5,
        retry_statuses=(500, 502, 503, 504),
    )


def going_from_soup(soup: BeautifulSoup) -> tuple[str | None, str | None]:
    """Raw 馬場 text and the 良/稍重/重/不良 value. ``不`` stays in the raw field."""
    data01 = soup.select_one(".RaceData01")
    if not isinstance(data01, Tag):
        return None, None
    match = re.search(r"馬場[:：]\s*(\S+)", data01.get_text(" ", strip=True))
    if match is None:
        return None, None
    raw = match.group(1)
    return raw, _parse_going(raw)


def nar_grade_icon(soup: BeautifulSoup) -> str | None:
    """Grade icon on this race, kept as printed. ``OP`` is not rewritten to オープン."""
    icon = soup.select_one(".RaceList_Item02 .Icon_GradeType") or soup.select_one(
        ".RaceName .Icon_GradeType"
    )
    if not isinstance(icon, Tag):
        return None
    text = " ".join(icon.get_text(" ", strip=True).split())
    if not text or len(text) > 12:
        return None
    return text


def nar_class_fields(soup: BeautifulSoup) -> tuple[str | None, str | None]:
    """Class token and the raw span. ``サラ系一般 B3`` yields ``B3`` and the full text.

    The race name is not a class. A grade icon is used only when no span has a token.
    """
    data02 = soup.select_one(".RaceData02")
    if isinstance(data02, Tag):
        for span in data02.find_all("span"):
            if not isinstance(span, Tag):
                continue
            raw = " ".join(span.get_text(" ", strip=True).split())
            match = _NAR_CLASS_TOKEN.search(raw)
            if match is not None:
                return match.group(0), raw
    icon = nar_grade_icon(soup)
    if icon and _NAR_CLASS_TOKEN.search(icon):
        return icon, icon
    return None, None


def nar_direction(soup: BeautifulSoup) -> str | None:
    data01 = soup.select_one(".RaceData01")
    if not isinstance(data01, Tag):
        return None
    match = _DIRECTION.search(data01.get_text(" ", strip=True))
    if match is None:
        return None
    return match.group(1)


def nar_age_condition(soup: BeautifulSoup) -> str | None:
    data02 = soup.select_one(".RaceData02")
    if not isinstance(data02, Tag):
        return None
    for span in data02.find_all("span"):
        if not isinstance(span, Tag):
            continue
        text = " ".join(span.get_text(" ", strip=True).split())
        if "歳" in text and "頭" not in text and "賞金" not in text and "回" not in text:
            return text
    return None


def nar_entry_count(soup: BeautifulSoup) -> int | None:
    data02 = soup.select_one(".RaceData02")
    if not isinstance(data02, Tag):
        return None
    match = re.search(r"(\d+)\s*頭", data02.get_text(" ", strip=True))
    if match is None:
        return None
    return int(match.group(1))


def unpublished_bias(*, blocked_reason: str | None = None) -> TrackBias:
    """NAR does not publish JRA inside/outside or pace labels."""
    reason = blocked_reason if blocked_reason in {"captcha", "challenge", "login", "http_403", "http_429"} else None
    return TrackBias(
        inside_outside=None,
        pace_bias=None,
        source=None,
        data_sufficiency="unavailable",
        blocked_reason=reason,  # type: ignore[arg-type]
        warning=NAR_BIAS_UNPUBLISHED,
    )


class NarScraper(NetkeibaScraper):
    """Public NAR pages. No login and no JRA checks."""

    BASE_URL = NAR_BASE_URL
    VENUE_CODES = dict(NAR_VENUE_CODES)

    def __init__(
        self,
        http_client: HTTPClient | None = None,
        *,
        headless_render: Callable[[str], str] | Literal["auto", "off"] = "auto",
        fetch_mode: Literal["html", "headless", "auto"] = "html",
    ):
        super().__init__(http_client or nar_client(), headless_render=headless_render)
        self.fetch_mode = fetch_mode if fetch_mode in {"html", "headless", "auto"} else "html"
        self._headless_transport: HeadlessTransport | None = None

    def _document_client(self) -> object:
        if self.fetch_mode == "headless":
            if self._headless_transport is None:
                self._headless_transport = HeadlessTransport(
                    self.http_client,
                    mode_of=lambda: "headless",
                )
            self._active_client = self._headless_transport
            return self._headless_transport
        self._active_client = self.http_client
        return self.http_client

    def _document_render(self) -> Callable[[str], str] | Literal["auto", "off"]:
        # headless mode already fetched through the browser. html skips it.
        # auto keeps HTML, then embedded JSON, then a same-site URL, then headless.
        if self.fetch_mode in {"html", "headless"}:
            return "off"
        return self._headless_render

    def _fetch_site(self) -> str:
        return "nar"

    def _page_encoding(self) -> str | None:
        # Let the response charset, EUC-JP, and cp932 decide. Do not force UTF-8.
        return None

    def _venue_requested_by_race_id(self, race_id: str) -> tuple[str | None, str | None]:
        parsed = parse_race_id(race_id)
        if parsed.kind == "nar" and parsed.venue_code in self.VENUE_CODES:
            return parsed.venue_code, parsed.venue
        return None, None

    def _extract_date_from_race_id(self, race_id: str) -> date | None:
        parsed = parse_race_id(race_id)
        if parsed.kind == "nar":
            return parsed.race_date
        return None

    def _parse_race_info(self, soup: BeautifulSoup, race_id: str) -> Race | None:
        label, raw_class = nar_class_fields(soup)
        grade = nar_grade_icon(soup)
        race = super()._parse_race_info(soup, race_id)
        if race is None:
            return None
        page_date = self._settled_race_date(soup)
        name = self._settled_race_name(soup)
        raw, normalized = going_from_soup(soup)
        stamp = race.post_time_fetched_at or tokyo_now()
        source = self._page_source()
        updates: dict[str, object] = {
            "track_bias": unpublished_bias(),
        }
        if page_date is not None:
            updates["race_date"] = page_date
        if name:
            updates["race_name"] = name
        if normalized is not None:
            updates["track_condition"] = normalized
            updates["track_condition_raw"] = raw
            updates["track_condition_source"] = source
            updates["track_condition_fetched_at"] = stamp
        if race.post_time:
            updates["post_time_source"] = source
        if label:
            updates["race_class"] = label
        if raw_class:
            updates["race_class_raw"] = raw_class
        if grade:
            updates["race_grade"] = grade
        direction = nar_direction(soup)
        if direction:
            updates["direction"] = direction
        age = nar_age_condition(soup)
        if age:
            updates["age_condition"] = age
        count = nar_entry_count(soup)
        if count is not None:
            updates["entry_count"] = count
        return race.model_copy(update=updates)

    def _settled_header(self, soup: BeautifulSoup) -> _SettledHeader:
        label, raw_class = nar_class_fields(soup)
        grade = nar_grade_icon(soup)
        header = super()._settled_header(soup)
        raw, normalized = going_from_soup(soup)
        if normalized is not None:
            header.track_condition = normalized
        header.track_condition_raw = raw
        if label:
            header.race_class = label
        header.race_class_raw = raw_class
        header.race_grade = grade
        return header

    def _settled_race_name(self, soup: BeautifulSoup) -> str | None:
        """NAR prints the name on ``div.RaceName``, not ``h1.RaceName``."""
        named = super()._settled_race_name(soup)
        if named:
            return named
        node = soup.select_one(".RaceList_Item02 .RaceName") or soup.select_one("div.RaceName")
        if not isinstance(node, Tag):
            return None
        # Copy so stripping the grade icon does not remove it from the live document.
        fragment = BeautifulSoup(str(node), "lxml")
        for icon in fragment.select(".Icon_GradeType"):
            icon.extract()
        return _optional_text(fragment.get_text())

    def _page_source(self) -> str:
        client = self._active_client
        if getattr(client, "used_headless", False):
            return "headless"
        return "nar_html"

    def _finish_settled(
        self, settled: SettledRaceResult, header: _SettledHeader
    ) -> SettledRaceResult:
        """Keep the NAR payout table. Do not open the JRA payout list."""
        note = page_mismatch_warning(
            settled.race_id,
            venue=header.venue,
            race_number=header.race_number,
            race_date=header.race_date,
        )
        update: dict[str, object] = {}
        if header.track_condition_raw:
            update["track_condition_raw"] = header.track_condition_raw
        if header.race_class:
            update["race_class"] = header.race_class
        if header.race_class_raw:
            update["race_class_raw"] = header.race_class_raw
        if header.race_grade:
            update["race_grade"] = header.race_grade
        if header.race_name:
            update["race_name"] = header.race_name
        if note:
            update["warning"] = _join_warnings(settled.warning, note)
        source = self._page_source()
        if source == "headless" and settled.source and "nar_html" in settled.source:
            update["source"] = settled.source.replace("nar_html", "headless")
        elif settled.source is None and settled.results:
            update["source"] = source
        if not update:
            return settled
        return settled.model_copy(update=update)

    def get_race_card(self, race_id: str) -> RaceCard | None:
        card = super().get_race_card(race_id)
        loaded = self._last_loaded
        if card is None:
            return self._empty_card(race_id, loaded)
        note = page_mismatch_warning(
            race_id,
            venue=card.race.venue,
            race_number=card.race.race_number,
            race_date=card.race.race_date,
        )
        warning = join_warnings(card.warning, note)
        source = self._page_source()
        race = card.race
        if source == "headless":
            race = race.model_copy(
                update={
                    "post_time_source": "headless" if race.post_time else None,
                    "track_condition_source": "headless" if race.track_condition else None,
                }
            )
            entries = [
                entry.model_copy(update={"source": "headless"})
                if entry.source == "nar_html"
                else entry
                for entry in card.entries
            ]
            card = card.model_copy(update={"race": race, "entries": entries})
        if warning != card.warning:
            card = card.model_copy(update={"warning": warning})
        transport_note = getattr(self._active_client, "fallback_warning", None)
        if transport_note:
            card = card.model_copy(
                update={"warning": join_warnings(card.warning, transport_note)}
            )
        return card

    def _empty_card(self, race_id: str, loaded: FallbackFetch | None) -> RaceCard:
        parsed = parse_race_id(race_id)
        warning = NAR_CARD_FETCH_FAILED
        blocked = None
        http_status = None
        if loaded is not None and loaded.status == "blocked":
            warning = loaded.warning or warning
            blocked = loaded.blocked_reason
            http_status = loaded.http_status
        elif loaded is not None and loaded.warning:
            warning = loaded.warning
        venue = parsed.venue if parsed.kind == "nar" and parsed.venue else "不明"
        race_number = parsed.race_number if parsed.race_number else 1
        race_date = parsed.race_date or date(1970, 1, 1)
        if parsed.kind != "nar":
            warning = join_warnings("race id was not a NAR id", warning)
        race = Race(
            race_id=race_id,
            race_name="",
            race_number=race_number,
            race_date=race_date,
            venue=venue,
            venue_code=parsed.venue_code if parsed.kind == "nar" else None,
            distance=0,
            track_type="不明",
            track_bias=unpublished_bias(blocked_reason=blocked),
        )
        return RaceCard(
            race=race,
            entries=[],
            warning=warning,
            http_status=http_status if http_status in {401, 403, 429} else None,
            blocked_reason=blocked,  # type: ignore[arg-type]
        )

    def track_for_race(self, race_id: str) -> TrackInfo:
        """馬場 from the race header. Cushion and moisture stay null."""
        if not race_id:
            return empty_track_info("nar", NAR_TRACK_NEEDS_RACE)
        card = self.get_race_card(race_id)
        loaded = self._last_loaded
        if card is None:
            return empty_track_info("nar", NAR_CARD_FETCH_FAILED)
        if loaded is not None and loaded.status == "blocked" and not loaded.pages:
            info = empty_track_info("nar", loaded.warning or NAR_CARD_FETCH_FAILED)
            return info.model_copy(
                update={
                    "blocked_reason": loaded.blocked_reason,
                    "http_status": loaded.http_status if loaded.http_status in {401, 403, 429} else None,
                    "login_required": loaded.login_required,
                }
            )
        return _track_from_card(card)


def _track_from_card(card: RaceCard) -> TrackInfo:
    race = card.race
    going = race.track_condition if race.track_condition in {"良", "稍重", "重", "不良"} else None
    condition = TrackCondition.from_string(going) if going else TrackCondition.UNKNOWN
    course = None
    if race.track_type in {"芝", "ダート"} and (going or race.track_condition_source):
        course = CourseInfo(
            course_type=CourseType.TURF if race.track_type == "芝" else CourseType.DIRT,
            condition=condition,
            condition_source=race.track_condition_source,
            condition_fetched_at=race.track_condition_fetched_at,
        )
    weather = Weather.from_string(race.weather or "")
    notes = [NAR_NO_CUSHION]
    if going is None:
        notes.insert(0, NAR_GOING_ABSENT)
    meeting: datetime | None = None
    if race.race_date is not None and race.venue != "不明":
        meeting = datetime(
            race.race_date.year,
            race.race_date.month,
            race.race_date.day,
            tzinfo=TOKYO,
        )
    return TrackInfo(
        racecourse=race.venue if race.venue and race.venue != "不明" else None,
        date=meeting,
        weather=weather,
        weather_source=race.track_condition_source if race.weather else None,
        weather_fetched_at=race.track_condition_fetched_at if race.weather else None,
        turf=course if race.track_type == "芝" else None,
        dirt=course if race.track_type == "ダート" else None,
        source="nar",
        post_time=race.post_time,
        post_time_source=race.post_time_source,
        post_time_fetched_at=race.post_time_fetched_at,
        warning=join_warnings(*notes),
        scraped_at=race.track_condition_fetched_at or tokyo_now(),
    )
