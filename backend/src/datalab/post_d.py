"""最終確定日より後の確定結果を、box 側に蓄積する。

同じレースを二度記録しても 1 行のまま。払戻と最終単勝は確定かつ complete のときだけ残す。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from backend.datalab.codes import ijo_label
from backend.datalab.ids import normalize_registration, race_code_from_parts, race_key
from backend.datalab.snapshot_schema import RUN_COLUMNS
from backend.models.race import Race, RacePayout, SettledFinisher, SettledRaceResult
from backend.scrapers.race_ids import (
    VENUE_BY_NAME,
    parse_project_race_id,
    parse_race_id,
    project_parts_on_date,
)
from backend.utils.date_utils import tokyo_now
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
    payouts = """
        race_key TEXT NOT NULL,
        bet_type TEXT NOT NULL,
        combination TEXT NOT NULL,
        payout INTEGER NOT NULL,
        popularity INTEGER,
        source TEXT,
        fetched_at TEXT,
        PRIMARY KEY (race_key, bet_type, combination, payout)
    """
    days = """
        race_date TEXT PRIMARY KEY,
        complete INTEGER NOT NULL,
        fetched_at TEXT
    """
    return (
        f"CREATE TABLE IF NOT EXISTS settled_runs ({runs}); "
        f"CREATE TABLE IF NOT EXISTS settled_races ({races}); "
        f"CREATE TABLE IF NOT EXISTS settled_payouts ({payouts}); "
        f"CREATE TABLE IF NOT EXISTS settled_days ({days});"
    )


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
        self._ensure_columns()
        self._conn.commit()

    def _ensure_columns(self) -> None:
        have = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(settled_runs)")}
        if "horse_name" not in have:
            self._conn.execute("ALTER TABLE settled_runs ADD COLUMN horse_name TEXT")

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

    def day_complete(self, raced: date) -> bool:
        """その開催日の確定結果を取り終えたか。途中再開で日を飛ばす。"""
        row = self._conn.execute(
            "SELECT complete FROM settled_days WHERE race_date = ?",
            (raced.isoformat(),),
        ).fetchone()
        return row is not None and int(row[0]) == 1

    def mark_day_complete(self, raced: date, *, fetched_at: str | None = None) -> None:
        """開催日を蓄積済みにする。同じ日の再実行は上書きする。"""
        self._conn.execute(
            "INSERT INTO settled_days (race_date, complete, fetched_at) VALUES (?, 1, ?) "
            "ON CONFLICT(race_date) DO UPDATE SET complete=1, fetched_at=excluded.fetched_at",
            (raced.isoformat(), fetched_at),
        )
        self._conn.commit()

    def race_keys_on(self, raced: date) -> list[str]:
        rows = self._conn.execute(
            "SELECT race_key FROM settled_races WHERE race_date = ? ORDER BY race_key",
            (raced.isoformat(),),
        ).fetchall()
        return [str(row[0]) for row in rows]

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
        project = parse_project_race_id(settled.race_id)
        raced = (
            settled.race_date
            or (race.race_date if race is not None else None)
            or (project.race_date if project is not None else None)
            or parsed.race_date
        )
        venue_code = None
        race_no = race.race_number if race is not None else None
        if raced is not None:
            parts = project_parts_on_date(settled.race_id, raced)
            if parts is not None:
                venue_code, race_no = parts
        if venue_code is None and race is not None and race.venue_code:
            venue_code = race.venue_code
        if venue_code is None and settled.venue:
            venue_code = VENUE_BY_NAME.get(settled.venue)
        if venue_code is None and project is not None:
            venue_code = project.venue_code
        if venue_code is None and parsed.venue_code:
            venue_code = parsed.venue_code
        if race_no is None and project is not None:
            race_no = project.race_number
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
        columns = ["race_key", "fetched_at", "source", "horse_name", *RUN_COLUMNS]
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
        payout_rows = [
            (
                key,
                payout.bet_type,
                payout.combination,
                payout.payout,
                payout.popularity,
                payout.source or POST_D_SOURCE,
                fetched,
            )
            for payout in settled.payouts
            if payout.payout > 0
        ]
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.executemany(sql, rows)
            self._conn.execute(delete_sql, (key, *kept))
            self._conn.execute(race_sql, race_values)
            self._conn.execute("DELETE FROM settled_payouts WHERE race_key = ?", (key,))
            if payout_rows:
                self._conn.executemany(
                    "INSERT INTO settled_payouts ("
                    "race_key, bet_type, combination, payout, popularity, source, fetched_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    payout_rows,
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return RecordOutcome(True)

    def settled_for(self, race_key_value: str) -> SettledRaceResult | None:
        """蓄積した 1 レース。無ければ ``None``。"""
        race = self._conn.execute(
            "SELECT * FROM settled_races WHERE race_key = ?",
            (race_key_value,),
        ).fetchone()
        if race is None:
            return None
        runs = self._conn.execute(
            "SELECT * FROM settled_runs WHERE race_key = ? ORDER BY umaban",
            (race_key_value,),
        ).fetchall()
        payouts = self._conn.execute(
            "SELECT * FROM settled_payouts WHERE race_key = ? ORDER BY bet_type, combination",
            (race_key_value,),
        ).fetchall()
        raced = date.fromisoformat(str(race["race_date"])) if race["race_date"] else None
        stamp = _stamp(race["fetched_at"])
        finishers = [_finisher_from_store(row, stamp) for row in runs]
        race_id = race_key_value
        return SettledRaceResult(
            race_id=race_id,
            race_name=race["race_name"],
            race_date=raced,
            venue=race["venue"],
            distance=race["distance"],
            track_type=race["track_type"],
            track_condition=race["going"],
            weather=race["weather"],
            race_class=race["class_name"],
            race_grade=race["grade"],
            entry_count=race["field_size"],
            fetched_at=stamp,
            source="post_d",
            complete=bool(finishers),
            result_phase="confirmed" if finishers else None,
            results=finishers,
            payouts=[
                RacePayout(
                    bet_type=str(row["bet_type"]),
                    combination=str(row["combination"]),
                    payout=int(row["payout"]),
                    popularity=row["popularity"],
                    source="post_d",
                    fetched_at=stamp,
                )
                for row in payouts
            ],
        )

    def settled_on(self, raced: date) -> list[SettledRaceResult]:
        found: list[SettledRaceResult] = []
        for key in self.race_keys_on(raced):
            item = self.settled_for(key)
            if item is not None:
                found.append(item)
        return found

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


def _stamp(raw: object):
    if raw:
        try:
            parsed = datetime_from(str(raw))
            if parsed is not None:
                return parsed
        except ValueError:
            pass
    return tokyo_now()


def datetime_from(text: str):
    from datetime import datetime

    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _finisher_from_store(row: sqlite3.Row, stamp) -> SettledFinisher:
    abnormal = row["abnormal"] if "abnormal" in row.keys() else None
    status = {
        "取消": "scratched",
        "除外": "excluded",
        "中止": "did_not_finish",
        "失格": "disqualified",
    }.get(str(abnormal) if abnormal else "", "finished")
    rank = row["finish_order"] if status == "finished" else None
    corners = []
    for column in ("corner1", "corner2", "corner3", "corner4"):
        value = row[column] if column in row.keys() else None
        if value:
            corners.append(str(int(value)))
    name = row["horse_name"] if "horse_name" in row.keys() else None
    return SettledFinisher(
        rank=rank,
        status=status,  # type: ignore[arg-type]
        status_label=None if status == "finished" else (str(abnormal) if abnormal else None),
        bracket_number=row["wakuban"],
        horse_number=row["umaban"],
        horse_name=name,
        horse_id=row["ketto_toroku_bango"],
        weight=row["weight_carried"],
        jockey_name=row["jockey"],
        finish_time=row["finish_time"],
        margin=row["margin"],
        last_3f=row["last_3f"],
        popularity=row["popularity"],
        odds=row["win_odds"],
        passing_order="-".join(corners) if corners else None,
        horse_weight=row["body_weight"],
        horse_weight_diff=row["body_weight_diff"],
        source="post_d",
        fetched_at=stamp,
    )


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
        "horse_name": finisher.horse_name,
    }
    return tuple(
        values[column] for column in ("race_key", "fetched_at", "source", "horse_name", *RUN_COLUMNS)
    )
