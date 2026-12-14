"""``jvdata.db`` を読み取り専用で開く。PR-7 と S0 が使う。

このモジュールは実ファイルを自分では選ばない。固定パス以外は拒否する。
``immutable=1`` は ``allow_immutable=True`` のときだけ。CLI と環境変数からは渡せない。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from backend.datalab.provisional import item_value

FIXED_DB_PATH = r"C:\ProgramData\JvLinkToImporter\jvdata.db"
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class DatalabPathRejected(Exception):
    """固定パス以外、または許可していない開き方。ファイルは開かない。"""


def _places(prefix: str) -> tuple[str, ...]:
    tails = ("1chaku", "2chaku", "3chaku", "4chaku", "5chaku", "chakugai")
    return tuple(f"{prefix}_{tail}" for tail in tails)


def _ketto_columns() -> tuple[str, ...]:
    columns: list[str] = []
    for index in range(1, 15):
        columns.append(f"ketto{index}_hanshoku_toroku_bango")
        columns.append(f"ketto{index}_bamei")
    return tuple(columns)


_GOING_PREFIXES = (
    "shiba_ryo",
    "shiba_yayaomo",
    "shiba_omo",
    "shiba_furyo",
    "dirt_ryo",
    "dirt_yayaomo",
    "dirt_omo",
    "dirt_furyo",
)

REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "race_shosai": (
        "race_code",
        "kaisai_nen",
        "kaisai_gappi",
        "keibajo_code",
        "kaisai_kai",
        "kaisai_nichime",
        "race_bango",
        "data_kubun",
        "kyosomei_hondai",
        "grade_code",
        "kyoso_shubetsu_code",
        "kyoso_joken_meisho",
        "track_code",
        "kyori",
        "hasso_jikoku",
        "shusso_tosu",
        "nyusen_tosu",
        "tenko_code",
        "shiba_babajotai_code",
        "dirt_babajotai_code",
        "honshokin1",
    ),
    "umagoto_race_joho": (
        "race_code",
        "umaban",
        "ketto_toroku_bango",
        "wakuban",
        "bamei",
        "seibetsu_code",
        "barei",
        "tozai_shozoku_code",
        "chokyoshimei_ryakusho",
        "banushimei_hojinkaku_nashi",
        "futan_juryo",
        "kishumei_ryakusho",
        "bataiju",
        "zogen_fugo",
        "zogen_sa",
        "ijo_kubun_code",
        "nyusen_juni",
        "kakutei_chakujun",
        "soha_time",
        "corner1_juni",
        "corner2_juni",
        "corner3_juni",
        "corner4_juni",
        "tansho_odds",
        "tansho_ninkijun",
        "kakutoku_honshokin",
        "kohan_4f",
        "kohan_3f",
        "aite1_bamei",
        "time_sa",
        "kyakushitsu_hantei",
        "data_kubun",
    ),
    "kyosoba_master2": (
        "ketto_toroku_bango",
        "massho_kubun",
        "toroku_nengappi",
        "massho_nengappi",
        "seinengappi",
        "bamei",
        "seibetsu_code",
        "moshoku_code",
        *_ketto_columns(),
        "tozai_shozoku_code",
        "chokyoshimei_ryakusho",
        "banushimei_hojinkaku_nashi",
        *_places("sogo"),
        *_places("chuo_gokei"),
        "heichi_honshokin_ruikei",
        *(column for prefix in _GOING_PREFIXES for column in _places(prefix)),
    ),
    "jra_data_state": ("dataspec", "fromtime", "last_updated", "record_count"),
    "jra_etl_status": (
        "id",
        "mode",
        "current_dataspec",
        "started_at",
        "last_heartbeat",
        "message",
    ),
    "kaisaibi": ("kaisaibi",),
    "hanro_chokyo": (
        "insert_timestamp",
        "update_timestamp",
        "record_shubetsu_id",
        "data_kubun",
        "data_sakusei_nengappi",
        "tracen_kubun",
        "chokyo_nengappi",
        "chokyo_jikoku",
        "ketto_toroku_bango",
        "time_gokei_4furlong",
        "lap_time_4furlong",
        "time_gokei_3furlong",
        "lap_time_3furlong",
        "time_gokei_2furlong",
        "lap_time_2furlong",
        "lap_time_1furlong",
    ),
    "woodchip_chokyo": (
        "insert_timestamp",
        "update_timestamp",
        "record_shubetsu_id",
        "data_kubun",
        "data_sakusei_nengappi",
        "tracen_kubun",
        "chokyo_nengappi",
        "chokyo_jikoku",
        "ketto_toroku_bango",
        "course",
        "babamawari",
        "yobi",
        *(
            column
            for furlong in range(10, 1, -1)
            for column in (f"time_gokei_{furlong}furlong", f"laptime_{furlong}furlong")
        ),
        "laptime_1furlong",
    ),
}


@dataclass
class JvdataProbe:
    """開く前の確認結果。``status`` は ok / not_found / schema_mismatch / busy / unreadable。"""

    status: str
    detail: str | None = None
    journal_mode: str | None = None
    sidecars: dict[str, dict[str, object]] = field(default_factory=dict)
    results_as_of: date | None = None
    entries_as_of: date | None = None
    heartbeat: str | None = None
    missing: dict[str, list[str]] = field(default_factory=dict)


def _is_windows_path(text: str) -> bool:
    return len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in "\\/"


def _windows_key(path: str | Path) -> str | None:
    text = str(path).strip().replace("/", "\\")
    if len(text) >= 3 and text[0].isalpha() and text[1] == ":":
        return text[0].upper() + text[1:]
    return None


def is_fixed_db_path(path: str | Path) -> bool:
    """固定の ``jvdata.db`` か。"""
    return _windows_key(path) == _windows_key(FIXED_DB_PATH)


def sqlite_uri(path: str | Path, *, immutable: bool = False) -> str:
    """``mode=ro`` の URI。Windows のドライブ文字は ``file:///C:/...`` にする。開かない。"""
    text = str(path)
    if _is_windows_path(text):
        drive = text[0].upper()
        rest = text[2:].replace("\\", "/")
        if not rest.startswith("/"):
            rest = "/" + rest
        base = f"file:///{drive}:{rest}"
    else:
        base = Path(text).expanduser().resolve().as_uri()
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{base}?{query}"


