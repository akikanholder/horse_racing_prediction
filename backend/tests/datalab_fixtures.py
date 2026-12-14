"""合成の jvdata とスナップショット。実在の馬名や登録番号は使わない。"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from backend.datalab.connection import REQUIRED_COLUMNS
from backend.datalab.post_d import PostDStore
from backend.datalab.provisional import provisional_digest, unconfirmed_ids
from backend.datalab.snapshot_schema import SCHEMA_VERSION, apply_snapshot_schema
from backend.models.race import SettledFinisher, SettledRaceResult
from backend.utils.date_utils import TOKYO

H_MANY = "1000000001"
H_FEW = "1000000002"
H_DEBUT = "1000000003"
H_ABSENT = "1000000004"
CONFIRMED_DAY = date(2026, 11, 30)
ENTRY_DAY = date(2026, 12, 6)
CHUKYO_11 = "2026120607040211"


def _columns(table: str, drop: tuple[str, str] | None) -> list[str]:
    columns = list(REQUIRED_COLUMNS[table])
    if drop is not None and drop[0] == table and drop[1] in columns:
        columns.remove(drop[1])
    return columns


def build_jvdata(
    path: Path,
    *,
    drop: tuple[str, str] | None = None,
    heartbeat: str = "2020-01-01 00:00:00",
) -> None:
    """必須列だけの小さな SQLite。12/6 中京11R は data_kubun=2 で着順も時計も 0。"""
    conn = sqlite3.connect(path)
    try:
        for table in REQUIRED_COLUMNS:
            columns = _columns(table, drop)
            if not columns:
                continue
            body = ", ".join(f"{column} TEXT" for column in columns)
            conn.execute(f"CREATE TABLE {table} ({body})")
        _insert_races(conn)
        _insert_runners(conn)
        _insert_master(conn)
        if drop != ("jra_etl_status", "last_heartbeat"):
            conn.execute(
                "INSERT INTO jra_etl_status (id, mode, current_dataspec, started_at, last_heartbeat, message) "
                "VALUES ('1', 'Konshu (今週)', 'RCVN', '2026-12-08 01:03:37', ?, 'Processing RCVN')",
                (heartbeat,),
            )
        conn.execute(
            "INSERT INTO jra_data_state (dataspec, fromtime, last_updated, record_count) "
            "VALUES ('RACE', '00000000000000', '2026-12-07 02:27:43', '10')"
        )
        conn.execute("INSERT INTO kaisaibi (kaisaibi) VALUES ('20261130')")
        _insert_workout_sources(conn)
        conn.commit()
    finally:
        conn.close()


_RACE_COLUMNS = (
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
)


def _insert_races(conn: sqlite3.Connection) -> None:
    have = {str(row[1]) for row in conn.execute("PRAGMA table_info(race_shosai)")}
    columns = [column for column in _RACE_COLUMNS if column in have]
    rows = [
        (
            "2026112205050801",
            "2026",
            "1122",
            "05",
            "05",
            "08",
            "01",
            "7",
            "テスト旧",
            "D",
            "11",
            "条件",
            "11",
            "1600",
            "1530",
            "12",
            "12",
            "1",
            "1",
            "0",
            "1000000",
        ),
        (
            "2026112905050802",
            "2026",
            "1129",
            "05",
            "05",
            "08",
            "02",
            "A",
            "地方形",
            " ",
            "11",
            "条件",
            "11",
            "1200",
            "1200",
            "10",
            "10",
            "1",
            "1",
            "0",
            "0",
        ),
        (
            "2026113005050901",
            "2026",
            "1130",
            "05",
            "05",
            "09",
            "01",
            "7",
            "テストステークス",
            "A",
            "11",
            "オープン",
            "11",
            "1600",
            "1530",
            "12",
            "11",
            "1",
            "1",
            "0",
            "5000000",
        ),
        (
            CHUKYO_11,
            "2026",
            "1206",
            "07",
            "04",
            "02",
            "11",
            "2",
            "テストカップ",
            "A",
            "11",
            "オープン",
            "23",
            "1800",
            "1530",
            "00",
            "00",
            "0",
            "0",
            "0",
            "0",
        ),
    ]
    indexes = [index for index, column in enumerate(_RACE_COLUMNS) if column in have]
    filtered = [tuple(row[index] for index in indexes) for row in rows]
    conn.executemany(
        f"INSERT INTO race_shosai ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        filtered,
    )


def _runner(
    race_code: str,
    number: int,
    ketto: str,
    *,
    kubun: str,
    finish: str,
    time: str,
    odds: str,
    weight: str,
    body: str,
    sign: str,
    diff: str,
    ijo: str,
    corners: tuple[str, str, str, str],
    name: str,
) -> tuple[object, ...]:
    return (
        race_code,
        f"{number:02d}",
        ketto,
        "1",
        name,
        "1",
        "04",
        "1",
        "調教師",
        "馬主",
        weight,
        "騎手",
        body,
        sign,
        diff,
        ijo,
        finish,
        finish,
        time,
        *corners,
        odds,
        "01",
        "500000",
        "334",
        "345",
        "相手馬",
        "000",
        "1",
        kubun,
    )


def _insert_runners(conn: sqlite3.Connection) -> None:
    sql = (
        "INSERT INTO umagoto_race_joho ("
        "race_code, umaban, ketto_toroku_bango, wakuban, bamei, seibetsu_code, barei, "
        "tozai_shozoku_code, chokyoshimei_ryakusho, banushimei_hojinkaku_nashi, futan_juryo, "
        "kishumei_ryakusho, bataiju, zogen_fugo, zogen_sa, ijo_kubun_code, nyusen_juni, "
        "kakutei_chakujun, soha_time, corner1_juni, corner2_juni, corner3_juni, corner4_juni, "
        "tansho_odds, tansho_ninkijun, kakutoku_honshokin, kohan_3f, kohan_4f, aite1_bamei, "
        "time_sa, kyakushitsu_hantei, data_kubun) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    padded = "テスト\u3000ホース"
    rows = [
        _runner(
            "2026113005050901",
            1,
            H_MANY,
            kubun="7",
            finish="01",
            time="1543",
            odds="0156",
            weight="560",
            body="480",
            sign="+",
            diff="4",
            ijo="0",
            corners=("03", "03", "02", "02"),
            name=padded,
        ),
        _runner(
            "2026113005050901",
            2,
            H_FEW,
            kubun="7",
            finish="00",
            time="0000",
            odds="0000",
            weight="540",
            body="",
            sign="",
            diff="",
            ijo="1",
            corners=("00", "00", "00", "00"),
            name="テストキャンセル",
        ),
    ]
    futan = {3: "560", 4: "570", 5: "570", 13: "560"}
    for number in range(1, 17):
        rows.append(
            _runner(
                CHUKYO_11,
                number,
                f"20000000{number:02d}",
                kubun="2",
                finish="00",
                time="0000",
                odds="0000",
                weight=futan.get(number, "580"),
                body="",
                sign="",
                diff="",
                ijo="0",
                corners=("00", "00", "00", "00"),
                name=f"エントリー{number}",
            )
        )
    conn.executemany(sql, rows)


def _insert_master(conn: sqlite3.Connection) -> None:
    columns = list(REQUIRED_COLUMNS["kyosoba_master2"])
    values = dict.fromkeys(columns, "")
    values.update(
        {
            "ketto_toroku_bango": H_MANY,
            "massho_kubun": "0",
            "bamei": "テスト\u3000ホース",
            "seibetsu_code": "1",
            "seinengappi": "20220101",
            "ketto1_bamei": "テストサイアー",
            "ketto2_bamei": "テストダム",
            "ketto5_bamei": "テストダムサイアー",
            "ketto1_hanshoku_toroku_bango": "0000000001",
            "ketto2_hanshoku_toroku_bango": "0000000002",
            "ketto5_hanshoku_toroku_bango": "0000000005",
        }
    )
    conn.execute(
        f"INSERT INTO kyosoba_master2 ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [values[column] for column in columns],
    )


def meta_values(**overrides: str) -> dict[str, str]:
    """v1 の必須メタ。``db_as_of`` は確定日。"""
    meta = {
        "schema_version": "1",
        "db_as_of": CONFIRMED_DAY.isoformat(),
        "results_as_of": CONFIRMED_DAY.isoformat(),
        "entries_as_of": ENTRY_DAY.isoformat(),
        "created_at_jst": "2026-12-08T11:57:27+09:00",
        "source_db_size_bytes": "66809536512",
        "source_db_mtime_jst": "2026-12-07T11:29:46+09:00",
        "source_last_heartbeat": "2026-12-08 01:04:48",
        "active_rule": "未抹消、または確定日から2年以内に出走",
        "provisional_digest": provisional_digest(),
        "provisional_unconfirmed": ",".join(unconfirmed_ids()),
        "etl_mode": "Konshu (今週)",
        "etl_current_dataspec": "RCVN",
        "etl_started_at": "2026-12-08 01:03:37",
        "etl_message": "Processing RCVN",
    }
    meta.update(overrides)
    return meta


def build_snapshot(path: Path, **meta_overrides: str) -> None:
    """数頭。25走、0走、確定日より後、data_kubun=2、未知の列。"""
    conn = sqlite3.connect(path)
    try:
        apply_snapshot_schema(conn)
        conn.execute("ALTER TABLE runs ADD COLUMN export_note TEXT")
        for key, value in meta_values(**meta_overrides).items():
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))
        _snapshot_horses(conn)
        _snapshot_runs(conn)
        _snapshot_stats(conn)
        conn.execute(
            "INSERT INTO sire_going (sire_no, role, surface, going, n1, n2, n3, n_out, starts, horses, as_of, source) "
            "VALUES ('0000000001', 'sire', '芝', '重', 1, 0, 0, 2, 3, 3, ?, 'datalab_se_ra')",
            (CONFIRMED_DAY.isoformat(),),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_workout_sources(conn: sqlite3.Connection) -> None:
    """スキーマ文書のサンプル時計。実 DB は開かない。"""
    hanro = {str(row[1]) for row in conn.execute("PRAGMA table_info(hanro_chokyo)")}
    hanro_needed = {
        "tracen_kubun",
        "chokyo_nengappi",
        "chokyo_jikoku",
        "ketto_toroku_bango",
        "data_kubun",
        "time_gokei_4furlong",
        "lap_time_4furlong",
        "time_gokei_3furlong",
        "lap_time_3furlong",
        "time_gokei_2furlong",
        "lap_time_2furlong",
        "lap_time_1furlong",
    }
    if hanro_needed <= hanro:
        conn.execute(
            "INSERT INTO hanro_chokyo ("
            "tracen_kubun, chokyo_nengappi, chokyo_jikoku, ketto_toroku_bango, data_kubun, "
            "time_gokei_4furlong, lap_time_4furlong, time_gokei_3furlong, lap_time_3furlong, "
            "time_gokei_2furlong, lap_time_2furlong, lap_time_1furlong"
            ") VALUES ('0', '20261120', '0830', ?, '1', '0000', '000', '0494', '158', '0336', '170', '166')",
            (H_MANY,),
        )
    wood = {str(row[1]) for row in conn.execute("PRAGMA table_info(woodchip_chokyo)")}
    wood_needed = {
        "tracen_kubun",
        "chokyo_nengappi",
        "chokyo_jikoku",
        "ketto_toroku_bango",
        "data_kubun",
        "course",
        "babamawari",
        "time_gokei_4furlong",
        "laptime_4furlong",
        "time_gokei_3furlong",
        "laptime_3furlong",
        "time_gokei_2furlong",
        "laptime_2furlong",
        "laptime_1furlong",
    }
    if wood_needed <= wood:
        conn.execute(
            "INSERT INTO woodchip_chokyo ("
            "tracen_kubun, chokyo_nengappi, chokyo_jikoku, ketto_toroku_bango, data_kubun, "
            "course, babamawari, time_gokei_4furlong, laptime_4furlong, time_gokei_3furlong, "
            "laptime_3furlong, time_gokei_2furlong, laptime_2furlong, laptime_1furlong"
            ") VALUES ('0', '20261121', '0900', ?, '1', '3', '0', "
            "'0663', '183', '0480', '162', '0318', '158', '160')",
            (H_MANY,),
        )


_SLOP_STATE = {
    "fromtime": "20261206172141",
    "last_updated": "2026-12-06 17:31:48",
    "record_count": "11570086",
}
_WOOD_STATE = {
    "fromtime": "20261206172141",
    "last_updated": "2026-12-06 17:33:44",
    "record_count": "811927",
}


def _put_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _insert_named(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = list(row)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [row[column] for column in columns],
    )


def build_snapshot_v2(
    path: Path,
    *,
    slop_as_of: str = "2026-11-20",
    wood_as_of: str = "2026-11-25",
) -> None:
    """v2。坂路・ウッド・両方・どちらも無い馬、as_of より後、削除、時計なし、開催日。"""
    build_snapshot(path)
    conn = sqlite3.connect(path)
    try:
        _put_meta(conn, "schema_version", SCHEMA_VERSION)
        _put_meta(conn, "workouts_slop_as_of", slop_as_of)
        _put_meta(conn, "workouts_wood_as_of", wood_as_of)
        _put_meta(conn, "workouts_window_days", "120")
        _put_meta(conn, "workouts_slop_rows", "3")
        _put_meta(conn, "workouts_wood_rows", "3")
        _put_meta(conn, "source_slop_state", json.dumps(_SLOP_STATE, ensure_ascii=False))
        _put_meta(conn, "source_wood_state", json.dumps(_WOOD_STATE, ensure_ascii=False))
        _put_meta(conn, "meeting_days_as_of", "2026-12-27")
        sample = {
            "total_4f": None,
            "lap_4f": None,
            "total_3f": 49.4,
            "lap_3f": 15.8,
            "total_2f": 33.6,
            "lap_2f": 17.0,
            "lap_1f": 16.6,
            "data_kubun": "1",
            "tracen": "美浦",
        }
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-20",
                "workout_time": "08:30",
                **sample,
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-18",
                "workout_time": "07:00",
                **sample,
                "total_3f": 50.0,
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_FEW,
                "workout_date": "2026-11-10",
                "workout_time": "06:40",
                **sample,
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-22",
                "workout_time": "08:00",
                **sample,
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-19",
                "workout_time": "08:00",
                **sample,
                "data_kubun": "0",
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-17",
                "workout_time": "08:00",
                "tracen": "美浦",
                "total_4f": None,
                "lap_4f": None,
                "total_3f": None,
                "lap_3f": None,
                "total_2f": None,
                "lap_2f": None,
                "lap_1f": None,
                "data_kubun": "1",
            },
        )
        _insert_named(
            conn,
            "workouts_slop",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-12-01",
                "workout_time": "08:00",
                **sample,
            },
        )
        wood = {
            "tracen": "美浦",
            "course": "Dコース",
            "direction": "右",
            "total_4f": 66.3,
            "lap_4f": 18.3,
            "total_3f": 48.0,
            "lap_3f": 16.2,
            "total_2f": 31.8,
            "lap_2f": 15.8,
            "lap_1f": 16.0,
            "data_kubun": "1",
        }
        _insert_named(
            conn,
            "workouts_wood",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-21",
                "workout_time": "09:00",
                **wood,
            },
        )
        _insert_named(
            conn,
            "workouts_wood",
            {
                "ketto_toroku_bango": H_MANY,
                "workout_date": "2026-11-20",
                "workout_time": "09:10",
                **wood,
            },
        )
        _insert_named(
            conn,
            "workouts_wood",
            {
                "ketto_toroku_bango": H_DEBUT,
                "workout_date": "2026-11-12",
                "workout_time": "09:20",
                **wood,
            },
        )
        for day in ("2026-11-30", "2026-12-06", "2026-12-07", "2026-12-27"):
            conn.execute("INSERT INTO meeting_days (kaisaibi) VALUES (?)", (day,))
        conn.commit()
    finally:
        conn.close()


def _snapshot_horses(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO horses VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            H_MANY,
            "テストホース",
            "牡",
            "2022-01-01",
            "鹿毛",
            "0000000001",
            "テストサイアー",
            "0000000002",
            "テストダム",
            "0000000005",
            "テストダムサイアー",
            "美浦",
            "調教師",
            "馬主",
            0,
            13,
            5,
            3,
            1,
            12000000,
        ),
    )
    conn.execute(
        "INSERT INTO horses (ketto_toroku_bango, name, sex, retired) VALUES (?, ?, ?, 0)",
        (H_FEW, "少ない馬", "牝"),
    )
    conn.execute(
        "INSERT INTO horses (ketto_toroku_bango, name, sex, retired) VALUES (?, ?, ?, 0)",
        (H_DEBUT, "初出走馬", "牡"),
    )
    for slot, breeding, name in (
        (1, "0000000001", "テストサイアー"),
        (2, "0000000002", "テストダム"),
        (5, "0000000005", "テストダムサイアー"),
    ):
        conn.execute(
            "INSERT INTO horse_ancestors (ketto_toroku_bango, slot, breeding_no, name) VALUES (?, ?, ?, ?)",
            (H_MANY, slot, breeding, name),
        )


def _insert_run(conn: sqlite3.Connection, **fields: object) -> None:
    columns = [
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
        "export_note",
    ]
    base: dict[str, object] = {
        "venue_code": "05",
        "venue": "東京",
        "race_no": 1,
        "kai": 5,
        "nichime": 8,
        "race_name": "通常戦",
        "grade": None,
        "class_name": "1勝",
        "track_type": "芝",
        "direction": "左",
        "distance": 1600,
        "going": "良",
        "weather": "晴",
        "field_size": 16,
        "wakuban": 1,
        "umaban": 1,
        "finish_order": 1,
        "abnormal": None,
        "jockey": "騎手",
        "weight_carried": 56.0,
        "body_weight": 480,
        "body_weight_diff": 4,
        "finish_time": "1:34.0",
        "margin": "0.0",
        "corner1": 3,
        "corner2": 3,
        "corner3": 2,
        "corner4": 2,
        "last_3f": 34.5,
        "last_4f": 46.0,
        "win_odds": 4.5,
        "popularity": 2,
        "prize_yen": 5000000,
        "winner_name": None,
        "running_style": "先行",
        "data_kubun": "7",
        "export_note": "keep",
    }
    base.update(fields)
    conn.execute(
        f"INSERT INTO runs ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [base[column] for column in columns],
    )


def _snapshot_runs(conn: sqlite3.Connection) -> None:
    specials = [
        {"race_name": "NEW", "finish_order": 1, "margin": "0.0"},
        {
            "race_name": "重不良",
            "going": "重",
            "track_type": "芝",
            "finish_order": 2,
            "margin": "0.2",
        },
        {
            "race_name": "障害戦",
            "track_type": "障害",
            "direction": None,
            "distance": 3000,
            "finish_order": 4,
            "margin": "1.5",
        },
        {
            "race_name": "取消",
            "finish_order": None,
            "abnormal": "取消",
            "finish_time": None,
            "win_odds": None,
        },
        {"race_name": "除外", "finish_order": None, "abnormal": "除外"},
        {"race_name": "中止", "finish_order": None, "abnormal": "中止"},
        {"race_name": "同着", "finish_order": 1, "margin": "0.0", "winner_name": None},
    ]
    for index in range(25):
        raced = CONFIRMED_DAY - timedelta(days=7 * index)
        fields: dict[str, object] = {
            "ketto_toroku_bango": H_MANY,
            "race_code": f"{raced:%Y%m%d}0505{index % 12 + 1:02d}01",
            "race_date": raced.isoformat(),
            "race_no": 1,
        }
        if index < len(specials):
            fields.update(specials[index])
        if index == 24:
            fields["race_name"] = "OLD"
        _insert_run(conn, **fields)
    _insert_run(
        conn,
        ketto_toroku_bango=H_MANY,
        race_code="2026120105050801",
        race_date="2026-12-01",
        race_name="AFTER_AS_OF",
        data_kubun="7",
    )
    _insert_run(
        conn,
        ketto_toroku_bango=H_MANY,
        race_code=CHUKYO_11,
        race_date=ENTRY_DAY.isoformat(),
        venue_code="07",
        venue="中京",
        race_no=11,
        kai=4,
        nichime=2,
        race_name="KUBUN2",
        track_type="ダート",
        direction="左",
        distance=1800,
        going=None,
        weather=None,
        field_size=16,
        finish_order=None,
        finish_time=None,
        win_odds=None,
        weight_carried=58.0,
        body_weight=None,
        data_kubun="2",
        export_note="entry-stage",
    )
    for offset, name in ((14, "少1"), (21, "少2"), (28, "少3")):
        raced = CONFIRMED_DAY - timedelta(days=offset)
        _insert_run(
            conn,
            ketto_toroku_bango=H_FEW,
            race_code=f"{raced:%Y%m%d}06080801",
            race_date=raced.isoformat(),
            venue_code="06",
            venue="中山",
            race_name=name,
            track_type="芝",
            direction="右",
        )


def _snapshot_stats(conn: sqlite3.Connection) -> None:
    rows = [
        ("career", "all", 5, 3, 1, 4, 13, "datalab_se_ra"),
        ("venue_surface", "東京|芝", 2, 1, 0, 1, 4, "datalab_se_ra"),
        ("surface_distance", "芝|1401-1600", 2, 1, 0, 1, 4, "datalab_se_ra"),
        ("going", "芝|良", 4, 2, 1, 3, 10, "datalab_master"),
        ("direction", "芝|左", 3, 1, 0, 2, 6, "datalab_se_ra"),
    ]
    for scope, key, n1, n2, n3, n_out, starts, source in rows:
        conn.execute(
            "INSERT INTO horse_stats VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (H_MANY, scope, key, n1, n2, n3, n_out, starts, source, CONFIRMED_DAY.isoformat()),
        )


def record_worker(path: str, horse_id: str, number: int) -> None:
    """別プロセスから同じレースを記録する。"""
    store = PostDStore(path)
    try:
        store.record_settled(settled_result(horse_id, number=number), None)
    finally:
        store.close()


def settled_bundle(
    horse_ids: list[str], *, tag: str, race_date: date = ENTRY_DAY
) -> SettledRaceResult:
    """同じレースの完全な結果。``tag`` は着差に残り、どちらの書き込みが残ったかを見る。"""
    finishers = []
    for index, horse_id in enumerate(horse_ids, start=1):
        finishers.append(
            SettledFinisher(
                rank=index,
                status="finished",
                horse_number=index,
                horse_name=f"{tag}{index}",
                horse_id=horse_id,
                weight=58.0,
                jockey_name="騎手",
                finish_time="1:50.0",
                margin=tag,
                last_3f=36.5,
                popularity=index,
                odds=2.5,
                passing_order="1-1-1-1",
                horse_weight=480,
                horse_weight_diff=2,
            )
        )
    return SettledRaceResult(
        race_id="202612060711",
        race_name="テストカップ",
        race_date=race_date,
        venue="中京",
        distance=1800,
        track_type="ダート",
        track_condition="良",
        weather="晴",
        entry_count=len(finishers),
        results=finishers,
        fetched_at=datetime(2026, 12, 6, 16, 0, tzinfo=TOKYO),
        complete=True,
        result_phase="confirmed",
        source="jra_html",
    )


def record_bundle_worker(path: str, horse_ids: list[str], tag: str) -> None:
    """別プロセスから、同じ馬を含む完全な結果を記録する。"""
    store = PostDStore(path)
    try:
        store.record_settled(settled_bundle(horse_ids, tag=tag), None)
    finally:
        store.close()


def settled_result(
    horse_id: str | None,
    *,
    phase: str = "confirmed",
    complete: bool = True,
    race_date: date = ENTRY_DAY,
    number: int = 1,
) -> SettledRaceResult:
    finisher = SettledFinisher(
        rank=1 if phase == "confirmed" else None,
        status="finished",
        horse_number=number,
        horse_name=f"馬{number}",
        horse_id=horse_id,
        weight=58.0,
        jockey_name="騎手",
        finish_time="1:50.0",
        margin="クビ",
        last_3f=36.5,
        popularity=1,
        odds=2.5,
        passing_order="1-1-1-1",
        horse_weight=480,
        horse_weight_diff=2,
    )
    return SettledRaceResult(
        race_id="202612060711",
        race_name="テストカップ",
        race_date=race_date,
        venue="中京",
        distance=1800,
        track_type="ダート",
        track_condition="良",
        weather="晴",
        entry_count=16,
        results=[finisher],
        fetched_at=datetime(2026, 12, 6, 16, 0, tzinfo=TOKYO),
        complete=complete,
        result_phase=phase,  # type: ignore[arg-type]
        source="jra_html",
    )
