"""スナップショットから確定結果・払戻・過去最終オッズを読む。

``results_as_of`` 以前だけ。``data_kubun`` は確定の値だけを採用する。
任意の表が無い、または空のときは欠損として扱い、落とさない。
値はスナップショットでは正規化済み。生の固定長が残っていれば ``convert`` で揃える。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from backend.datalab.codes import (
    going_for_surface,
    is_confirmed_data_kubun,
    is_final_odds_data_kubun,
    is_payout_data_kubun,
    track_parts,
    weather_name,
)
from backend.datalab.convert import (
    parse_body_weight,
    parse_body_weight_diff,
    parse_last_3f,
    parse_last_4f,
    parse_place,
    parse_time,
    parse_time_sa,
    parse_weight_carried,
    parse_win_odds,
    passing_order,
    strip_fullwidth,
)
from backend.datalab.ids import (
    netkeiba_id_from_race_code,
    parse_race_code,
    project_id_from_race_code,
    race_key,
)
from backend.datalab.snapshot import DatalabReader
from backend.models.race import RacePayout, SettledFinisher, SettledRaceResult
from backend.scrapers.race_ids import parse_project_race_id, parse_race_id
from backend.utils.date_utils import tokyo_now

SOURCE_SNAPSHOT = "datalab"
PAYOUT_TABLES = ("payouts", "haraimodoshi", "harai")
ODDS_TABLES = ("final_win_odds", "odds1_tansho", "odds_tansho")
_STATUS = {
    "取消": "scratched",
    "除外": "excluded",
    "中止": "did_not_finish",
    "失格": "disqualified",
}
_BET_TYPES = {
    "tansho": "単勝",
    "fukusho": "複勝",
    "wakuren": "枠連",
    "umaren": "馬連",
    "wide": "ワイド",
    "umatan": "馬単",
    "sanrenpuku": "3連複",
    "sanrentan": "3連単",
    "単勝": "単勝",
    "複勝": "複勝",
    "枠連": "枠連",
    "馬連": "馬連",
    "ワイド": "ワイド",
    "馬単": "馬単",
    "3連複": "3連複",
    "三連複": "3連複",
    "3連単": "3連単",
    "三連単": "3連単",
}


@dataclass
class SnapshotRace:
    """1 レース分。払戻と最終オッズは表が無いとき空。"""

    race_code: str
    race_key: str
    race_id: str
    race_date: date
    venue_code: str | None
    venue: str | None
    race_no: int | None
    kai: int | None
    nichime: int | None
    runs: list[dict[str, object]] = field(default_factory=list)
    payouts: list[RacePayout] = field(default_factory=list)
    win_odds: dict[int, tuple[float | None, int | None]] = field(default_factory=dict)
    payouts_available: bool = False
    odds_available: bool = False


def read_snapshot_races(
    reader: DatalabReader,
    *,
    as_of: date | None = None,
    on: date | None = None,
    venue: str | None = None,
) -> list[SnapshotRace]:
    """``results_as_of`` 以前、``as_of`` より前の確定レース。HTTP はしない。"""
    grouped = _confirmed_runs(reader, as_of=as_of, on=on, venue=venue)
    payouts, payouts_available = _read_payouts(reader, as_of=as_of)
    odds, odds_available = _read_final_odds(reader, as_of=as_of)
    races: list[SnapshotRace] = []
    for code, runs in grouped.items():
        race = _race_from_runs(code, runs)
        if race is None:
            continue
        race.payouts = payouts.get(code, [])
        race.win_odds = odds.get(code, {})
        race.payouts_available = payouts_available
        race.odds_available = odds_available
        races.append(race)
    races.sort(key=lambda item: (item.race_date, item.venue_code or "", item.race_no or 0))
    return races


def snapshot_race_ids(
    reader: DatalabReader,
    on: date,
    *,
    as_of: date | None = None,
    venue: str | None = None,
) -> list[str]:
    """その開催日の確定レース ID。境界日より後は空。"""
    if on > reader.results_as_of:
        return []
    if as_of is not None and on >= as_of:
        return []
    return [race.race_id for race in read_snapshot_races(reader, as_of=as_of, on=on, venue=venue)]


def find_snapshot_race(
    reader: DatalabReader,
    race_id: str,
    *,
    as_of: date | None = None,
) -> SnapshotRace | None:
    """race id に合う確定レース。無ければ ``None``。"""
    for race in read_snapshot_races(reader, as_of=as_of):
        if _id_matches(race, race_id):
            return race
    return None


def settled_from_snapshot(
    race: SnapshotRace,
    *,
    fetched_at: datetime | None = None,
    horse_names: dict[str, str] | None = None,
) -> SettledRaceResult:
    """スナップショットの確定走を ``SettledRaceResult`` にする。"""
    stamp = fetched_at or tokyo_now()
    names = horse_names or {}
    finishers = [
        _finisher_from_run(row, names, race.win_odds, stamp) for row in _ordered_runs(race.runs)
    ]
    field_size = _as_int(race.runs[0].get("field_size")) if race.runs else None
    complete = _is_complete(finishers, field_size)
    warning = None
    if not race.payouts_available:
        warning = "snapshot payouts unavailable"
    elif not race.payouts:
        warning = "snapshot payouts missing"
    if not race.odds_available:
        extra = "snapshot final odds unavailable"
        warning = extra if warning is None else f"{warning}; {extra}"
    first = race.runs[0] if race.runs else {}
    last_4f = _as_float(first.get("last_4f"))
    return SettledRaceResult(
        race_id=race.race_id,
        race_name=_as_str(first.get("race_name")),
        race_date=race.race_date,
        venue=race.venue,
        distance=_as_int(first.get("distance")),
        track_type=_as_str(first.get("track_type")),
        track_condition=_as_str(first.get("going")),
        weather=_as_str(first.get("weather")),
        race_class=_as_str(first.get("class_name")),
        race_grade=_as_str(first.get("grade")),
        entry_count=field_size,
        race_last_4f=None if last_4f is None else f"{last_4f:.1f}",
        fetched_at=stamp,
        source=SOURCE_SNAPSHOT,
        complete=complete,
        result_phase="confirmed" if finishers else None,
        results=finishers,
        payouts=list(race.payouts),
        warning=warning,
    )


def horse_names(reader: DatalabReader) -> dict[str, str]:
    """登録番号 → 馬名。"""
    return {
        ketto: str(row["name"])
        for ketto, row in reader.all_horses().items()
        if row.get("name")
    }


def race_date_from_id(race_id: str) -> date | None:
    """プロジェクト形式の開催日。netkeiba 形式は日付を持たない。

    月が 01〜10・日が 01〜06 でも、妥当な ``YYYYMMDD`` ならプロジェクト形式として読む。
    """
    project = parse_project_race_id(race_id)
    if project is not None:
        return project.race_date
    parsed = parse_race_id(race_id)
    return parsed.race_date


def convert_raw_run(row: dict[str, object]) -> dict[str, object]:
    """生の RA/SE らしい値を、スナップショットと同じ単位へ揃える。既に正規ならそのまま。"""
    converted = dict(row)
    converted["win_odds"] = _odds_value(row.get("win_odds") if "win_odds" in row else row.get("tansho_odds"))
    converted["weight_carried"] = _weight_value(
        row.get("weight_carried") if "weight_carried" in row else row.get("futan_juryo")
    )
    converted["body_weight"] = _body_value(
        row.get("body_weight") if "body_weight" in row else row.get("bataiju")
    )
    if "zogen_fugo" in row or "zogen_sa" in row:
        converted["body_weight_diff"] = parse_body_weight_diff(row.get("zogen_fugo"), row.get("zogen_sa"))
    converted["finish_time"] = _time_value(
        row.get("finish_time") if "finish_time" in row else row.get("soha_time")
    )
    converted["margin"] = _margin_value(row.get("margin") if "margin" in row else row.get("time_sa"))
    converted["last_3f"] = _furlong_value(
        row.get("last_3f") if "last_3f" in row else row.get("kohan_3f"), parse_last_3f
    )
    converted["last_4f"] = _furlong_value(
        row.get("last_4f") if "last_4f" in row else row.get("kohan_4f"), parse_last_4f
    )
    if row.get("finish_order") is None and row.get("kakutei_chakujun") is not None:
        converted["finish_order"] = parse_place(row.get("kakutei_chakujun"))
    if row.get("umaban") is None:
        converted["umaban"] = parse_place(row.get("umaban"))
    surface, direction = track_parts(row.get("track_code"))
    if converted.get("track_type") is None and surface is not None:
        converted["track_type"] = surface
    if converted.get("direction") is None and direction is not None:
        converted["direction"] = direction
    if converted.get("going") is None and (
        "shiba_babajotai_code" in row or "dirt_babajotai_code" in row
    ):
        converted["going"] = going_for_surface(
            converted.get("track_type") if isinstance(converted.get("track_type"), str) else surface,
            row.get("shiba_babajotai_code"),
            row.get("dirt_babajotai_code"),
        )
    if converted.get("weather") is None and row.get("tenko_code") is not None:
        converted["weather"] = weather_name(row.get("tenko_code"))
    return converted


def _confirmed_runs(
    reader: DatalabReader,
    *,
    as_of: date | None,
    on: date | None,
    venue: str | None,
) -> dict[str, list[dict[str, object]]]:
    grouped: dict[str, list[dict[str, object]]] = {}
    cutoff = reader.results_as_of
    if as_of is not None:
        cutoff = min(cutoff, as_of - _one_day())
    rows = reader.fetch_table("runs")
    for raw in rows:
        if not is_confirmed_data_kubun(raw.get("data_kubun")):
            continue
        raced = _as_date(raw.get("race_date"))
        if raced is None or raced > reader.results_as_of or raced > cutoff:
            continue
        if on is not None and raced != on:
            continue
        if venue is not None and raw.get("venue") not in {venue, None} and raw.get("venue") != venue:
            continue
        if venue is not None and str(raw.get("venue") or "") != venue:
            continue
        code = strip_fullwidth(raw.get("race_code"))
        if not code:
            continue
        grouped.setdefault(code, []).append(convert_raw_run(raw))
    return grouped


def _one_day():
    from datetime import timedelta

    return timedelta(days=1)


def _read_payouts(
    reader: DatalabReader, *, as_of: date | None
) -> tuple[dict[str, list[RacePayout]], bool]:
    table = _first_table(reader, PAYOUT_TABLES)
    if table is None:
        return {}, False
    rows = reader.fetch_table(table)
    if not rows:
        return {}, True
    grouped: dict[str, list[RacePayout]] = {}
    stamp = tokyo_now()
    for raw in rows:
        if not is_payout_data_kubun(raw.get("data_kubun")):
            continue
        raced = _row_date(raw)
        if raced is None or raced > reader.results_as_of:
            continue
        if as_of is not None and raced >= as_of:
            continue
        code = strip_fullwidth(raw.get("race_code"))
        if not code:
            continue
        grouped.setdefault(code, []).extend(_payouts_from_row(raw, stamp))
    return grouped, True


def _read_final_odds(
    reader: DatalabReader, *, as_of: date | None
) -> tuple[dict[str, dict[int, tuple[float | None, int | None]]], bool]:
    table = _first_table(reader, ODDS_TABLES)
    if table is None:
        return {}, False
    rows = reader.fetch_table(table)
    if not rows:
        return {}, True
    grouped: dict[str, dict[int, tuple[float | None, int | None]]] = {}
    for raw in rows:
        if not is_final_odds_data_kubun(raw.get("data_kubun")):
            continue
        raced = _row_date(raw)
        if raced is None or raced > reader.results_as_of:
            continue
        if as_of is not None and raced >= as_of:
            continue
        code = strip_fullwidth(raw.get("race_code"))
        umaban = _as_int(raw.get("umaban") if raw.get("umaban") is not None else raw.get("horse_number"))
        if not code or umaban is None:
            continue
        odds = _odds_value(raw.get("win_odds") if raw.get("win_odds") is not None else raw.get("odds"))
        ninki = _as_int(
            raw.get("popularity") if raw.get("popularity") is not None else raw.get("ninki")
        )
        grouped.setdefault(code, {})[umaban] = (odds, ninki)
    return grouped, True


def _first_table(reader: DatalabReader, names: tuple[str, ...]) -> str | None:
    for name in names:
        if reader.has_table(name):
            return name
    return None


def _race_from_runs(code: str, runs: list[dict[str, object]]) -> SnapshotRace | None:
    first = runs[0]
    raced = _as_date(first.get("race_date"))
    venue_code = _as_str(first.get("venue_code"))
    race_no = _as_int(first.get("race_no"))
    key = race_key(raced, venue_code, race_no)
    race_id = project_id_from_race_code(code) or (key if key is not None else None)
    if raced is None or key is None or race_id is None:
        return None
    return SnapshotRace(
        race_code=code,
        race_key=key,
        race_id=race_id,
        race_date=raced,
        venue_code=venue_code,
        venue=_as_str(first.get("venue")),
        race_no=race_no,
        kai=_as_int(first.get("kai")),
        nichime=_as_int(first.get("nichime")),
        runs=runs,
    )


def _id_matches(race: SnapshotRace, race_id: str) -> bool:
    if race_id in {race.race_id, race.race_key, race.race_code}:
        return True
    project = parse_project_race_id(race_id)
    if project is not None:
        return (
            project.race_date == race.race_date
            and project.venue_code == race.venue_code
            and project.race_number == race.race_no
        )
    parsed = parse_race_id(race_id)
    if parsed.kind == "project":
        return (
            parsed.race_date == race.race_date
            and parsed.venue_code == race.venue_code
            and parsed.race_number == race.race_no
        )
    if parsed.kind == "netkeiba":
        return (
            parsed.venue_code == race.venue_code
            and parsed.kai == race.kai
            and parsed.day_number == race.nichime
            and parsed.race_number == race.race_no
            and (parsed.year is None or parsed.year == race.race_date.year)
        )
    other = netkeiba_id_from_race_code(race.race_code)
    return other == race_id


def _ordered_runs(runs: list[dict[str, object]]) -> list[dict[str, object]]:
    def key(row: dict[str, object]) -> tuple[int, int]:
        order = _as_int(row.get("finish_order"))
        umaban = _as_int(row.get("umaban")) or 0
        return (order if order is not None else 99, umaban)

    return sorted(runs, key=key)


def _finisher_from_run(
    row: dict[str, object],
    names: dict[str, str],
    odds_map: dict[int, tuple[float | None, int | None]],
    stamp: datetime,
) -> SettledFinisher:
    abnormal = _as_str(row.get("abnormal"))
    status = _STATUS.get(abnormal or "", "finished" if abnormal in {None, "正常"} else "unknown")
    rank = None if status != "finished" else _as_int(row.get("finish_order"))
    if status == "finished" and rank is None:
        status = "unknown"
    umaban = _as_int(row.get("umaban"))
    odds = _as_float(row.get("win_odds"))
    popularity = _as_int(row.get("popularity"))
    if umaban is not None and umaban in odds_map:
        mapped_odds, mapped_ninki = odds_map[umaban]
        if mapped_odds is not None:
            odds = mapped_odds
        if mapped_ninki is not None:
            popularity = mapped_ninki
    ketto = strip_fullwidth(row.get("ketto_toroku_bango"))
    corners = passing_order(row.get("corner1"), row.get("corner2"), row.get("corner3"), row.get("corner4"))
    return SettledFinisher(
        rank=rank,
        status=status,  # type: ignore[arg-type]
        status_label=None if status == "finished" else abnormal,
        bracket_number=_as_int(row.get("wakuban")),
        horse_number=umaban,
        horse_name=names.get(ketto) or _as_str(row.get("horse_name")),
        horse_id=ketto or None,
        weight=_as_float(row.get("weight_carried")),
        jockey_name=_as_str(row.get("jockey")),
        finish_time=_as_str(row.get("finish_time")),
        margin=_as_str(row.get("margin")),
        last_3f=_as_float(row.get("last_3f")),
        popularity=popularity,
        odds=odds,
        passing_order=corners,
        horse_weight=_as_int(row.get("body_weight")),
        horse_weight_diff=_as_int(row.get("body_weight_diff")),
        source="datalab",
        fetched_at=stamp,
    )


def _is_complete(finishers: list[SettledFinisher], field_size: int | None) -> bool:
    if not finishers or any(row.status is None for row in finishers):
        return False
    ran = [row for row in finishers if row.status not in {"scratched", "excluded"}]
    if field_size is None:
        return bool(ran)
    skipped = sum(1 for row in finishers if row.status in {"scratched", "excluded"})
    return len(ran) == field_size - skipped


def _payouts_from_row(raw: dict[str, object], stamp: datetime) -> list[RacePayout]:
    if raw.get("bet_type") is not None and raw.get("combination") is not None:
        payout = _yen(raw.get("payout") if raw.get("payout") is not None else raw.get("haraimodoshi"))
        bet = _BET_TYPES.get(strip_fullwidth(raw.get("bet_type")), strip_fullwidth(raw.get("bet_type")))
        combo = strip_fullwidth(raw.get("combination"))
        if payout is None or not bet or not combo:
            return []
        return [
            RacePayout(
                bet_type=bet,
                combination=combo,
                payout=payout,
                popularity=_as_int(raw.get("popularity") if raw.get("popularity") is not None else raw.get("ninki")),
                source=SOURCE_SNAPSHOT,
                fetched_at=stamp,
            )
        ]
    found: list[RacePayout] = []
    for prefix, bet in (
        ("tansho", "単勝"),
        ("fukusho", "複勝"),
        ("wakuren", "枠連"),
        ("umaren", "馬連"),
        ("wide", "ワイド"),
        ("umatan", "馬単"),
        ("sanrenpuku", "3連複"),
        ("sanrentan", "3連単"),
    ):
        for index in range(1, 4):
            combo = strip_fullwidth(
                raw.get(f"{prefix}_umaban_{index}")
                or raw.get(f"{prefix}_kumiban_{index}")
                or raw.get(f"{prefix}{index}_kumiban")
            )
            amount = _yen(
                raw.get(f"{prefix}_haraimodoshi_{index}")
                or raw.get(f"{prefix}{index}_haraimodoshikin")
            )
            if not combo or amount is None:
                continue
            found.append(
                RacePayout(
                    bet_type=bet,
                    combination=_combo_text(combo),
                    payout=amount,
                    popularity=_as_int(raw.get(f"{prefix}_ninki_{index}")),
                    source=SOURCE_SNAPSHOT,
                    fetched_at=stamp,
                )
            )
    return found


def _combo_text(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) in {2, 4, 6} and "-" not in raw:
        parts = [str(int(digits[i : i + 2])) for i in range(0, len(digits), 2)]
        return "-".join(parts)
    return raw


def _yen(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = strip_fullwidth(raw).replace(",", "")
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _odds_value(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, float):
        return raw if raw > 0 else None
    if isinstance(raw, int):
        if raw >= 11 and raw == int(raw) and raw > 100:
            parsed = parse_win_odds(f"{raw:04d}" if raw < 10000 else str(raw))
            return parsed if parsed is not None else (raw / 10 if raw >= 11 else None)
        return float(raw) if raw > 0 else None
    text = strip_fullwidth(raw)
    if not text:
        return None
    if text.isdigit() and len(text) == 4:
        return parse_win_odds(text)
    try:
        value = float(text)
    except ValueError:
        return parse_win_odds(text)
    return value if value > 0 else None


def _weight_value(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, float):
        return raw
    if isinstance(raw, int) and raw < 100:
        return float(raw)
    parsed = parse_weight_carried(raw if not isinstance(raw, float) else None)
    if parsed is not None:
        return parsed
    try:
        return float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _body_value(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        if raw >= 999:
            return None
        return raw if raw >= 342 or raw == 0 else parse_body_weight(f"{raw:03d}")
    return parse_body_weight(raw)


def _time_value(raw: object) -> str | None:
    if raw is None or raw == "":
        return None
    text = strip_fullwidth(raw)
    if ":" in text:
        return text
    parsed = parse_time(text)
    return None if parsed is None else parsed[0]


def _margin_value(raw: object) -> str | None:
    if raw is None or raw == "":
        return None
    text = strip_fullwidth(raw)
    if "." in text:
        return text
    return parse_time_sa(text)


def _furlong_value(raw: object, parser) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, float):
        return raw
    if isinstance(raw, int) and raw < 100:
        return float(raw)
    parsed = parser(raw)
    if parsed is not None:
        return parsed
    try:
        return float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _row_date(raw: dict[str, object]) -> date | None:
    raced = _as_date(raw.get("race_date"))
    if raced is not None:
        return raced
    parts = parse_race_code(raw.get("race_code"))
    if parts is None:
        return None
    value = parts.get("race_date")
    return value if isinstance(value, date) else None


def _as_date(raw: object) -> date | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if raw is None or raw == "":
        return None
    text = str(raw)
    try:
        if len(text) == 8 and text.isdigit():
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _as_int(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = strip_fullwidth(raw)
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return int(text)
    try:
        return int(float(text))
    except ValueError:
        return None


def _as_float(raw: object) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    try:
        return float(strip_fullwidth(raw))
    except ValueError:
        return None


def _as_str(raw: object) -> str | None:
    text = strip_fullwidth(raw)
    return text or None
