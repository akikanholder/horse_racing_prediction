"""スナップショット v1 / v2 の表・列・必須メタ。書き出し（PR-7）と読み取りが同じ定義を使う。

標準ライブラリだけ。値の意味は ``docs/datalab-snapshot.md``。
``SCHEMA_VERSION`` は今の版。読み取りは ``ACCEPTED_SCHEMA_VERSIONS`` を受ける。
"""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = "2"
ACCEPTED_SCHEMA_VERSIONS = frozenset({"1", "2"})

REQUIRED_META: tuple[str, ...] = (
    "schema_version",
    "db_as_of",
    "results_as_of",
    "entries_as_of",
    "created_at_jst",
    "source_db_size_bytes",
    "source_db_mtime_jst",
    "source_last_heartbeat",
    "active_rule",
    "provisional_digest",
    "provisional_unconfirmed",
    "etl_mode",
    "etl_current_dataspec",
    "etl_started_at",
    "etl_message",
)

# 空文字を許す。未確定が一つも無いときと、ETL の message が空のとき。
META_ALLOW_EMPTY = frozenset({"provisional_unconfirmed", "etl_message"})

# v2 で足すメタ。as_of は表が空のとき空文字を許す。
V2_REQUIRED_META: tuple[str, ...] = (
    "workouts_slop_as_of",
    "workouts_wood_as_of",
    "workouts_window_days",
    "workouts_slop_rows",
    "workouts_wood_rows",
    "source_slop_state",
    "source_wood_state",
    "meeting_days_as_of",
)
V2_META_ALLOW_EMPTY = frozenset({"workouts_slop_as_of", "workouts_wood_as_of"})

HORSE_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "name",
    "sex",
    "birth_date",
    "coat_color",
    "sire_no",
    "sire_name",
    "dam_no",
    "dam_name",
    "damsire_no",
    "damsire_name",
    "tozai",
    "trainer_name",
    "owner_name",
    "retired",
    "career_starts",
    "career_1",
    "career_2",
    "career_3",
    "career_prize_yen",
)

ANCESTOR_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "slot",
    "breeding_no",
    "name",
)

RUN_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "race_code",
    "race_date",
    "venue_code",
    "venue",
    "race_no",
    "kai",
    "nichime",
    "race_name",
    "grade",
    "class_name",
    "track_type",
    "direction",
    "distance",
    "going",
    "weather",
    "field_size",
    "wakuban",
    "umaban",
    "finish_order",
    "abnormal",
    "jockey",
    "weight_carried",
    "body_weight",
    "body_weight_diff",
    "finish_time",
    "margin",
    "corner1",
    "corner2",
    "corner3",
    "corner4",
    "last_3f",
    "last_4f",
    "win_odds",
    "popularity",
    "prize_yen",
    "winner_name",
    "running_style",
    "data_kubun",
)

STAT_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "scope",
    "key",
    "n1",
    "n2",
    "n3",
    "n_out",
    "starts",
    "source",
    "as_of",
)

SIRE_GOING_COLUMNS: tuple[str, ...] = (
    "sire_no",
    "role",
    "surface",
    "going",
    "n1",
    "n2",
    "n3",
    "n_out",
    "starts",
    "horses",
    "as_of",
    "source",
)


def _furlong_columns(start: int, stop: int) -> tuple[str, ...]:
    """``start`` から ``stop`` まで（両端を含む）の合計とラップ。1F の合計は作らない。"""
    columns: list[str] = []
    furlong = start
    while furlong >= stop:
        if furlong > 1:
            columns.append(f"total_{furlong}f")
        columns.append(f"lap_{furlong}f")
        furlong -= 1
    return tuple(columns)


SLOP_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "tracen",
    "workout_date",
    "workout_time",
    *_furlong_columns(4, 1),
    "data_kubun",
)

WOOD_COLUMNS: tuple[str, ...] = (
    "ketto_toroku_bango",
    "tracen",
    "workout_date",
    "workout_time",
    "course",
    "direction",
    *_furlong_columns(10, 1),
    "data_kubun",
)

MEETING_DAY_COLUMNS: tuple[str, ...] = ("kaisaibi",)

STAT_SCOPES = frozenset({"career", "venue_surface", "surface_distance", "going", "direction"})
INCREMENT_SCOPES = ("career", "venue_surface", "surface_distance", "going")

REQUIRED_TABLES: dict[str, tuple[str, ...]] = {
    "meta": ("key", "value"),
    "horses": HORSE_COLUMNS,
    "horse_ancestors": ANCESTOR_COLUMNS,
    "runs": RUN_COLUMNS,
    "horse_stats": STAT_COLUMNS,
    "sire_going": SIRE_GOING_COLUMNS,
}

V2_TABLES: dict[str, tuple[str, ...]] = {
    "workouts_slop": SLOP_COLUMNS,
    "workouts_wood": WOOD_COLUMNS,
    "meeting_days": MEETING_DAY_COLUMNS,
}