def sidecar_report(db_path: str | Path) -> dict[str, dict[str, object]]:
    """``-wal`` / ``-shm`` / ``-journal`` の有無。作らない。"""
    report: dict[str, dict[str, object]] = {}
    for suffix in _SIDECAR_SUFFIXES:
        candidate = Path(str(db_path) + suffix)
        exists = candidate.is_file()
        size = candidate.stat().st_size if exists else 0
        report[suffix] = {"exists": exists, "size_bytes": size}
    return report


def parse_heartbeat(raw: object) -> datetime | None:
    """表記の無い時刻は仮置きのタイムゾーンで読む。解釈できなければ ``None``。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    naive: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            naive = datetime.strptime(text, fmt)
            break
        except ValueError:
            naive = None
    if naive is not None:
        if item_value("P10") != "UTC":
            return None
        return naive.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if item_value("P10") != "UTC":
            return None
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def heartbeat_is_fresh(raw: object, *, now: datetime) -> bool:
    """``last_heartbeat`` が仮置きの分数以内なら取り込み中。"""
    parsed = parse_heartbeat(raw)
    if parsed is None:
        return False
    minutes = int(item_value("P11")["minutes"])
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return abs(current - parsed) <= timedelta(minutes=minutes)


def iter_year_ranges(start: date, end: date) -> Iterator[tuple[date, date]]:
    """長い走査を年ごとに分ける。両端を含む。"""
    if end < start:
        return
    year = start.year
    while year <= end.year:
        lo = start if year == start.year else date(year, 1, 1)
        hi = end if year == end.year else date(year, 12, 31)
        yield lo, hi
        year += 1


def date_from_race_code(race_code: object) -> date | None:
    """``race_code`` の先頭 8 桁を日付にする。"""
    if race_code is None:
        return None
    text = str(race_code)
    if len(text) < 8 or not text[:8].isdigit():
        return None
    try:
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return None


def _reject_unless_allowed(path: str | Path, allow_path_override: bool) -> None:
    if allow_path_override or is_fixed_db_path(path):
        return
    raise DatalabPathRejected(str(path))


def connect_jvdata(
    path: str | Path,
    *,
    allow_path_override: bool = False,
    allow_immutable: bool = False,
    busy_timeout_ms: int = 5000,
) -> sqlite3.Connection:
    """読み取り専用で開く。直後に ``query_only``。フォルダには何も作らない。"""
    _reject_unless_allowed(path, allow_path_override)
    if allow_immutable:
        uri = sqlite_uri(path, immutable=True)
    else:
        uri = sqlite_uri(path, immutable=False)
        if "immutable" in uri:
            raise DatalabPathRejected("immutable is not enabled")
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    conn.execute("PRAGMA query_only=ON")
    return conn


def missing_columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """足りない表と列。空ならスキーマは足りている。"""
    found: dict[str, list[str]] = {}
    for table, columns in REQUIRED_COLUMNS.items():
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        have = {str(row[1]) for row in rows}
        if not have:
            found[table] = list(columns)
            continue
        missing = [column for column in columns if column not in have]
        if missing:
            found[table] = missing
    return found


def result_boundaries(conn: sqlite3.Connection) -> tuple[date | None, date | None]:
    """確定結果の最終日と、表にある最終日。

    確定日は ``data_kubun`` が確定の値の ``race_code`` の最大。表の最大日とは分ける。
    """
    entries = conn.execute("SELECT MAX(race_code) FROM race_shosai").fetchone()
    kubuns = [str(item) for item in item_value("P1")]
    marks = ",".join("?" for _ in kubuns)
    confirmed = conn.execute(
        f"SELECT MAX(race_code) FROM race_shosai WHERE data_kubun IN ({marks})",
        kubuns,
    ).fetchone()
    entry_code = entries[0] if entries is not None else None
    confirmed_code = confirmed[0] if confirmed is not None else None
    return date_from_race_code(confirmed_code), date_from_race_code(entry_code)


def _latest_heartbeat(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT last_heartbeat FROM jra_etl_status ORDER BY last_heartbeat DESC LIMIT 1"
    ).fetchone()
    if row is None or row[0] is None:
        return None
    return str(row[0])


def probe_jvdata(
    path: str | Path | None = None,
    *,
    allow_path_override: bool = False,
    allow_immutable: bool = False,
    now: datetime | None = None,
) -> JvdataProbe:
    """事前チェック。実ファイルが無ければ ``not_found``。開いたあとに書き込まない。"""
    target: str | Path = FIXED_DB_PATH if path is None else path
    _reject_unless_allowed(target, allow_path_override)
    location = Path(str(target))
    if not location.exists():
        sidecars = {} if is_fixed_db_path(target) else sidecar_report(location)
        return JvdataProbe(status="not_found", detail="not_found", sidecars=sidecars)
    try:
        conn = connect_jvdata(
            target,
            allow_path_override=allow_path_override or is_fixed_db_path(target),
            allow_immutable=allow_immutable,
        )
    except sqlite3.Error as exc:
        return JvdataProbe(
            status="unreadable",
            detail=str(exc),
            sidecars=sidecar_report(location),
        )
    try:
        journal = conn.execute("PRAGMA journal_mode").fetchone()
        mode = str(journal[0]) if journal is not None else None
        missing = missing_columns(conn)
        sidecars = sidecar_report(location)
        if missing:
            return JvdataProbe(
                status="schema_mismatch",
                detail="schema_mismatch",
                journal_mode=mode,
                sidecars=sidecars,
                missing=missing,
            )
        results_as_of, entries_as_of = result_boundaries(conn)
        heartbeat = _latest_heartbeat(conn)
        clock = now or datetime.now(UTC)
        status = "busy" if heartbeat_is_fresh(heartbeat, now=clock) else "ok"
        return JvdataProbe(
            status=status,
            journal_mode=mode,
            sidecars=sidecars,
            results_as_of=results_as_of,
            entries_as_of=entries_as_of,
            heartbeat=heartbeat,
        )
    except sqlite3.Error as exc:
        return JvdataProbe(status="unreadable", detail=str(exc), sidecars=sidecar_report(location))
    finally:
        conn.close()
