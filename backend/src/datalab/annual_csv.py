"""年次解析用 CSV を、読み取り専用の jvdata から書き出す。

確定の ``data_kubun`` だけを読む。RA/SE は ``7``、HR は ``2``、O1 は ``5``。
三連単・枠連・データマイニング・マスタ全件・調教全件は出さない。
元 DB は ``mode=ro`` と ``PRAGMA query_only=ON`` だけで開き、``immutable=1`` は使わない。
外部通信はしない。
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from backend.datalab.codes import (
    going_for_surface,
    grade_name,
    ijo_label,
    is_confirmed_data_kubun,
    is_final_odds_data_kubun,
    is_payout_data_kubun,
    sex_name,
    track_parts,
    weather_name,
)
from backend.datalab.connection import (
    FIXED_DB_PATH,
    connect_jvdata,
    is_fixed_db_path,
    result_boundaries,
    sqlite_uri,
)
from backend.datalab.convert import (
    parse_body_weight,
    parse_body_weight_diff,
    parse_chokyo_time,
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
from backend.datalab.ids import normalize_registration, parse_race_code
from backend.datalab.provisional import item_value, provisional_digest
from backend.scrapers.race_ids import VENUE_CODES
from backend.utils.date_utils import TOKYO

ANALYTICS_CSV_SCHEMA_VERSION = "1"
DRIVE_LAYOUT = "Horse/Data/解析CSV/{YYYY}/"
LAP_SEPARATOR = "|"
CORNER_SEPARATOR = "|"

RACE_COLUMNS: tuple[str, ...] = (
    "race_code",
    "race_date",
    "venue_code",
    "venue",
    "kai",
    "nichi",
    "race_no",
    "race_name",
    "grade_code",
    "grade",
    "race_type_code",
    "symbol_code",
    "weight_type_code",
    "condition_name",
    "track_code",
    "track_type",
    "direction",
    "distance",
    "going",
    "weather",
    "post_time",
    "entries_count",
    "starters_count",
    "finishers_count",
    "prize_1st",
    "lap_times",
    "zenhan_3f",
    "zenhan_4f",
    "kohan_3f",
    "kohan_4f",
    "corner_passage",
    "data_kubun",
    "results_as_of",
)

RUN_COLUMNS: tuple[str, ...] = (
    "race_code",
    "race_date",
    "venue_code",
    "venue",
    "kai",
    "nichi",
    "race_no",
    "race_name",
    "grade",
    "condition_name",
    "track_type",
    "direction",
    "distance",
    "going",
    "weather",
    "ketto_toroku_bango",
    "umaban",
    "wakuban",
    "horse_name",
    "sex",
    "age",
    "jockey",
    "trainer",
    "weight_carried",
    "body_weight",
    "body_weight_diff",
    "finish_order",
    "abnormal",
    "finish_time",
    "margin",
    "last_3f",
    "last_4f",
    "win_odds",
    "popularity",
    "prize_yen",
    "corner1",
    "corner2",
    "corner3",
    "corner4",
    "passing_order",
    "sire_no",
    "sire_name",
    "dam_no",
    "dam_name",
    "damsire_no",
    "damsire_name",
    "data_kubun",
    "results_as_of",
)

PAYOUT_COLUMNS: tuple[str, ...] = (
    "race_code",
    "race_date",
    "bet_type",
    "slot",
    "combination",
    "payout_yen_per_100",
    "popularity",
    "special",
    "results_as_of",
)

ODDS_COLUMNS: tuple[str, ...] = (
    "race_code",
    "race_date",
    "umaban",
    "win_odds",
    "win_popularity",
    "place_odds_min",
    "place_odds_max",
    "place_popularity",
    "announced_at",
    "win_votes_total",
    "data_kubun",
    "results_as_of",
)

# 枠連と三連単は出さない。
_PAYOUT_SPECS: tuple[tuple[str, str, int, str], ...] = (
    ("tansho", "単勝", 3, "umaban"),
    ("fukusho", "複勝", 5, "umaban"),
    ("umaren", "馬連", 3, "pair"),
    ("wide", "ワイド", 7, "pair"),
    ("umatan", "馬単", 6, "pair_ordered"),
    ("sanrenpuku", "3連複", 3, "trio"),
)

_TOKU_FLAGS = {
    "tansho": "tokubarai_flag_tansho",
    "fukusho": "tokubarai_flag_fukusho",
    "umaren": "tokubarai_flag_umaren",
    "wide": "tokubarai_flag_wide",
    "umatan": "tokubarai_flag_umatan",
    "sanrenpuku": "tokubarai_flag_sanrenpuku",
}


class AnnualCsvError(Exception):
    """書き出しを始められない、または途中で止めた。既存の出力は残す。"""


@dataclass
class FileRecord:
    """1 ファイル分の manifest 行。"""

    name: str
    rows: int
    bytes: int
    sha256: str
    compressed: bool


@dataclass
class YearExport:
    """1 年分の書き出し結果。"""

    year: int
    out_dir: Path
    files: list[FileRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    results_as_of: date | None = None
    created_at_jst: str = ""


@dataclass
class ExportReport:
    """複数年の書き出し。"""

    years: list[YearExport]
    db_path: str
    gzip: bool
    bom: bool


def resolve_years(
    *,
    year: int | None = None,
    from_year: int | None = None,
    to_year: int | None = None,
) -> list[int]:
    """``--year`` か ``--from-year`` / ``--to-year``。両方は使わない。"""
    if year is not None and (from_year is not None or to_year is not None):
        raise AnnualCsvError("--year と --from-year/--to-year は同時に指定できません")
    if year is None and from_year is None and to_year is not None:
        return [_require_year(to_year)]
    if year is not None:
        return [_require_year(year)]
    if from_year is None and to_year is None:
        raise AnnualCsvError("--year か --from-year/--to-year が必要です")
    start = _require_year(from_year if from_year is not None else to_year)
    end = _require_year(to_year if to_year is not None else from_year)
    if end < start:
        raise AnnualCsvError("年の範囲が逆です")
    return list(range(start, end + 1))


def _require_year(value: int | None) -> int:
    if value is None or value < 1986 or value > 2100:
        raise AnnualCsvError("年は 1986〜2100 の西暦です")
    return int(value)


def reject_output_inside_db_folder(db_path: str | Path, out_dir: str | Path) -> None:
    """元 DB と同じフォルダ、およびその配下への出力を拒否する。"""
    db_folder = Path(str(db_path)).expanduser().resolve().parent
    target = Path(str(out_dir)).expanduser().resolve()
    if target == db_folder or db_folder in target.parents:
        raise AnnualCsvError("元 DB と同じフォルダおよびその配下へは出力できません")


def export_annual_csv(
    *,
    db_path: str | Path | None = None,
    out_dir: str | Path,
    years: Sequence[int],
    gzip_output: bool = True,
    bom: bool = False,
    allow_path_override: bool = False,
    now: datetime | None = None,
) -> ExportReport:
    """指定年の 4 種 CSV と ``manifest.json`` を書く。元 DB は変更しない。"""
    source = Path(str(FIXED_DB_PATH if db_path is None else db_path))
    reject_output_inside_db_folder(source, out_dir)
    if not years:
        raise AnnualCsvError("対象年がありません")
    override = allow_path_override or not is_fixed_db_path(source)
    if db_path is None:
        override = False
    uri = sqlite_uri(source, immutable=False)
    if "immutable" in uri:
        raise AnnualCsvError("immutable=1 は使いません")
    try:
        conn = connect_jvdata(
            source,
            allow_path_override=override or is_fixed_db_path(source),
            allow_immutable=False,
        )
    except sqlite3.Error as exc:
        raise AnnualCsvError(f"DB を読み取り専用で開けません: {exc}") from exc
    try:
        query_only = conn.execute("PRAGMA query_only").fetchone()
        if query_only is None or int(query_only[0]) != 1:
            raise AnnualCsvError("query_only が有効ではありません")
        _require_jvdata_schema(conn)
        try:
            results_as_of, _entries = result_boundaries(conn)
        except sqlite3.Error as exc:
            raise AnnualCsvError(
                "jvdata 形式の DB ではありません。race_shosai を読めません"
            ) from exc
        stamp = (now or datetime.now(TOKYO)).astimezone(TOKYO)
        created = stamp.isoformat(timespec="seconds")
        reports: list[YearExport] = []
        for year in years:
            reports.append(
                _export_one_year(
                    conn,
                    year=year,
                    out_root=Path(str(out_dir)),
                    gzip_output=gzip_output,
                    bom=bom,
                    results_as_of=results_as_of,
                    created_at_jst=created,
                )
            )
        return ExportReport(
            years=reports,
            db_path=str(source),
            gzip=gzip_output,
            bom=bom,
        )
    finally:
        conn.close()


def _export_one_year(
    conn: sqlite3.Connection,
    *,
    year: int,
    out_root: Path,
    gzip_output: bool,
    bom: bool,
    results_as_of: date | None,
    created_at_jst: str,
) -> YearExport:
    year_dir = out_root / str(year)
    out_root.mkdir(parents=True, exist_ok=True)
    as_of = "" if results_as_of is None else results_as_of.isoformat()
    warnings: list[str] = []
    races = _race_rows(conn, year, as_of)
    runs = _run_rows(conn, year, as_of)
    payouts, payout_warnings = _payout_rows(conn, year, as_of)
    odds, odds_warnings = _odds_rows(conn, year, as_of)
    warnings.extend(payout_warnings)
    warnings.extend(odds_warnings)
    suffix = ".csv.gz" if gzip_output else ".csv"
    planned = (
        (f"races_{year}{suffix}", RACE_COLUMNS, races),
        (f"runs_{year}{suffix}", RUN_COLUMNS, runs),
        (f"payouts_{year}{suffix}", PAYOUT_COLUMNS, payouts),
        (f"odds_win_place_{year}{suffix}", ODDS_COLUMNS, odds),
    )
    staging = Path(tempfile.mkdtemp(prefix=f".{year}.staging.", dir=out_root))
    records: list[FileRecord] = []
    try:
        for name, columns, rows in planned:
            path = staging / name
            _atomic_write_csv(path, columns, rows, gzip_output=gzip_output, bom=bom)
            records.append(_file_record(path, rows=len(rows), compressed=gzip_output))
        manifest = {
            "schema_version": ANALYTICS_CSV_SCHEMA_VERSION,
            "year": year,
            "results_as_of": as_of or None,
            "db_as_of": as_of or None,
            "created_at_jst": created_at_jst,
            "gzip": gzip_output,
            "bom": bom,
            "drive_layout": DRIVE_LAYOUT,
            "provisional_digest": provisional_digest(),
            "files": [
                {
                    "name": item.name,
                    "rows": item.rows,
                    "bytes": item.bytes,
                    "sha256": item.sha256,
                    "compressed": item.compressed,
                }
                for item in records
            ],
            "warnings": warnings,
            "missing_tables": [
                item.split(":", 1)[1] for item in warnings if item.startswith("missing_table:")
            ],
        }
        _atomic_write_bytes(
            staging / "manifest.json",
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        _replace_year_dir(staging, year_dir)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    records = [
        _file_record(year_dir / item.name, rows=item.rows, compressed=item.compressed)
        for item in records
    ]
    return YearExport(
        year=year,
        out_dir=year_dir,
        files=records,
        warnings=warnings,
        results_as_of=results_as_of,
        created_at_jst=created_at_jst,
    )


def _replace_year_dir(staging: Path, year_dir: Path) -> None:
    """ステージングを年ディレクトリへ差し替える。失敗時は既存を戻す。"""
    backup = year_dir.with_name(f".{year_dir.name}.bak")
    if backup.exists():
        shutil.rmtree(backup)
    moved_old = False
    try:
        if year_dir.exists():
            os.replace(year_dir, backup)
            moved_old = True
        os.replace(staging, year_dir)
    except Exception:
        if moved_old and backup.exists() and not year_dir.exists():
            os.replace(backup, year_dir)
        raise
    if backup.exists():
        shutil.rmtree(backup)


def _require_jvdata_schema(conn: sqlite3.Connection) -> None:
    """``race_shosai`` が無いスナップショット等は、ここで止める。"""
    if not _columns(conn, "race_shosai"):
        raise AnnualCsvError("race_shosai がありません。jvdata 形式の DB を指定してください")
    if not _columns(conn, "umagoto_race_joho"):
        raise AnnualCsvError("umagoto_race_joho がありません。jvdata 形式の DB を指定してください")


def _file_record(path: Path, *, rows: int, compressed: bool) -> FileRecord:
    data = path.read_bytes()
    return FileRecord(
        name=path.name,
        rows=rows,
        bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        compressed=compressed,
    )


def _atomic_write_csv(
    path: Path,
    columns: Sequence[str],
    rows: Sequence[Mapping[str, object]],
    *,
    gzip_output: bool,
    bom: bool,
) -> None:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(columns), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({column: _csv_cell(row.get(column)) for column in columns})
    text = buffer.getvalue()
    payload = text.encode("utf-8")
    if bom:
        payload = b"\xef\xbb\xbf" + payload
    if gzip_output:
        packed = io.BytesIO()
        with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as handle:
            handle.write(payload)
        payload = packed.getvalue()
    _atomic_write_bytes(path, payload)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _csv_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        if abs(value * 10 - round(value * 10)) < 1e-9:
            return f"{value:.1f}"
        return str(value)
    return str(value)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]).lower() for row in rows}


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[1]).lower() for row in rows}


def _select_existing(available: set[str], wanted: Iterable[str]) -> list[str]:
    return [column for column in wanted if column.lower() in available]


def _fetch_dicts(
    conn: sqlite3.Connection, sql: str, params: Sequence[object] = ()
) -> list[dict[str, object]]:
    rows = conn.execute(sql, tuple(params)).fetchall()
    found: list[dict[str, object]] = []
    for row in rows:
        found.append({str(key).lower(): row[key] for key in row.keys()})
    return found


def _year_of(row: Mapping[str, object]) -> int | None:
    year_text = strip_fullwidth(row.get("kaisai_nen"))
    if year_text.isdigit() and len(year_text) == 4:
        return int(year_text)
    code = strip_fullwidth(row.get("race_code"))
    if len(code) >= 4 and code[:4].isdigit():
        return int(code[:4])
    return None


def _venue_is_jra(code: object, race_code: object = None) -> bool:
    """中央の場コード 01〜10。地方・海外は入れない。"""
    text = strip_fullwidth(code)
    if text:
        return text in VENUE_CODES
    parsed = strip_fullwidth(race_code)
    return len(parsed) >= 10 and parsed[8:10] in VENUE_CODES


def _on_or_before_as_of(raced: date | None, as_of: str) -> bool:
    """境界日 ``results_as_of`` 以前だけ残す。日付が取れない行は入れない。"""
    if not as_of or raced is None:
        return False
    return raced.isoformat() <= as_of


def _race_date(row: Mapping[str, object]) -> date | None:
    parts = parse_race_code(row.get("race_code"))
    if parts is not None:
        value = parts.get("race_date")
        if isinstance(value, date):
            return value
    year = strip_fullwidth(row.get("kaisai_nen"))
    gappi = strip_fullwidth(row.get("kaisai_gappi"))
    if len(year) == 4 and year.isdigit() and len(gappi) == 4 and gappi.isdigit():
        try:
            return date(int(year), int(gappi[:2]), int(gappi[2:]))
        except ValueError:
            return None
    return None


def _int_or_none(raw: object) -> int | None:
    text = strip_fullwidth(raw)
    if not text or not text.isdigit():
        parsed = parse_place(raw)
        return parsed
    return int(text)


def _prize_yen(raw: object) -> int | None:
    """本賞金は JV-Data では百円単位。CSV は円。"""
    text = strip_fullwidth(raw)
    if not text or not text.isdigit() or set(text) == {"0"}:
        return None
    return int(text) * 100


def _lap_seconds(raw: object) -> str:
    value = parse_last_3f(raw)
    if value is None:
        text = strip_fullwidth(raw)
        if text.isdigit() and len(text) == 3 and set(text) != {"0"}:
            return f"{int(text) / 10:.1f}"
        return ""
    return f"{value:.1f}"


def _join_laps(row: Mapping[str, object]) -> str:
    parts: list[str] = []
    last = 0
    values: list[str] = []
    for index in range(1, 26):
        cell = _lap_seconds(row.get(f"lap_time{index}"))
        values.append(cell)
        if cell:
            last = index
    if last == 0:
        return ""
    parts.extend(values[:last])
    return LAP_SEPARATOR.join(parts)


def _corner_passage(row: Mapping[str, object]) -> str:
    chunks: list[str] = []
    for index in range(1, 5):
        corner = strip_fullwidth(row.get(f"corner{index}"))
        juni = strip_fullwidth(row.get(f"kaku_tsuka_juni{index}"))
        if not corner and not juni:
            continue
        chunks.append(f"{corner}:{juni}" if corner or juni else "")
    return CORNER_SEPARATOR.join(chunk for chunk in chunks if chunk)


def _post_time(raw: object) -> str | None:
    parsed = parse_chokyo_time(raw)
    if parsed is not None:
        return parsed
    text = strip_fullwidth(raw)
    return text or None


def _race_rows(conn: sqlite3.Connection, year: int, as_of: str) -> list[dict[str, object]]:
    available = _columns(conn, "race_shosai")
    if not available:
        raise AnnualCsvError("race_shosai がありません")
    wanted = [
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
        "kyoso_kigo_code",
        "juryo_shubetsu_code",
        "kyoso_joken_meisho",
        "track_code",
        "kyori",
        "hasso_jikoku",
        "toroku_tosu",
        "shusso_tosu",
        "nyusen_tosu",
        "tenko_code",
        "shiba_babajotai_code",
        "dirt_babajotai_code",
        "honshokin1",
        "zenhan_3f",
        "zenhan_4f",
        "kohan_3f",
        "kohan_4f",
        *[f"lap_time{index}" for index in range(1, 26)],
        *[f"corner{index}" for index in range(1, 5)],
        *[f"kaku_tsuka_juni{index}" for index in range(1, 5)],
    ]
    columns = _select_existing(available, wanted)
    sql = f"SELECT {', '.join(columns)} FROM race_shosai"
    rows = _fetch_dicts(conn, sql)
    found: list[dict[str, object]] = []
    for raw in rows:
        if not is_confirmed_data_kubun(raw.get("data_kubun")):
            continue
        if _year_of(raw) != year:
            continue
        if not _venue_is_jra(raw.get("keibajo_code"), raw.get("race_code")):
            continue
        if not _on_or_before_as_of(_race_date(raw), as_of):
            continue
        found.append(_race_csv_row(raw, as_of))
    found.sort(key=lambda item: str(item.get("race_code") or ""))
    return found


def _race_csv_row(raw: Mapping[str, object], as_of: str) -> dict[str, object]:
    parts = parse_race_code(raw.get("race_code")) or {}
    raced = _race_date(raw)
    venue_code = strip_fullwidth(raw.get("keibajo_code")) or (
        str(parts["venue_code"]) if parts.get("venue_code") else ""
    )
    surface, direction = track_parts(raw.get("track_code"))
    going = going_for_surface(
        surface,
        raw.get("shiba_babajotai_code"),
        raw.get("dirt_babajotai_code"),
    )
    return {
        "race_code": strip_fullwidth(raw.get("race_code")),
        "race_date": None if raced is None else raced.isoformat(),
        "venue_code": venue_code,
        "venue": VENUE_CODES.get(venue_code) or parts.get("venue"),
        "kai": _int_or_none(raw.get("kaisai_kai")) or parts.get("kai"),
        "nichi": _int_or_none(raw.get("kaisai_nichime")) or parts.get("nichime"),
        "race_no": _int_or_none(raw.get("race_bango")) or parts.get("race_no"),
        "race_name": strip_fullwidth(raw.get("kyosomei_hondai")),
        "grade_code": strip_fullwidth(raw.get("grade_code")) or None,
        "grade": grade_name(raw.get("grade_code")),
        "race_type_code": strip_fullwidth(raw.get("kyoso_shubetsu_code")) or None,
        "symbol_code": strip_fullwidth(raw.get("kyoso_kigo_code")) or None,
        "weight_type_code": strip_fullwidth(raw.get("juryo_shubetsu_code")) or None,
        "condition_name": strip_fullwidth(raw.get("kyoso_joken_meisho")) or None,
        "track_code": strip_fullwidth(raw.get("track_code")) or None,
        "track_type": surface,
        "direction": direction,
        "distance": _int_or_none(raw.get("kyori")),
        "going": going,
        "weather": weather_name(raw.get("tenko_code")),
        "post_time": _post_time(raw.get("hasso_jikoku")),
        "entries_count": _int_or_none(raw.get("toroku_tosu")),
        "starters_count": _int_or_none(raw.get("shusso_tosu")),
        "finishers_count": _int_or_none(raw.get("nyusen_tosu")),
        "prize_1st": _prize_yen(raw.get("honshokin1")),
        "lap_times": _join_laps(raw),
        "zenhan_3f": parse_last_3f(raw.get("zenhan_3f")),
        "zenhan_4f": parse_last_4f(raw.get("zenhan_4f")),
        "kohan_3f": parse_last_3f(raw.get("kohan_3f")),
        "kohan_4f": parse_last_4f(raw.get("kohan_4f")),
        "corner_passage": _corner_passage(raw),
        "data_kubun": strip_fullwidth(raw.get("data_kubun")),
        "results_as_of": as_of or None,
    }


def _run_rows(conn: sqlite3.Connection, year: int, as_of: str) -> list[dict[str, object]]:
    se_cols = _columns(conn, "umagoto_race_joho")
    ra_cols = _columns(conn, "race_shosai")
    um_cols = _columns(conn, "kyosoba_master2")
    if not se_cols:
        raise AnnualCsvError("umagoto_race_joho がありません")
    se_wanted = [
        "race_code",
        "umaban",
        "ketto_toroku_bango",
        "wakuban",
        "bamei",
        "seibetsu_code",
        "barei",
        "chokyoshimei_ryakusho",
        "futan_juryo",
        "kishumei_ryakusho",
        "bataiju",
        "zogen_fugo",
        "zogen_sa",
        "ijo_kubun_code",
        "kakutei_chakujun",
        "soha_time",
        "corner1_juni",
        "corner2_juni",
        "corner3_juni",
        "corner4_juni",
        "tansho_odds",
        "tansho_ninkijun",
        "kakutoku_honshokin",
        "kohan_3f",
        "time_sa",
        "data_kubun",
        "kaisai_nen",
    ]
    ra_wanted = [
        "race_code",
        "kaisai_nen",
        "kaisai_gappi",
        "keibajo_code",
        "kaisai_kai",
        "kaisai_nichime",
        "race_bango",
        "kyosomei_hondai",
        "grade_code",
        "kyoso_joken_meisho",
        "track_code",
        "kyori",
        "tenko_code",
        "shiba_babajotai_code",
        "dirt_babajotai_code",
        "kohan_4f",
        "data_kubun",
    ]
    um_wanted = [
        "ketto_toroku_bango",
        "ketto1_hanshoku_toroku_bango",
        "ketto1_bamei",
        "ketto2_hanshoku_toroku_bango",
        "ketto2_bamei",
        "ketto5_hanshoku_toroku_bango",
        "ketto5_bamei",
    ]
    se_select = [f"se.{column} AS se_{column}" for column in _select_existing(se_cols, se_wanted)]
    ra_select = [f"ra.{column} AS ra_{column}" for column in _select_existing(ra_cols, ra_wanted)]
    um_select = [f"um.{column} AS um_{column}" for column in _select_existing(um_cols, um_wanted)]
    joins = "FROM umagoto_race_joho AS se"
    if ra_cols:
        joins += " LEFT JOIN race_shosai AS ra ON ra.race_code = se.race_code"
    if um_cols and "ketto_toroku_bango" in um_cols:
        um_inner = ", ".join(_select_existing(um_cols, um_wanted))
        joins += (
            " LEFT JOIN ("
            f"SELECT {um_inner} FROM kyosoba_master2 GROUP BY ketto_toroku_bango"
            ") AS um ON um.ketto_toroku_bango = se.ketto_toroku_bango"
        )
    sql = f"SELECT {', '.join([*se_select, *ra_select, *um_select])} {joins}"
    found: list[dict[str, object]] = []
    for raw in _fetch_dicts(conn, sql):
        if not is_confirmed_data_kubun(raw.get("se_data_kubun")):
            continue
        year_row = {
            "kaisai_nen": raw.get("se_kaisai_nen") or raw.get("ra_kaisai_nen"),
            "race_code": raw.get("se_race_code"),
        }
        if _year_of(year_row) != year:
            continue
        if ra_cols and raw.get("ra_data_kubun") is not None:
            if not is_confirmed_data_kubun(raw.get("ra_data_kubun")):
                continue
        if not _venue_is_jra(raw.get("ra_keibajo_code"), raw.get("se_race_code")):
            continue
        raced = _race_date(
            {
                "race_code": raw.get("se_race_code"),
                "kaisai_nen": raw.get("ra_kaisai_nen") or raw.get("se_kaisai_nen"),
                "kaisai_gappi": raw.get("ra_kaisai_gappi"),
            }
        )
        if not _on_or_before_as_of(raced, as_of):
            continue
        found.append(_run_csv_row(raw, as_of))
    deduped: dict[tuple[str, int], dict[str, object]] = {}
    for row in found:
        key = (
            str(row.get("race_code") or ""),
            int(row["umaban"]) if isinstance(row.get("umaban"), int) else 0,
        )
        deduped.setdefault(key, row)
    found = list(deduped.values())
    found.sort(
        key=lambda item: (
            str(item.get("race_code") or ""),
            int(item["umaban"]) if isinstance(item.get("umaban"), int) else 0,
        )
    )
    return found


def _run_csv_row(raw: Mapping[str, object], as_of: str) -> dict[str, object]:
    race_code = strip_fullwidth(raw.get("se_race_code"))
    parts = parse_race_code(race_code) or {}
    raced = _race_date(
        {
            "race_code": race_code,
            "kaisai_nen": raw.get("ra_kaisai_nen"),
            "kaisai_gappi": raw.get("ra_kaisai_gappi"),
        }
    )
    venue_code = strip_fullwidth(raw.get("ra_keibajo_code")) or (
        str(parts["venue_code"]) if parts.get("venue_code") else ""
    )
    surface, direction = track_parts(raw.get("ra_track_code"))
    going = going_for_surface(
        surface,
        raw.get("ra_shiba_babajotai_code"),
        raw.get("ra_dirt_babajotai_code"),
    )
    finish_time = parse_time(raw.get("se_soha_time"))
    abnormal_code = raw.get("se_ijo_kubun_code")
    abnormal = ijo_label(abnormal_code)
    if abnormal == "正常":
        abnormal = None
    corners = [
        parse_place(raw.get("se_corner1_juni")),
        parse_place(raw.get("se_corner2_juni")),
        parse_place(raw.get("se_corner3_juni")),
        parse_place(raw.get("se_corner4_juni")),
    ]
    prize = strip_fullwidth(raw.get("se_kakutoku_honshokin"))
    prize_yen = int(prize) * 100 if prize.isdigit() and set(prize) != {"0"} else None
    return {
        "race_code": race_code,
        "race_date": None if raced is None else raced.isoformat(),
        "venue_code": venue_code,
        "venue": VENUE_CODES.get(venue_code) or parts.get("venue"),
        "kai": _int_or_none(raw.get("ra_kaisai_kai")) or parts.get("kai"),
        "nichi": _int_or_none(raw.get("ra_kaisai_nichime")) or parts.get("nichime"),
        "race_no": _int_or_none(raw.get("ra_race_bango")) or parts.get("race_no"),
        "race_name": strip_fullwidth(raw.get("ra_kyosomei_hondai")) or None,
        "grade": grade_name(raw.get("ra_grade_code")),
        "condition_name": strip_fullwidth(raw.get("ra_kyoso_joken_meisho")) or None,
        "track_type": surface,
        "direction": direction,
        "distance": _int_or_none(raw.get("ra_kyori")),
        "going": going,
        "weather": weather_name(raw.get("ra_tenko_code")),
        "ketto_toroku_bango": normalize_registration(raw.get("se_ketto_toroku_bango")),
        "umaban": parse_place(raw.get("se_umaban")),
        "wakuban": parse_place(raw.get("se_wakuban")),
        "horse_name": strip_fullwidth(raw.get("se_bamei")) or None,
        "sex": sex_name(raw.get("se_seibetsu_code")),
        "age": _int_or_none(raw.get("se_barei")),
        "jockey": strip_fullwidth(raw.get("se_kishumei_ryakusho")) or None,
        "trainer": strip_fullwidth(raw.get("se_chokyoshimei_ryakusho")) or None,
        "weight_carried": parse_weight_carried(raw.get("se_futan_juryo")),
        "body_weight": parse_body_weight(raw.get("se_bataiju")),
        "body_weight_diff": parse_body_weight_diff(
            raw.get("se_zogen_fugo"), raw.get("se_zogen_sa")
        ),
        "finish_order": parse_place(raw.get("se_kakutei_chakujun")),
        "abnormal": abnormal,
        "finish_time": None if finish_time is None else finish_time[0],
        "margin": parse_time_sa(raw.get("se_time_sa")),
        "last_3f": parse_last_3f(raw.get("se_kohan_3f")),
        "last_4f": parse_last_4f(raw.get("ra_kohan_4f")),
        "win_odds": parse_win_odds(raw.get("se_tansho_odds")),
        "popularity": parse_place(raw.get("se_tansho_ninkijun")),
        "prize_yen": prize_yen,
        "corner1": corners[0],
        "corner2": corners[1],
        "corner3": corners[2],
        "corner4": corners[3],
        "passing_order": passing_order(*corners),
        "sire_no": strip_fullwidth(raw.get("um_ketto1_hanshoku_toroku_bango")) or None,
        "sire_name": strip_fullwidth(raw.get("um_ketto1_bamei")) or None,
        "dam_no": strip_fullwidth(raw.get("um_ketto2_hanshoku_toroku_bango")) or None,
        "dam_name": strip_fullwidth(raw.get("um_ketto2_bamei")) or None,
        "damsire_no": strip_fullwidth(raw.get("um_ketto5_hanshoku_toroku_bango")) or None,
        "damsire_name": strip_fullwidth(raw.get("um_ketto5_bamei")) or None,
        "data_kubun": strip_fullwidth(raw.get("se_data_kubun")),
        "results_as_of": as_of or None,
    }


def _payout_rows(
    conn: sqlite3.Connection, year: int, as_of: str
) -> tuple[list[dict[str, object]], list[str]]:
    tables = _table_names(conn)
    table = next((name for name in ("haraimodoshi", "harai", "payouts") if name in tables), None)
    if table is None:
        return [], ["missing_table:haraimodoshi"]
    rows = _fetch_dicts(conn, f"SELECT * FROM {table}")
    if not rows:
        return [], ["empty_table:haraimodoshi"]
    found: list[dict[str, object]] = []
    for raw in rows:
        if not is_payout_data_kubun(raw.get("data_kubun")):
            continue
        if _year_of(raw) != year:
            continue
        if not _venue_is_jra(raw.get("keibajo_code"), raw.get("race_code")):
            continue
        if not _on_or_before_as_of(_race_date(raw), as_of):
            continue
        found.extend(_expand_payouts(raw, as_of))
    found.sort(
        key=lambda item: (
            str(item.get("race_code") or ""),
            str(item.get("bet_type") or ""),
            int(item["slot"]) if isinstance(item.get("slot"), int) else 0,
        )
    )
    return found, []


def _expand_payouts(raw: Mapping[str, object], as_of: str) -> list[dict[str, object]]:
    raced = _race_date(raw)
    race_code = strip_fullwidth(raw.get("race_code"))
    found: list[dict[str, object]] = []
    if raw.get("bet_type") is not None and raw.get("combination") is not None:
        payout = _yen_amount(
            raw.get("payout") if raw.get("payout") is not None else raw.get("haraimodoshi")
        )
        bet = strip_fullwidth(raw.get("bet_type"))
        combo = _combo_text(strip_fullwidth(raw.get("combination")))
        if payout is None or not bet or not combo or bet in {"枠連", "3連単", "三連単"}:
            return []
        return [
            {
                "race_code": race_code,
                "race_date": None if raced is None else raced.isoformat(),
                "bet_type": bet,
                "slot": _int_or_none(raw.get("slot")) or 1,
                "combination": combo,
                "payout_yen_per_100": payout,
                "popularity": parse_place(
                    raw.get("popularity") if raw.get("popularity") is not None else raw.get("ninki")
                ),
                "special": _flag(raw.get("special")),
                "results_as_of": as_of or None,
            }
        ]
    for prefix, bet, slots, kind in _PAYOUT_SPECS:
        special = _flag(raw.get(_TOKU_FLAGS[prefix]))
        for slot in range(1, slots + 1):
            combo = _payout_combination(raw, prefix, slot, kind)
            amount = _yen_amount(
                raw.get(f"{prefix}{slot}_haraimodoshikin")
                or raw.get(f"{prefix}_haraimodoshi_{slot}")
            )
            if not combo or amount is None:
                continue
            found.append(
                {
                    "race_code": race_code,
                    "race_date": None if raced is None else raced.isoformat(),
                    "bet_type": bet,
                    "slot": slot,
                    "combination": combo,
                    "payout_yen_per_100": amount,
                    "popularity": parse_place(
                        raw.get(f"{prefix}{slot}_ninkijun") or raw.get(f"{prefix}_ninki_{slot}")
                    ),
                    "special": special,
                    "results_as_of": as_of or None,
                }
            )
    return found


def _payout_combination(raw: Mapping[str, object], prefix: str, slot: int, kind: str) -> str | None:
    if kind == "umaban":
        number = parse_place(
            raw.get(f"{prefix}{slot}_umaban") or raw.get(f"{prefix}_umaban_{slot}")
        )
        return None if number is None else str(number)
    if kind in {"pair", "pair_ordered"}:
        packed = strip_fullwidth(
            raw.get(f"{prefix}{slot}_kumiban") or raw.get(f"{prefix}_kumiban_{slot}")
        )
        left = parse_place(raw.get(f"{prefix}{slot}_kumiban1"))
        right = parse_place(raw.get(f"{prefix}{slot}_kumiban2"))
        if left is not None and right is not None:
            return f"{left}-{right}"
        return _combo_text(packed) if packed else None
    packed = strip_fullwidth(
        raw.get(f"{prefix}{slot}_kumiban") or raw.get(f"{prefix}_kumiban_{slot}")
    )
    parts = [
        parse_place(raw.get(f"{prefix}{slot}_kumiban1")),
        parse_place(raw.get(f"{prefix}{slot}_kumiban2")),
        parse_place(raw.get(f"{prefix}{slot}_kumiban3")),
    ]
    if all(part is not None for part in parts):
        return "-".join(str(part) for part in parts)
    return _combo_text(packed) if packed else None


def _combo_text(raw: str) -> str | None:
    text = strip_fullwidth(raw)
    if not text or set(text) <= {"0"}:
        return None
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) in {2, 4, 6} and "-" not in text:
        parts = [str(int(digits[index : index + 2])) for index in range(0, len(digits), 2)]
        if any(part == "0" for part in parts):
            return None
        return "-".join(parts)
    return text


def _yen_amount(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = strip_fullwidth(raw).replace(",", "")
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _flag(raw: object) -> int:
    text = strip_fullwidth(raw)
    return 1 if text in {"1", "true", "True"} else 0


def _parse_place_odds(raw: object) -> float | None:
    """複勝オッズ。÷10。全 0 と数字以外は欠損。単勝の下限 1.1 は使わない。"""
    text = strip_fullwidth(raw)
    if not text or not text.isdigit() or set(text) == {"0"}:
        return None
    rule = item_value("P2")
    divisor = int(rule["divisor"])
    if divisor <= 0:
        return None
    return int(text) / divisor


def _odds_rows(
    conn: sqlite3.Connection, year: int, as_of: str
) -> tuple[list[dict[str, object]], list[str]]:
    tables = _table_names(conn)
    warnings: list[str] = []
    has_header = "odds1" in tables
    has_win = "odds1_tansho" in tables or "odds_tansho" in tables
    has_place = "odds1_fukusho" in tables
    if not has_header and not has_win and not has_place:
        return [], [
            "missing_table:odds1",
            "missing_table:odds1_tansho",
            "missing_table:odds1_fukusho",
        ]
    if not has_header:
        warnings.append("missing_table:odds1")
    win_table = (
        "odds1_tansho"
        if "odds1_tansho" in tables
        else ("odds_tansho" if "odds_tansho" in tables else None)
    )
    if win_table is None:
        warnings.append("missing_table:odds1_tansho")
    if not has_place:
        warnings.append("missing_table:odds1_fukusho")
    headers = _index_odds_header(conn) if has_header else {}
    wins = _index_win_odds(conn, win_table) if win_table else {}
    places = _index_place_odds(conn) if has_place else {}
    keys = set(wins) | set(places)
    found: list[dict[str, object]] = []
    for race_code, umaban in sorted(keys):
        year_row = {"race_code": race_code, "kaisai_nen": race_code[:4]}
        if _year_of(year_row) != year:
            continue
        if not _venue_is_jra(None, race_code):
            continue
        if not _on_or_before_as_of(_race_date({"race_code": race_code}), as_of):
            continue
        header = headers.get(race_code, {})
        win = wins.get((race_code, umaban), {})
        place = places.get((race_code, umaban), {})
        kubun = (
            strip_fullwidth(win.get("data_kubun"))
            or strip_fullwidth(place.get("data_kubun"))
            or strip_fullwidth(header.get("data_kubun"))
        )
        if not is_final_odds_data_kubun(kubun):
            continue
        raced = _race_date({"race_code": race_code})
        votes = strip_fullwidth(header.get("tansho_hyosu_gokei"))
        found.append(
            {
                "race_code": race_code,
                "race_date": None if raced is None else raced.isoformat(),
                "umaban": umaban,
                "win_odds": parse_win_odds(
                    win.get("odds") if win.get("odds") is not None else win.get("tansho_odds")
                ),
                "win_popularity": parse_place(
                    win.get("ninki") if win.get("ninki") is not None else win.get("popularity")
                ),
                "place_odds_min": _parse_place_odds(place.get("odds_saitei")),
                "place_odds_max": _parse_place_odds(place.get("odds_saikou")),
                "place_popularity": parse_place(place.get("ninki")),
                "announced_at": strip_fullwidth(header.get("happyo_tsukihi_jifun")) or None,
                "win_votes_total": None if not votes.isdigit() else int(votes) * 100,
                "data_kubun": kubun,
                "results_as_of": as_of or None,
            }
        )
    if not found and not warnings:
        warnings.append("empty_table:odds1")
    return found, warnings


def _index_odds_header(conn: sqlite3.Connection) -> dict[str, dict[str, object]]:
    indexed: dict[str, dict[str, object]] = {}
    for raw in _fetch_dicts(conn, "SELECT * FROM odds1"):
        if raw.get("data_kubun") is not None and not is_final_odds_data_kubun(
            raw.get("data_kubun")
        ):
            continue
        code = strip_fullwidth(raw.get("race_code"))
        if code:
            indexed[code] = raw
    return indexed


def _index_win_odds(
    conn: sqlite3.Connection, table: str
) -> dict[tuple[str, int], dict[str, object]]:
    indexed: dict[tuple[str, int], dict[str, object]] = {}
    for raw in _fetch_dicts(conn, f"SELECT * FROM {table}"):
        if raw.get("data_kubun") is not None and not is_final_odds_data_kubun(
            raw.get("data_kubun")
        ):
            continue
        code = strip_fullwidth(raw.get("race_code"))
        umaban = parse_place(raw.get("umaban"))
        if code and umaban is not None:
            indexed[(code, umaban)] = raw
    return indexed


def _index_place_odds(conn: sqlite3.Connection) -> dict[tuple[str, int], dict[str, object]]:
    indexed: dict[tuple[str, int], dict[str, object]] = {}
    for raw in _fetch_dicts(conn, "SELECT * FROM odds1_fukusho"):
        if raw.get("data_kubun") is not None and not is_final_odds_data_kubun(
            raw.get("data_kubun")
        ):
            continue
        code = strip_fullwidth(raw.get("race_code"))
        umaban = parse_place(raw.get("umaban"))
        if code and umaban is not None:
            indexed[(code, umaban)] = raw
    return indexed
