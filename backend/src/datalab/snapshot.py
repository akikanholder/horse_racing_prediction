"""収集用スナップショットを読み取り専用で開く。実 DB は開かない。"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from backend.datalab.codes import is_confirmed_data_kubun, is_valid_workout_kubun
from backend.datalab.convert import (
    parse_last_3f,
    parse_last_4f,
    parse_win_odds,
    parse_workout_lap,
    parse_workout_total,
)
from backend.datalab.snapshot_schema import (
    ACCEPTED_SCHEMA_VERSIONS,
    ANCESTOR_COLUMNS,
    HORSE_COLUMNS,
    META_ALLOW_EMPTY,
    REQUIRED_META,
    REQUIRED_TABLES,
    RUN_COLUMNS,
    SIRE_GOING_COLUMNS,
    SLOP_COLUMNS,
    STAT_COLUMNS,
    V2_META_ALLOW_EMPTY,
    V2_REQUIRED_META,
    V2_TABLES,
    WOOD_COLUMNS,
)
from backend.utils.host_policy import state_dir

SNAPSHOT_ENV = "HRP_DATALAB_SNAPSHOT"
_MAX_RUNS = 20
_INTS = frozenset(
    {
        "retired",
        "career_starts",
        "career_1",
        "career_2",
        "career_3",
        "career_prize_yen",
        "slot",
        "race_no",
        "kai",
        "nichime",
        "distance",
        "field_size",
        "wakuban",
        "umaban",
        "finish_order",
        "body_weight",
        "body_weight_diff",
        "corner1",
        "corner2",
        "corner3",
        "corner4",
        "popularity",
        "prize_yen",
        "n1",
        "n2",
        "n3",
        "n_out",
        "starts",
        "horses",
    }
)
_SLOP_CLOCKS = tuple(column for column in SLOP_COLUMNS if column.startswith(("total_", "lap_")))
_WOOD_CLOCKS = tuple(column for column in WOOD_COLUMNS if column.startswith(("total_", "lap_")))
_FLOATS = frozenset(
    {"weight_carried", "last_3f", "last_4f", "win_odds", *_SLOP_CLOCKS, *_WOOD_CLOCKS}
)
_DATES = frozenset({"race_date", "birth_date", "as_of", "workout_date"})


class DatalabUnavailable(Exception):
    """スナップショットを読めない。``reason`` は not_found / schema_mismatch / unreadable。"""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(detail or reason)


def resolve_snapshot_path(explicit: str | Path | None = None) -> Path:
    """``--snapshot``、環境変数、``state_dir()/datalab/snapshot.sqlite`` の順。"""
    if explicit is not None and str(explicit).strip():
        return Path(str(explicit)).expanduser()
    env = os.environ.get(SNAPSHOT_ENV)
    if env is not None and env.strip():
        return Path(env).expanduser()
    return state_dir() / "datalab" / "snapshot.sqlite"


def _ro_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _meta_date(meta: dict[str, str], key: str) -> date | None:
    text = meta.get(key, "").strip()
    if not text:
        return None
    return _parse_meta_date(text)


@dataclass(frozen=True)
class WorkoutRead:
    """調教の読み取り。v1 は ``available`` が False で、理由は ``snapshot_v1_no_workouts``。"""

    available: bool
    reason: str | None
    slop: dict[str, list[dict[str, object]]]
    wood: dict[str, list[dict[str, object]]]


def _parse_meta_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _require_table(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> None:
    have = _columns(conn, table)
    if not have or any(column not in have for column in columns):
        raise DatalabUnavailable("schema_mismatch", table)


def _load_meta(conn: sqlite3.Connection) -> dict[str, str]:
    _require_table(conn, "meta", ("key", "value"))
    meta: dict[str, str] = {}
    for row in conn.execute("SELECT key, value FROM meta"):
        meta[str(row[0])] = "" if row[1] is None else str(row[1])
    version = meta.get("schema_version", "")
    if version not in ACCEPTED_SCHEMA_VERSIONS:
        raise DatalabUnavailable("schema_mismatch", "schema_version")
    tables = dict(REQUIRED_TABLES)
    required = REQUIRED_META
    allow_empty = set(META_ALLOW_EMPTY)
    if version == "2":
        tables.update(V2_TABLES)
        required = (*REQUIRED_META, *V2_REQUIRED_META)
        allow_empty.update(V2_META_ALLOW_EMPTY)
    for table, columns in tables.items():
        if table == "meta":
            continue
        _require_table(conn, table, columns)
    for key in required:
        if key not in meta:
            raise DatalabUnavailable("schema_mismatch", f"missing {key}")
        if key not in allow_empty and not meta[key].strip():
            raise DatalabUnavailable("schema_mismatch", f"empty {key}")
    if meta["db_as_of"] != meta["results_as_of"]:
        raise DatalabUnavailable("schema_mismatch", "db_as_of")
    for key in ("db_as_of", "results_as_of", "entries_as_of"):
        if _parse_meta_date(meta[key]) is None:
            raise DatalabUnavailable("schema_mismatch", key)
    try:
        datetime.fromisoformat(meta["created_at_jst"])
    except ValueError as exc:
        raise DatalabUnavailable("schema_mismatch", "created_at_jst") from exc
    if version == "2":
        _check_v2_meta(meta)
    return meta


def _check_v2_meta(meta: dict[str, str]) -> None:
    for key in ("workouts_slop_as_of", "workouts_wood_as_of"):
        if meta[key].strip() and _parse_meta_date(meta[key]) is None:
            raise DatalabUnavailable("schema_mismatch", key)
    if _parse_meta_date(meta["meeting_days_as_of"]) is None:
        raise DatalabUnavailable("schema_mismatch", "meeting_days_as_of")
    for key in ("workouts_window_days", "workouts_slop_rows", "workouts_wood_rows"):
        try:
            if int(meta[key]) < 0:
                raise ValueError(key)
        except ValueError as exc:
            raise DatalabUnavailable("schema_mismatch", key) from exc
    for key in ("source_slop_state", "source_wood_state"):
        try:
            parsed = json.loads(meta[key])
        except json.JSONDecodeError as exc:
            raise DatalabUnavailable("schema_mismatch", key) from exc
        if not isinstance(parsed, dict):
            raise DatalabUnavailable("schema_mismatch", key)
        for field in ("fromtime", "last_updated", "record_count"):
            if not isinstance(parsed.get(field), str):
                raise DatalabUnavailable("schema_mismatch", key)


def _coerce(column: str, value: object) -> object:
    if value is None or value == "":
        return None
    if column in _DATES:
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value))
    if column in _INTS:
        return int(value)  # type: ignore[arg-type]
    if column in _FLOATS:
        converted = _converted_float(column, value)
        if converted is not None or _looks_like_raw_fixed(column, value):
            return converted
        return float(value)  # type: ignore[arg-type]
    return value


def _looks_like_raw_fixed(column: str, value: object) -> bool:
    text = str(value).strip()
    if not text.isdigit():
        return False
    if column == "win_odds":
        return len(text) == 4
    if column in {"last_3f", "last_4f"}:
        return len(text) == 3
    if column.startswith("total_"):
        return len(text) == 4
    if column.startswith("lap_"):
        return len(text) == 3
    return False


def _converted_float(column: str, value: object) -> float | None:
    if column == "win_odds":
        return parse_win_odds(value) if _looks_like_raw_fixed(column, value) else None
    if column == "last_3f":
        return parse_last_3f(value) if _looks_like_raw_fixed(column, value) else None
    if column == "last_4f":
        return parse_last_4f(value) if _looks_like_raw_fixed(column, value) else None
    if column.startswith("total_") and _looks_like_raw_fixed(column, value):
        return parse_workout_total(value)
    if column.startswith("lap_") and _looks_like_raw_fixed(column, value):
        return parse_workout_lap(value)
    return None


def _row_dict(row: sqlite3.Row, columns: tuple[str, ...]) -> dict[str, object]:
    present = set(row.keys())
    return {column: _coerce(column, row[column]) for column in columns if column in present}


class DatalabReader:
    """スナップショットを 1 回開き、馬の一覧を ``IN`` で読む。"""

    def __init__(self, conn: sqlite3.Connection, meta: dict[str, str], path: Path):
        self._conn = conn
        self.meta = meta
        self.path = path
        self.schema_version = meta["schema_version"]
        self.db_as_of = date.fromisoformat(meta["db_as_of"])
        self.results_as_of = date.fromisoformat(meta["results_as_of"])
        self.entries_as_of = date.fromisoformat(meta["entries_as_of"])
        self.created_at = datetime.fromisoformat(meta["created_at_jst"])
        self.workouts_slop_as_of = _meta_date(meta, "workouts_slop_as_of")
        self.workouts_wood_as_of = _meta_date(meta, "workouts_wood_as_of")
        tables = dict(REQUIRED_TABLES)
        if self.schema_version == "2":
            tables.update(V2_TABLES)
        self._have = {table: _columns(conn, table) for table in tables}

    def table_columns(self, table: str) -> set[str]:
        """表の列。無い表は空集合。必須スキーマの検査はしない。"""
        if table in self._have:
            return set(self._have[table])
        return _columns(self._conn, table)

    def has_table(self, table: str) -> bool:
        """任意の表があるか。v2 に無い払戻・オッズ表の欠損判定に使う。"""
        return bool(self.table_columns(table))

    def fetch_table(self, table: str) -> list[dict[str, object]]:
        """任意の表の全行。表が無い、または空なら空リスト。落とさない。"""
        columns = self.table_columns(table)
        if not columns:
            return []
        chosen = ", ".join(sorted(columns))
        try:
            rows = self._conn.execute(f"SELECT {chosen} FROM {table}").fetchall()
        except sqlite3.Error:
            return []
        found: list[dict[str, object]] = []
        for row in rows:
            found.append({column: row[column] for column in row.keys()})
        return found

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> DatalabReader:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _select(self, table: str, columns: tuple[str, ...]) -> list[str]:
        have = self._have[table]
        return [column for column in columns if column in have]

    def _fetch(
        self,
        table: str,
        columns: tuple[str, ...],
        kettos: list[str],
        extra_sql: str = "",
        extra: tuple[object, ...] = (),
    ) -> list[dict[str, object]]:
        if not kettos:
            return []
        chosen = self._select(table, columns)
        marks = ",".join("?" for _ in kettos)
        sql = (
            f"SELECT {', '.join(chosen)} FROM {table} "
            f"WHERE ketto_toroku_bango IN ({marks}) {extra_sql}"
        )
        rows = self._conn.execute(sql, (*kettos, *extra)).fetchall()
        return [_row_dict(row, columns) for row in rows]

    def horses(self, kettos: list[str]) -> dict[str, dict[str, object]]:
        found = self._fetch("horses", HORSE_COLUMNS, kettos)
        return {str(row["ketto_toroku_bango"]): row for row in found}

    def ancestors(self, kettos: list[str]) -> dict[str, list[dict[str, object]]]:
        rows = self._fetch(
            "horse_ancestors",
            ANCESTOR_COLUMNS,
            kettos,
            "ORDER BY slot",
        )
        grouped: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            grouped.setdefault(str(row["ketto_toroku_bango"]), []).append(row)
        return grouped

    def stats(self, kettos: list[str]) -> dict[str, list[dict[str, object]]]:
        rows = self._fetch("horse_stats", STAT_COLUMNS, kettos)
        grouped: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            grouped.setdefault(str(row["ketto_toroku_bango"]), []).append(row)
        return grouped

    def all_horses(self) -> dict[str, dict[str, object]]:
        """``horses`` の全行。産駒の増分で父・母父の繁殖登録番号を引く。"""
        chosen = self._select("horses", HORSE_COLUMNS)
        rows = self._conn.execute(f"SELECT {', '.join(chosen)} FROM horses").fetchall()
        return {str(row["ketto_toroku_bango"]): _row_dict(row, HORSE_COLUMNS) for row in rows}

    def sire_going_rows(self) -> list[dict[str, object]]:
        """``sire_going`` の全行。表が空なら空リスト。"""
        chosen = self._select("sire_going", SIRE_GOING_COLUMNS)
        if not chosen:
            return []
        rows = self._conn.execute(f"SELECT {', '.join(chosen)} FROM sire_going").fetchall()
        return [_row_dict(row, SIRE_GOING_COLUMNS) for row in rows]

    def confirmed_runs(
        self,
        kettos: list[str],
        *,
        before: date,
        on_or_before: date,
    ) -> dict[str, list[dict[str, object]]]:
        """``before`` より前、``on_or_before`` 以前、確定の ``data_kubun``。20走の上限は付けない。"""
        rows = self._fetch(
            "runs",
            RUN_COLUMNS,
            kettos,
            "AND race_date < ? AND race_date <= ? ORDER BY race_date DESC",
            (before.isoformat(), on_or_before.isoformat()),
        )
        grouped: dict[str, list[dict[str, object]]] = {ketto: [] for ketto in kettos}
        for row in rows:
            if not is_confirmed_data_kubun(row.get("data_kubun")):
                continue
            grouped.setdefault(str(row["ketto_toroku_bango"]), []).append(row)
        return grouped

    def runs(self, kettos: list[str], *, before: date) -> dict[str, list[dict[str, object]]]:
        """``before`` より前で、確定日以前。確定の ``data_kubun`` の行だけ。最大 20 走。"""
        rows = self._fetch(
            "runs",
            RUN_COLUMNS,
            kettos,
            "AND race_date < ? AND race_date <= ? ORDER BY race_date DESC",
            (before.isoformat(), self.db_as_of.isoformat()),
        )
        grouped: dict[str, list[dict[str, object]]] = {ketto: [] for ketto in kettos}
        for row in rows:
            kubun = row.get("data_kubun")
            if not is_confirmed_data_kubun(kubun):
                continue
            ketto = str(row["ketto_toroku_bango"])
            bucket = grouped.setdefault(ketto, [])
            if len(bucket) >= _MAX_RUNS:
                continue
            bucket.append(row)
        return grouped

    def workouts_as_of(self) -> tuple[date | None, date | None]:
        """坂路とウッドの最終日。v1、または空の表は ``None``。"""
        if self.schema_version != "2":
            return None, None
        return self.workouts_slop_as_of, self.workouts_wood_as_of

    def workouts(
        self,
        kettos: list[str],
        *,
        before: date,
        window_days: int,
    ) -> WorkoutRead:
        """対象日より前、窓の中、各表の as_of 以前。新しい順。先の日は混ぜない。"""
        empty = {ketto: [] for ketto in kettos}
        if self.schema_version != "2":
            return WorkoutRead(
                False, "snapshot_v1_no_workouts", empty, {ketto: [] for ketto in kettos}
            )
        start = before - timedelta(days=window_days)
        slop = self._workouts(
            "workouts_slop",
            SLOP_COLUMNS,
            _SLOP_CLOCKS,
            kettos,
            before,
            start,
            self.workouts_slop_as_of,
        )
        wood = self._workouts(
            "workouts_wood",
            WOOD_COLUMNS,
            _WOOD_CLOCKS,
            kettos,
            before,
            start,
            self.workouts_wood_as_of,
        )
        return WorkoutRead(True, None, slop, wood)

    def meeting_days(self) -> list[date] | None:
        """開催日。v1 は ``None``（曜日から推測しない）。"""
        if self.schema_version != "2" or "meeting_days" not in self._have:
            return None
        rows = self._conn.execute("SELECT kaisaibi FROM meeting_days ORDER BY kaisaibi").fetchall()
        days: list[date] = []
        for row in rows:
            if row[0] is None:
                continue
            parsed = _parse_meta_date(str(row[0]))
            if parsed is not None:
                days.append(parsed)
        return days

    def _workouts(
        self,
        table: str,
        columns: tuple[str, ...],
        clocks: tuple[str, ...],
        kettos: list[str],
        before: date,
        start: date,
        as_of: date | None,
    ) -> dict[str, list[dict[str, object]]]:
        grouped: dict[str, list[dict[str, object]]] = {ketto: [] for ketto in kettos}
        if as_of is None or not kettos:
            return grouped
        rows = self._fetch(
            table,
            columns,
            kettos,
            "AND workout_date < ? AND workout_date >= ? AND workout_date <= ? "
            "ORDER BY workout_date DESC, workout_time DESC",
            (before.isoformat(), start.isoformat(), as_of.isoformat()),
        )
        for row in rows:
            if not is_valid_workout_kubun(row.get("data_kubun")):
                continue
            if all(row.get(column) is None for column in clocks):
                continue
            grouped.setdefault(str(row["ketto_toroku_bango"]), []).append(row)
        return grouped


def open_snapshot(path: str | Path | None = None) -> DatalabReader:
    """読み取り専用で開く。無い、壊れている、版が違うときは ``DatalabUnavailable``。"""
    location = resolve_snapshot_path(path)
    if not location.is_file():
        raise DatalabUnavailable("not_found", str(location))
    uri = _ro_uri(location)
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=30)
    except sqlite3.Error as exc:
        raise DatalabUnavailable("unreadable", str(exc)) from exc
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only=ON")
        meta = _load_meta(conn)
    except DatalabUnavailable:
        conn.close()
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise DatalabUnavailable("unreadable", str(exc)) from exc
    return DatalabReader(conn, meta, location)
