"""SE+RA から産駒の道悪成績を集計する。JRA 公式ページは開かない。

対象は JRA 中央の平地だけ。芝は芝列、ダートはダ列。重と不良だけ。
RA と SE の ``data_kubun`` は確定の値だけ。取消・除外は出走に入れず、中止・失格は着外。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from backend.datalab.codes import (
    going_for_surface,
    ijo_disposition,
    is_confirmed_data_kubun,
    track_parts,
)
from backend.datalab.connection import date_from_race_code
from backend.datalab.convert import parse_place, strip_fullwidth
from backend.datalab.ids import normalize_registration
from backend.scrapers.race_ids import VENUE_CODES

SOURCE_ALL_PROGENY = "datalab_jra_all_progeny"
SOURCE_WITH_INCREMENT = "datalab_jra_all_progeny+official_after"
SOFT_GOINGS = frozenset({"重", "不良"})
FLAT_SURFACES = frozenset({"芝", "ダート"})
ROLES = ("sire", "damsire")
SCOPE_NOTE = (
    "JRA中央の全産駒。芝・ダートの重・不良。RA/SE とも data_kubun=7。"
    "取消・除外は出走に入れない。中止・失格は着外。"
)
SCOPE_NOTE_INCREMENT = SCOPE_NOTE + " results_as_of より後の蓄積確定結果を加算。"

_NEEDED = {
    "race_shosai": (
        "race_code",
        "data_kubun",
        "track_code",
        "shiba_babajotai_code",
        "dirt_babajotai_code",
        "kaisai_nen",
        "kaisai_gappi",
        "keibajo_code",
    ),
    "umagoto_race_joho": (
        "race_code",
        "ketto_toroku_bango",
        "data_kubun",
        "ijo_kubun_code",
        "nyusen_juni",
    ),
    "kyosoba_master2": (
        "ketto_toroku_bango",
        "ketto1_hanshoku_toroku_bango",
        "ketto5_hanshoku_toroku_bango",
    ),
}


class ProgenyGoingSourceError(Exception):
    """元 DB または SE+RA 互換 SQLite を集計できない。"""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason)


@dataclass
class SireGoingRow:
    """``sire_going`` 契約の1行。"""

    sire_no: str
    role: str
    surface: str
    going: str
    n1: int = 0
    n2: int = 0
    n3: int = 0
    n_out: int = 0
    starts: int = 0
    horses: int = 0
    as_of: date | None = None
    source: str = SOURCE_ALL_PROGENY
    scope_note: str = SCOPE_NOTE
    horse_ids: set[str] = field(default_factory=set, repr=False)

    def key(self) -> tuple[str, str, str, str]:
        return (self.sire_no, self.role, self.surface, self.going)

    def as_dict(self) -> dict[str, object]:
        return {
            "sire_no": self.sire_no,
            "role": self.role,
            "surface": self.surface,
            "going": self.going,
            "n1": self.n1,
            "n2": self.n2,
            "n3": self.n3,
            "n_out": self.n_out,
            "starts": self.starts,
            "horses": self.horses,
            "as_of": self.as_of,
            "source": self.source,
            "scope_note": self.scope_note,
        }


def breeding_no(value: object) -> str | None:
    """繁殖登録番号。空は ``None``。名前では同一視しない。"""
    text = strip_fullwidth(value)
    return text or None


def race_date_of(race_code: object, year: object = None, gappi: object = None) -> date | None:
    """開催日。``kaisai_nen`` + ``kaisai_gappi`` を優先し、無ければ ``race_code``。"""
    year_text = strip_fullwidth(year)
    gappi_text = strip_fullwidth(gappi)
    if (
        year_text.isdigit()
        and len(year_text) == 4
        and gappi_text.isdigit()
        and len(gappi_text) == 4
    ):
        try:
            return date(int(year_text), int(gappi_text[:2]), int(gappi_text[2:]))
        except ValueError:
            pass
    return date_from_race_code(race_code)


def venue_is_jra(code: object, race_code: object = None) -> bool:
    """中央の場コード 01〜10。地方・海外は入れない。"""
    text = strip_fullwidth(code)
    if text:
        return text in VENUE_CODES
    parsed = strip_fullwidth(race_code)
    return len(parsed) >= 10 and parsed[8:10] in VENUE_CODES


def going_bucket(
    track_code: object, shiba_code: object, dirt_code: object
) -> tuple[str, str] | None:
    """平地かつ重・不良なら ``(芝/ダート, 重/不良)``。障害・良・稍重は ``None``。"""
    surface, _direction = track_parts(track_code)
    if surface not in FLAT_SURFACES:
        return None
    going = going_for_surface(surface, shiba_code, dirt_code)
    if going not in SOFT_GOINGS:
        return None
    return surface, going


def finish_bucket(ijo_code: object, finish_raw: object) -> str | None:
    """``1`` / ``2`` / ``3`` / ``out``。数えない走は ``None``。"""
    disposition = ijo_disposition(ijo_code)
    if disposition is None or disposition == "skip":
        return None
    if disposition == "unplaced":
        return "out"
    finish = parse_place(finish_raw)
    if finish == 1:
        return "1"
    if finish == 2:
        return "2"
    if finish == 3:
        return "3"
    if finish is None:
        return None
    return "out"


def snapshot_base_is_safe(results_as_of: date, knowledge: date) -> bool:
    """スナップショットの ``sire_going`` は ``results_as_of`` 当日まで含む。対象日以前は先読みになる。"""
    return knowledge > results_as_of


def open_source_sqlite(path: str | Path) -> sqlite3.Connection:
    """SE+RA 互換 SQLite を読み取り専用で開く。固定の ``jvdata.db`` パスは要求しない。"""
    location = Path(path)
    if not location.is_file():
        raise ProgenyGoingSourceError("not_found", str(location))
    uri = location.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise ProgenyGoingSourceError("unreadable", str(exc)) from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        conn.close()
        raise ProgenyGoingSourceError("unreadable", str(exc)) from exc
    return conn


def missing_source_columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for table, columns in _NEEDED.items():
        have = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
        if not have:
            found[table] = list(columns)
            continue
        missing = [column for column in columns if column not in have]
        if missing:
            found[table] = missing
    return found


def aggregate_sire_going(
    conn: sqlite3.Connection,
    *,
    as_of: date,
    before: date | None = None,
) -> list[SireGoingRow]:
    """確定の SE+RA から全種牡馬の道悪成績を集計する。

    ``as_of`` 以前の開催日だけ。``before`` があるときはその日より前だけ（対象日以降は混ぜない）。
    """
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    missing = missing_source_columns(conn)
    if missing:
        raise ProgenyGoingSourceError("schema_mismatch", ",".join(sorted(missing)))
    sql = (
        "SELECT se.ketto_toroku_bango AS ketto, se.data_kubun AS se_kubun, "
        "se.ijo_kubun_code AS ijo, se.nyusen_juni AS finish, "
        "ra.race_code AS race_code, ra.data_kubun AS ra_kubun, ra.track_code AS track_code, "
        "ra.shiba_babajotai_code AS shiba, ra.dirt_babajotai_code AS dirt, "
        "ra.kaisai_nen AS kaisai_nen, ra.kaisai_gappi AS kaisai_gappi, "
        "ra.keibajo_code AS keibajo_code, "
        "um.ketto1_hanshoku_toroku_bango AS sire_no, "
        "um.ketto5_hanshoku_toroku_bango AS damsire_no "
        "FROM umagoto_race_joho AS se "
        "JOIN race_shosai AS ra ON ra.race_code = se.race_code "
        "JOIN kyosoba_master2 AS um ON um.ketto_toroku_bango = se.ketto_toroku_bango"
    )
    buckets: dict[tuple[str, str, str, str], SireGoingRow] = {}
    seen_horses: dict[tuple[str, str, str, str], set[str]] = defaultdict(set)
    latest: date | None = None
    for row in conn.execute(sql):
        if not is_confirmed_data_kubun(row["ra_kubun"]) or not is_confirmed_data_kubun(
            row["se_kubun"]
        ):
            continue
        raced = race_date_of(row["race_code"], row["kaisai_nen"], row["kaisai_gappi"])
        if raced is None or raced > as_of:
            continue
        if before is not None and not raced < before:
            continue
        if not venue_is_jra(row["keibajo_code"], row["race_code"]):
            continue
        bucket = going_bucket(row["track_code"], row["shiba"], row["dirt"])
        if bucket is None:
            continue
        counted = finish_bucket(row["ijo"], row["finish"])
        if counted is None:
            continue
        ketto = normalize_registration(row["ketto"])
        if ketto is None:
            continue
        surface, going = bucket
        if latest is None or raced > latest:
            latest = raced
        for role, raw_no in (("sire", row["sire_no"]), ("damsire", row["damsire_no"])):
            sire_no = breeding_no(raw_no)
            if sire_no is None:
                continue
            key = (sire_no, role, surface, going)
            item = buckets.get(key)
            if item is None:
                item = SireGoingRow(sire_no=sire_no, role=role, surface=surface, going=going)
                buckets[key] = item
            _add_finish(item, counted)
            seen_horses[key].add(ketto)
    stamp = latest or as_of
    rows = []
    for key, item in buckets.items():
        item.horses = len(seen_horses[key])
        item.horse_ids = set(seen_horses[key])
        item.as_of = stamp
        item.source = SOURCE_ALL_PROGENY
        item.scope_note = SCOPE_NOTE
        rows.append(item)
    rows.sort(key=lambda item: item.key())
    return rows


def aggregate_sire_going_from_path(
    path: str | Path,
    *,
    as_of: date,
    before: date | None = None,
) -> list[SireGoingRow]:
    """パスを開いて集計する。呼び出し側は接続を持たない。"""
    conn = open_source_sqlite(path)
    try:
        return aggregate_sire_going(conn, as_of=as_of, before=before)
    finally:
        conn.close()


def row_from_mapping(raw: dict[str, object]) -> SireGoingRow | None:
    """スナップショットや保存行を ``SireGoingRow`` にする。契約外の面・馬場は捨てる。"""
    sire_no = breeding_no(raw.get("sire_no"))
    role = strip_fullwidth(raw.get("role"))
    surface = strip_fullwidth(raw.get("surface"))
    going = strip_fullwidth(raw.get("going"))
    if sire_no is None or role not in ROLES:
        return None
    if surface not in FLAT_SURFACES or going not in SOFT_GOINGS:
        return None
    as_of = raw.get("as_of")
    if isinstance(as_of, str) and as_of:
        as_of = date.fromisoformat(as_of)
    if not isinstance(as_of, date):
        as_of = None
    source = raw.get("source")
    note = raw.get("scope_note")
    return SireGoingRow(
        sire_no=sire_no,
        role=role,
        surface=surface,
        going=going,
        n1=_int(raw.get("n1")),
        n2=_int(raw.get("n2")),
        n3=_int(raw.get("n3")),
        n_out=_int(raw.get("n_out")),
        starts=_int(raw.get("starts")),
        horses=_int(raw.get("horses")),
        as_of=as_of,
        source=str(source) if isinstance(source, str) and source else SOURCE_ALL_PROGENY,
        scope_note=str(note) if isinstance(note, str) and note else SCOPE_NOTE,
    )


def _add_finish(item: SireGoingRow, counted: str) -> None:
    item.starts += 1
    if counted == "1":
        item.n1 += 1
    elif counted == "2":
        item.n2 += 1
    elif counted == "3":
        item.n3 += 1
    else:
        item.n_out += 1


def _int(value: object) -> int:
    if value is None or value == "":
        return 0
    return int(value)  # type: ignore[arg-type]