SNAPSHOT_DDL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS horses (
    ketto_toroku_bango TEXT PRIMARY KEY,
    name TEXT,
    sex TEXT,
    birth_date TEXT,
    coat_color TEXT,
    sire_no TEXT,
    sire_name TEXT,
    dam_no TEXT,
    dam_name TEXT,
    damsire_no TEXT,
    damsire_name TEXT,
    tozai TEXT,
    trainer_name TEXT,
    owner_name TEXT,
    retired INTEGER,
    career_starts INTEGER,
    career_1 INTEGER,
    career_2 INTEGER,
    career_3 INTEGER,
    career_prize_yen INTEGER
);
CREATE TABLE IF NOT EXISTS horse_ancestors (
    ketto_toroku_bango TEXT NOT NULL,
    slot INTEGER NOT NULL,
    breeding_no TEXT,
    name TEXT,
    PRIMARY KEY (ketto_toroku_bango, slot)
);
CREATE TABLE IF NOT EXISTS runs (
    ketto_toroku_bango TEXT NOT NULL,
    race_code TEXT NOT NULL,
    race_date TEXT,
    venue_code TEXT,
    venue TEXT,
    race_no INTEGER,
    kai INTEGER,
    nichime INTEGER,
    race_name TEXT,
    grade TEXT,
    class_name TEXT,
    track_type TEXT,
    direction TEXT,
    distance INTEGER,
    going TEXT,
    weather TEXT,
    field_size INTEGER,
    wakuban INTEGER,
    umaban INTEGER,
    finish_order INTEGER,
    abnormal TEXT,
    jockey TEXT,
    weight_carried REAL,
    body_weight INTEGER,
    body_weight_diff INTEGER,
    finish_time TEXT,
    margin TEXT,
    corner1 INTEGER,
    corner2 INTEGER,
    corner3 INTEGER,
    corner4 INTEGER,
    last_3f REAL,
    last_4f REAL,
    win_odds REAL,
    popularity INTEGER,
    prize_yen INTEGER,
    winner_name TEXT,
    running_style TEXT,
    data_kubun TEXT,
    PRIMARY KEY (ketto_toroku_bango, race_code)
);
CREATE INDEX IF NOT EXISTS idx_runs_ketto_date
    ON runs (ketto_toroku_bango, race_date DESC);
CREATE TABLE IF NOT EXISTS horse_stats (
    ketto_toroku_bango TEXT NOT NULL,
    scope TEXT NOT NULL,
    key TEXT NOT NULL,
    n1 INTEGER,
    n2 INTEGER,
    n3 INTEGER,
    n_out INTEGER,
    starts INTEGER,
    source TEXT,
    as_of TEXT,
    PRIMARY KEY (ketto_toroku_bango, scope, key)
);
CREATE TABLE IF NOT EXISTS sire_going (
    sire_no TEXT NOT NULL,
    role TEXT NOT NULL,
    surface TEXT NOT NULL,
    going TEXT NOT NULL,
    n1 INTEGER,
    n2 INTEGER,
    n3 INTEGER,
    n_out INTEGER,
    starts INTEGER,
    horses INTEGER,
    as_of TEXT,
    source TEXT,
    PRIMARY KEY (sire_no, role, surface, going)
);
"""


def _column_ddl(column: str) -> str:
    if column == "ketto_toroku_bango":
        return "ketto_toroku_bango TEXT NOT NULL"
    if column in {"workout_date", "workout_time"}:
        return f"{column} TEXT NOT NULL"
    if column.startswith(("total_", "lap_")):
        return f"{column} REAL"
    return f"{column} TEXT"


def _workout_ddl(table: str, columns: tuple[str, ...]) -> str:
    body = ",\n    ".join(_column_ddl(column) for column in columns)
    return (
        f"CREATE TABLE IF NOT EXISTS {table} (\n    {body},\n"
        "    PRIMARY KEY (ketto_toroku_bango, workout_date, workout_time, tracen)\n);\n"
        f"CREATE INDEX IF NOT EXISTS idx_{table}_ketto_date\n"
        f"    ON {table} (ketto_toroku_bango, workout_date DESC);\n"
    )


SNAPSHOT_DDL = (
    SNAPSHOT_DDL
    + _workout_ddl("workouts_slop", SLOP_COLUMNS)
    + _workout_ddl("workouts_wood", WOOD_COLUMNS)
    + "CREATE TABLE IF NOT EXISTS meeting_days (\n    kaisaibi TEXT PRIMARY KEY\n);\n"
)


def apply_snapshot_schema(conn: sqlite3.Connection) -> None:
    """空のデータベースに v1 の表と v2 の表を作る。読み取り側はこれを実行しない。

    v1 のファイルに v2 の表が無くても読める。ここは新しいファイル用。
    """
    conn.executescript(SNAPSHOT_DDL)


def distance_band(distance: int | None) -> str | None:
    """距離帯。``horse_stats`` の ``surface_distance`` のキーに使う。"""
    if distance is None or distance <= 0:
        return None
    if distance <= 1200:
        return "-1200"
    bands = (
        (1400, "1201-1400"),
        (1600, "1401-1600"),
        (1800, "1601-1800"),
        (2000, "1801-2000"),
        (2200, "2001-2200"),
        (2400, "2201-2400"),
        (2800, "2401-2800"),
    )
    for upper, label in bands:
        if distance <= upper:
            return label
    return "2801-"
