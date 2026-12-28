"""netkeiba の中間の調教（oikiri.html）だけを解析する。

実ページは未検証。合成 HTML で解析し、値はページにあるものだけを使う。
ログイン処理は書かない。拒否のあと別の手段では取り直さない。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlencode

from bs4 import BeautifulSoup

from backend.datalab.ids import netkeiba_id_from_race_code, race_code_from_parts
from backend.models.training import TrainingSplit, Workout
from backend.scrapers.jra_gate import GATE_EXCEPTIONS, raise_if_gate
from backend.scrapers.page_fallback import page_block_reason
from backend.scrapers.race_ids import parse_race_id
from backend.utils.egress import EgressProof, live_allows_netkeiba
from backend.utils.host_policy import NETKEIBA_OIKIRI_ORIGIN, ResponseRefused, state_dir

OIKIRI_PATH = "/race/oikiri.html"


class Fetch(Protocol):
    def get(
        self,
        url: str,
        params: dict | None = None,
        headers: dict | None = None,
        encoding: str | None = None,
    ) -> str: ...


@dataclass
class TrainingFetch:
    """1 レース分。``requests`` はこの呼び出しが送った本数。"""

    status: str
    reason: str | None
    by_horse: dict[str, list[Workout]] = field(default_factory=dict)
    requests: int = 0


def oikiri_url(
    race_id: str,
    *,
    kai: int | None = None,
    day_number: int | None = None,
    race_date: date | None = None,
) -> str | None:
    """netkeiba 形式の 12 桁を、手元の開催情報から組む。netkeiba には聞かない。"""
    body = _netkeiba_race_id(race_id, kai=kai, day_number=day_number, race_date=race_date)
    if body is None:
        return None
    query = urlencode({"race_id": body, "type": "1"})
    return f"{NETKEIBA_OIKIRI_ORIGIN}{OIKIRI_PATH}?{query}"


def parse_oikiri_html(html: str) -> TrainingFetch:
    """合成 fixture の表を読む。表が無ければ ``parse_error``。無い欄は null。"""
    if is_login_page(html):
        return TrainingFetch("login_required", "login_required")
    if is_blocked_page(html):
        return TrainingFetch("stopped", "captcha")
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one("table.OikiriAll")
    if table is None:
        return TrainingFetch("parse_error", "parse_error")
    by_horse: dict[str, list[Workout]] = {}
    for horse in table.select("tr.Horse"):
        name_cell = horse.select_one(".HorseName")
        name = name_cell.get_text(strip=True) if name_cell is not None else ""
        if not name:
            continue
        workouts: list[Workout] = []
        for node in horse.select(".Workout"):
            built = _workout_from_node(node)
            if built is not None:
                workouts.append(built)
        by_horse[name] = workouts
    if not by_horse:
        return TrainingFetch("parse_error", "parse_error")
    return TrainingFetch("ok", None, by_horse)


def is_login_page(html: str) -> bool:
    """ログインへ飛ばされたページ。ログイン処理はしない。"""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title is not None else ""
    if "ログイン" in title:
        return True
    for form in soup.select("form"):
        action = str(form.get("action") or "")
        if "login" in action.casefold():
            return True
    return False


_SHORT_BLOCK_MARKERS = (
    "captcha",
    "キャプチャ",
    "画像認証",
    "ロボットではありません",
    "unusual traffic",
    "access denied",
    "アクセスが拒否",
)


def is_blocked_page(html: str) -> bool:
    """ブロックページ。題名・見出し・チャレンジ用の印を見る。

    通常の調教表があるページでは、馬名、コメント、通常スクリプトの
    ``captcha`` や ``challenge`` だけでは止めない。調教表が無いページは、
    題名・見出しに印が無く本文が 80 文字を超えていても、拒否・captcha・
    reCAPTCHA の印があれば止める。大文字小文字は区別しない。
    """
    soup = BeautifulSoup(html or "", "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title is not None else ""
    heading = ""
    h1 = soup.find("h1")
    if h1 is not None:
        heading = h1.get_text(" ", strip=True)
    if _short_block_label(title) or _short_block_label(heading):
        return True
    reason = page_block_reason(html)
    if soup.select_one("table.OikiriAll") is not None:
        return reason == "challenge"
    if reason in {"captcha", "challenge", "http_403"}:
        return True
    if _has_recaptcha(soup):
        return True
    for script in soup.find_all("script"):
        script.decompose()
    text = soup.get_text(" ", strip=True)
    return _short_block_label(text)


def _has_recaptcha(soup: BeautifulSoup) -> bool:
    if soup.select_one(".g-recaptcha, #g-recaptcha, iframe[src*='recaptcha']") is not None:
        return True
    for iframe in soup.find_all("iframe"):
        blob = " ".join(
            str(iframe.get(attr) or "") for attr in ("src", "title", "name", "id", "class")
        ).casefold()
        if "recaptcha" in blob:
            return True
    return False


def _short_block_label(label: str) -> bool:
    compact = " ".join(label.split()).casefold()
    if not compact:
        return False
    return any(marker in compact for marker in _SHORT_BLOCK_MARKERS)


def fetch_oikiri(
    race_id: str,
    *,
    kai: int | None,
    day_number: int | None,
    race_date: date | None,
    proof: EgressProof | None,
    fetch: Fetch,
    now: datetime,
) -> TrainingFetch:
    """送る直前に、この ``fetch`` の回線で ASN を確かめる。ファイルの proof は使わない。"""
    del proof
    url = oikiri_url(race_id, kai=kai, day_number=day_number, race_date=race_date)
    if url is None:
        return TrainingFetch("parse_error", "race_id")
    cached = _read_cache(_cache_id(race_id, kai=kai, day_number=day_number, race_date=race_date))
    if cached is not None:
        return TrainingFetch("ok", None, cached, 0)
    decision = live_allows_netkeiba(fetch, now=now)
    if not decision.allowed:
        return TrainingFetch("stopped", decision.reason or "egress_not_allowed")
    try:
        html = fetch.get(url)
    except ResponseRefused as exc:
        if exc.status == 401:
            return TrainingFetch("login_required", "login_required", requests=1)
        return TrainingFetch("stopped", exc.reason or "stopped", requests=1)
    except GATE_EXCEPTIONS:
        raise
    except Exception as exc:
        raise_if_gate(exc)
        return TrainingFetch("parse_error", "fetch_failed", requests=1)
    parsed = parse_oikiri_html(html)
    parsed.requests = 1
    if parsed.status == "ok":
        _write_cache(
            _cache_id(race_id, kai=kai, day_number=day_number, race_date=race_date), parsed.by_horse
        )
    return parsed


def import_oikiri(
    race_id: str,
    page: Path,
    *,
    kai: int | None,
    day_number: int | None,
    race_date: date | None,
    proof: EgressProof | None,
    now: datetime,
) -> TrainingFetch:
    """保存した HTML を解析する。ネットワークには出ない。proof は使わない。"""
    del proof, now
    try:
        html = page.read_text(encoding="utf-8")
    except OSError:
        return TrainingFetch("parse_error", "parse_error")
    parsed = parse_oikiri_html(html)
    if parsed.status == "ok":
        _write_cache(
            _cache_id(race_id, kai=kai, day_number=day_number, race_date=race_date), parsed.by_horse
        )
    return parsed


def _netkeiba_race_id(
    race_id: str,
    *,
    kai: int | None,
    day_number: int | None,
    race_date: date | None,
) -> str | None:
    parsed = parse_race_id(race_id)
    if parsed.kind == "netkeiba":
        return race_id[:12]
    if parsed.kind != "project":
        return None
    code = race_code_from_parts(
        race_date=race_date or parsed.race_date,
        venue_code=parsed.venue_code,
        kai=kai,
        nichime=day_number,
        race_no=parsed.race_number,
    )
    if code is None:
        return None
    return netkeiba_id_from_race_code(code)


def _cache_id(
    race_id: str,
    *,
    kai: int | None,
    day_number: int | None,
    race_date: date | None,
) -> str | None:
    return _netkeiba_race_id(race_id, kai=kai, day_number=day_number, race_date=race_date)


def _workout_from_node(node) -> Workout | None:
    raw_date = str(node.get("data-date") or "")
    clock = str(node.get("data-time") or "").strip()
    course = str(node.get("data-course") or "").strip()
    distance = str(node.get("data-distance") or "").strip()
    if not raw_date or not clock or not course:
        return None
    try:
        raced = date.fromisoformat(raw_date)
    except ValueError:
        return None
    splits: list[TrainingSplit] = []
    for split in node.select(".Split"):
        label = str(split.get("data-label") or "").strip()
        value = split.get_text(strip=True)
        if label and value:
            splits.append(TrainingSplit(label=label, time=value))
    final = node.get("data-final")
    return Workout(
        date=raced,
        course=course,
        distance=distance or None,
        time=clock,
        rider=_text(node, ".Rider"),
        gait=_text(node, ".Gait"),
        comment=_text(node, ".Comment"),
        partner_note=_text(node, ".Partner"),
        final_workout=True if final == "1" else None,
        splits=splits,
        source="netkeiba",
    )


def _text(node, selector: str) -> str | None:
    found = node.select_one(selector)
    if found is None:
        return None
    text = found.get_text(strip=True)
    return text or None


def _cache_path(race_key: str) -> Path:
    return state_dir() / "training_cache" / f"{race_key}.json"


def _read_cache(race_key: str | None) -> dict[str, list[Workout]] | None:
    if race_key is None:
        return None
    path = _cache_path(race_key)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    loaded: dict[str, list[Workout]] = {}
    for name, rows in raw.items():
        if not isinstance(rows, list):
            continue
        loaded[str(name)] = [Workout.model_validate(row) for row in rows]
    return loaded


def _write_cache(race_key: str | None, by_horse: dict[str, list[Workout]]) -> None:
    if race_key is None:
        return
    path = _cache_path(race_key)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        name: [row.model_dump(mode="json") for row in rows] for name, rows in by_horse.items()
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
