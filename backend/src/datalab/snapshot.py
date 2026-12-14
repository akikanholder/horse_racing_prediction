"""収集用スナップショットを読み取り専用で開く。実 DB は開かない。"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime
from pathlib import Path

from backend.datalab.codes import is_confirmed_data_kubun
from backend.datalab.snapshot_schema import (
    ANCESTOR_COLUMNS,
    HORSE_COLUMNS,
    META_ALLOW_EMPTY,
    REQUIRED_META,
    REQUIRED_TABLES,
    RUN_COLUMNS,
    SCHEMA_VERSION,
    STAT_COLUMNS,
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
    }
)
_FLOATS = frozenset({"weight_carried", "last_3f", "last_4f", "win_odds"})
_DATES = frozenset({"race_date", "birth_date", "as_of"})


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


def _parse_meta_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _load_meta(conn: sqlite3.Connection) -> dict[str, str]:
    for table, columns in REQUIRED_TABLES.items():
        have = _columns(conn, table)
        if not have or any(column not in have for column in columns):
            raise DatalabUnavailable("schema_mismatch", table)
    meta: dict[str, str] = {}
    for row in conn.execute("SELECT key, value FROM meta"):
        meta[str(row[0])] = "" if row[1] is None else str(row[1])
    for key in REQUIRED_META:
        if key not in meta:
            raise DatalabUnavailable("schema_mismatch", f"missing {key}")
        if key not in META_ALLOW_EMPTY and not meta[key].strip():
            raise DatalabUnavailable("schema_mismatch", f"empty {key}")
    if meta["schema_version"] != SCHEMA_VERSION:
        raise DatalabUnavailable("schema_mismatch", "schema_version")
    if meta["db_as_of"] != meta["results_as_of"]:
        raise DatalabUnavailable("schema_mismatch", "db_as_of")
    for key in ("db_as_of", "results_as_of", "entries_as_of"):
        if _parse_meta_date(meta[key]) is None:
            raise DatalabUnavailable("schema_mismatch", key)
    try:
        datetime.fromisoformat(meta["created_at_jst"])
    except ValueError as exc:
        raise DatalabUnavailable("schema_mismatch", "created_at_jst") from exc
    return meta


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
        return float(value)  # type: ignore[arg-type]
    return value


def _row_dict(row: sqlite3.Row, columns: tuple[str, ...]) -> dict[str, object]:
    present = set(row.keys())
    return {column: _coerce(column, row[column]) for column in columns if column in present}


class DatalabReader:
    """スナップショットを 1 回開き、馬の一覧を ``IN`` で読む。"""

    def __init__(self, conn: sqlite3.Connection, meta: dict[str, str], path: Path):
        self._conn = conn
        self.meta = meta
        self.path = path
        self.db_as_of = date.fromisoformat(meta["db_as_of"])
        self.results_as_of = date.fromisoformat(meta["results_as_of"])
        self.entries_as_of = date.fromisoformat(meta["entries_as_of"])
        self.created_at = datetime.fromisoformat(meta["created_at_jst"])
        self._have = {table: _columns(conn, table) for table in REQUIRED_TABLES}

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

    def runs(self, kettos: list[str], *, before: date) -> dict[str, list[dict[str, object]]]:
        """``before`` より前で、確定日以前。``data_kubun`` が確定以外の行は除く。最大 20 走。"""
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
            if kubun is not None and str(kubun).strip() and not is_confirmed_data_kubun(kubun):
                continue
            ketto = str(row["ketto_toroku_bango"])
            bucket = grouped.setdefault(ketto, [])
            if len(bucket) >= _MAX_RUNS:
                continue
            bucket.append(row)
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
