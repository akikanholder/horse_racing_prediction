"""最終確定日より後の確定結果を、box 側に蓄積する。

払戻は保存しない（PR-6）。同じレースを二度記録しても 1 行のまま。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from backend.datalab.codes import ijo_label
from backend.datalab.ids import normalize_registration, race_code_from_parts, race_key
from backend.datalab.snapshot_schema import RUN_COLUMNS
from backend.models.race import Race, SettledFinisher, SettledRaceResult
from backend.scrapers.race_ids import parse_race_id
from backend.utils.host_policy import state_dir

POST_D_SOURCE = "jra_accessS"
_STATUS_CODE = {
    "scratched": "1",
    "excluded": "2",
    "did_not_finish": "3",
    "disqualified": "4",
}
_INTS = frozenset(
    {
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
    }
)
_REALS = frozenset({"weight_carried", "last_3f", "last_4f", "win_odds"})


@dataclass
class RecordOutcome:
    """記録したか。``reason`` があるときだけ呼び出し側が warning にする。"""

    recorded: bool
    reason: str | None = None


def default_post_d_path() -> Path:
    """``state_dir()/datalab/post_d.sqlite``。"""
    return state_dir() / "datalab" / "post_d.sqlite"


def _column_type(column: str) -> str:
    if column in _INTS:
        return "INTEGER"
    if column in _REALS:
        return "REAL"
    return "TEXT"


def _create_sql() -> str:
    run_columns = []
    for column in RUN_COLUMNS:
        if column == "ketto_toroku_bango":
            run_columns.append("ketto_toroku_bango TEXT NOT NULL")
        else:
            run_columns.append(f"{column} {_column_type(column)}")
    runs = ", ".join(
        [
            "race_key TEXT NOT NULL",
            "fetched_at TEXT",
            "source TEXT NOT NULL",
            *run_columns,
            "PRIMARY KEY (race_key, ketto_toroku_bango)",
        ]
    )
    races = """
        race_key TEXT PRIMARY KEY,
        race_date TEXT,
        venue_code TEXT,
        venue TEXT,
        race_no INTEGER,
        race_name TEXT,
        grade TEXT,
        class_name TEXT,
        track_type TEXT,
        distance INTEGER,
        going TEXT,
        weather TEXT,
        field_size INTEGER,
        fetched_at TEXT
    """
    return f"CREATE TABLE IF NOT EXISTS settled_runs ({runs}); CREATE TABLE IF NOT EXISTS settled_races ({races});"


def _corners(passing: str | None) -> tuple[int | None, int | None, int | None, int | None]:
    if not passing:
        return (None, None, None, None)
    numbers: list[int | None] = []
    for part in passing.split("-"):
        piece = part.strip()
        numbers.append(int(piece) if piece.isdigit() else None)
    while len(numbers) < 4:
        numbers.append(None)
    return (numbers[0], numbers[1], numbers[2], numbers[3])


class PostDStore:
    """蓄積ストア。``timeout=30`` と ``BEGIN IMMEDIATE`` でプロセス間の上書きを待つ。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_post_d_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_create_sql())
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PostDStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def has_race(self, race_key_value: str) -> bool:
        """このレースを既に記録したか。遡及取得（PR-6）が二重に取りに行かないために使う。"""
        row = self._conn.execute(
            "SELECT 1 FROM settled_races WHERE race_key = ?",
            (race_key_value,),
        ).fetchone()
        return row is not None

    def accumulated_through(self) -> date | None:
        """記録した確定結果の最新開催日。"""
        row = self._conn.execute("SELECT MAX(race_date) FROM settled_races").fetchone()
        if row is None or row[0] is None:
            return None
        return date.fromisoformat(str(row[0]))

    def meeting_dates(self) -> set[date]:
        """確定結果を記録した開催日。"""
        rows = self._conn.execute("SELECT DISTINCT race_date FROM settled_races").fetchall()
        return {date.fromisoformat(str(row[0])) for row in rows if row[0]}

    def record_settled(self, settled: SettledRaceResult, race: Race | None = None) -> RecordOutcome:
        """確定かつ ``complete`` のときだけ書く。登録番号の無い行は入れない。"""
        if settled.result_phase != "confirmed" or not settled.complete:
            return RecordOutcome(False)
        parsed = parse_race_id(settled.race_id)
        raced = (
            settled.race_date or (race.race_date if race is not None else None) or parsed.race_date
        )
        venue_code = None
        if race is not None and race.venue_code:
            venue_code = race.venue_code
        elif parsed.venue_code:
            venue_code = parsed.venue_code
        race_no = race.race_number if race is not None else parsed.race_number
        if race_no is None:
            race_no = parsed.race_number
        key = race_key(raced, venue_code, race_no)
        if key is None or raced is None:
            return RecordOutcome(False, "post_d record skipped: race key")
        kai = race.round_number if race is not None else None
        nichime = race.day_number if race is not None else None
        if kai is None:
            kai = parsed.kai
        if nichime is None:
            nichime = parsed.day_number
        code = race_code_from_parts(
            race_date=raced,
            venue_code=venue_code,
            kai=kai,
            nichime=nichime,
            race_no=race_no,
        )
        venue = settled.venue or (race.venue if race is not None else None) or parsed.venue
        winner = _winner_name(settled.results)
        fetched = settled.fetched_at.isoformat()
        rows = []
        for finisher in settled.results:
            ketto = normalize_registration(finisher.horse_id)
            if ketto is None:
                continue
            rows.append(
                _finisher_row(
                    finisher,
                    race_key_value=key,
                    race_code=code,
                    race_date=raced,
                    venue_code=venue_code,
                    venue=venue,
                    race_no=race_no,
                    kai=kai,
                    nichime=nichime,
                    settled=settled,
                    race=race,
                    winner=winner,
                    fetched_at=fetched,
                )
            )
        if not rows:
            return RecordOutcome(False, "post_d record skipped: no registration number")
        columns = ["race_key", "fetched_at", "source", *RUN_COLUMNS]
        assignments = ", ".join(
            f"{column}=excluded.{column}"
            for column in columns
            if column not in {"race_key", "ketto_toroku_bango"}
        )
        placeholders = ", ".join("?" for _ in columns)
        sql = (
            f"INSERT INTO settled_runs ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT(race_key, ketto_toroku_bango) DO UPDATE SET {assignments}"
        )
        race_sql = (
            "INSERT INTO settled_races ("
            "race_key, race_date, venue_code, venue, race_no, race_name, grade, class_name, "
            "track_type, distance, going, weather, field_size, fetched_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(race_key) DO UPDATE SET "
            "race_date=excluded.race_date, venue_code=excluded.venue_code, venue=excluded.venue, "
            "race_no=excluded.race_no, race_name=excluded.race_name, grade=excluded.grade, "
            "class_name=excluded.class_name, track_type=excluded.track_type, "
            "distance=excluded.distance, going=excluded.going, weather=excluded.weather, "
            "field_size=excluded.field_size, fetched_at=excluded.fetched_at"
        )
        race_values = (
            key,
            raced.isoformat(),
            venue_code,
            venue,
            race_no,
            settled.race_name,
            settled.race_grade,
            settled.race_class,
            settled.track_type,
            settled.distance,
            settled.track_condition,
            settled.weather,
            settled.entry_count,
            fetched,
        )
        ketto_index = columns.index("ketto_toroku_bango")
        kept = [str(row[ketto_index]) for row in rows]
        marks = ", ".join("?" for _ in kept)
        delete_sql = (
            f"DELETE FROM settled_runs WHERE race_key = ? AND ketto_toroku_bango NOT IN ({marks})"
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(sql, rows)
            self._conn.execute(delete_sql, (key, *kept))
            self._conn.execute(race_sql, race_values)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return RecordOutcome(True)

    def runs_for(
        self,
        ketto: str,
        *,
        after: date,
        before: date | None,
    ) -> list[dict[str, object]]:
        """``after`` より後、``before`` より前の走。新しい順。"""
        return self.runs_for_many([ketto], after=after, before=before).get(ketto, [])

    def runs_for_many(
        self,
        kettos: list[str],
        *,
        after: date,
        before: date | None,
    ) -> dict[str, list[dict[str, object]]]:
        grouped: dict[str, list[dict[str, object]]] = {ketto: [] for ketto in kettos}
        if not kettos:
            return grouped
        marks = ",".join("?" for _ in kettos)
        sql = f"SELECT * FROM settled_runs WHERE ketto_toroku_bango IN ({marks}) AND race_date > ?"
        params: list[object] = [*kettos, after.isoformat()]
        if before is not None:
            sql += " AND race_date < ?"
            params.append(before.isoformat())
        sql += " ORDER BY race_date DESC"
        for row in self._conn.execute(sql, params):
            item = {column: row[column] for column in row.keys()}
            if item.get("race_date"):
                item["race_date"] = date.fromisoformat(str(item["race_date"]))
            grouped.setdefault(str(item["ketto_toroku_bango"]), []).append(item)
        return grouped

    def runs_between(
        self,
        *,
        after: date,
        before: date | None,
    ) -> list[dict[str, object]]:
        """``after`` より後、``before`` より前の確定走。産駒の増分が全頭を見る。"""
        sql = "SELECT * FROM settled_runs WHERE race_date > ?"
        params: list[object] = [after.isoformat()]
        if before is not None:
            sql += " AND race_date < ?"
            params.append(before.isoformat())
        sql += " ORDER BY race_date ASC, race_key ASC"
        found: list[dict[str, object]] = []
        for row in self._conn.execute(sql, params):
            item = {column: row[column] for column in row.keys()}
            if item.get("race_date"):
                item["race_date"] = date.fromisoformat(str(item["race_date"]))
            found.append(item)
        return found


def _winner_name(results: list[SettledFinisher]) -> str | None:
    winners = [row.horse_name for row in results if row.rank == 1 and row.horse_name]
    if len(winners) == 1:
        return winners[0]
    return None


def _finisher_row(
    finisher: SettledFinisher,
    *,
    race_key_value: str,
    race_code: str | None,
    race_date: date,
    venue_code: str | None,
    venue: str | None,
    race_no: int | None,
    kai: int | None,
    nichime: int | None,
    settled: SettledRaceResult,
    race: Race | None,
    winner: str | None,
    fetched_at: str,
) -> tuple[object, ...]:
    corners = _corners(finisher.passing_order)
    own_winner = None if finisher.rank == 1 else winner
    abnormal = ijo_label(_STATUS_CODE[finisher.status]) if finisher.status in _STATUS_CODE else None
    direction = race.direction if race is not None else None
    values = {
        "race_key": race_key_value,
        "fetched_at": fetched_at,
        "source": POST_D_SOURCE,
        "ketto_toroku_bango": normalize_registration(finisher.horse_id),
        "race_code": race_code,
        "race_date": race_date.isoformat(),
        "venue_code": venue_code,
        "venue": venue,
        "race_no": race_no,
        "kai": kai,
        "nichime": nichime,
        "race_name": settled.race_name,
        "grade": settled.race_grade,
        "class_name": settled.race_class,
        "track_type": settled.track_type,
        "direction": direction,
        "distance": settled.distance,
        "going": settled.track_condition,
        "weather": settled.weather,
        "field_size": settled.entry_count,
        "wakuban": finisher.bracket_number,
        "umaban": finisher.horse_number,
        "finish_order": finisher.rank,
        "abnormal": abnormal,
        "jockey": finisher.jockey_name,
        "weight_carried": finisher.weight,
        "body_weight": finisher.horse_weight,
        "body_weight_diff": finisher.horse_weight_diff,
        "finish_time": finisher.finish_time,
        "margin": finisher.margin,
        "corner1": corners[0],
        "corner2": corners[1],
        "corner3": corners[2],
        "corner4": corners[3],
        "last_3f": finisher.last_3f,
        "last_4f": None,
        "win_odds": finisher.odds,
        "popularity": finisher.popularity,
        "prize_yen": None,
        "winner_name": own_winner,
        "running_style": None,
        "data_kubun": None,
    }
    return tuple(values[column] for column in ("race_key", "fetched_at", "source", *RUN_COLUMNS))
