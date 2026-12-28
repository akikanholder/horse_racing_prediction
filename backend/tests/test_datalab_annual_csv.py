"""年次解析 CSV。合成 SQLite だけを使い、外部通信はしない。"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from backend.datalab import annual_csv
from backend.datalab.annual_csv import (
    ODDS_COLUMNS,
    PAYOUT_COLUMNS,
    RACE_COLUMNS,
    RUN_COLUMNS,
    AnnualCsvError,
    export_annual_csv,
    reject_output_inside_db_folder,
)
from backend.datalab.connection import sqlite_uri

H_WIN = "1000000001"
H_HEAVY = "1000000002"
RACE_2026 = "2026113005050901"
RACE_2025 = "2025113005050901"
RACE_JUMP = "2026113005050902"
RACE_ENTRY = "2026120607040211"
RACE_ODDS_SKIP = "2026113005050903"
RACE_NAR = "2026113042050901"


def _connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _create(conn: sqlite3.Connection, table: str, columns: tuple[str, ...]) -> None:
    body = ", ".join(f"{column} TEXT" for column in columns)
    conn.execute(f"CREATE TABLE {table} ({body})")


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    columns = list(row)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [row[column] for column in columns],
    )


RA_COLUMNS = (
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
    "lap_time1",
    "lap_time2",
    "lap_time3",
    "zenhan_3f",
    "zenhan_4f",
    "kohan_3f",
    "kohan_4f",
    "corner1",
    "kaku_tsuka_juni1",
    "corner4",
    "kaku_tsuka_juni4",
)

SE_COLUMNS = (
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
    "kohan_4f",
    "time_sa",
    "data_kubun",
    "mining_score",
)

UM_COLUMNS = (
    "ketto_toroku_bango",
    "bamei",
    "ketto1_hanshoku_toroku_bango",
    "ketto1_bamei",
    "ketto2_hanshoku_toroku_bango",
    "ketto2_bamei",
    "ketto5_hanshoku_toroku_bango",
    "ketto5_bamei",
)

HR_COLUMNS = (
    "race_code",
    "kaisai_nen",
    "kaisai_gappi",
    "data_kubun",
    "tokubarai_flag_tansho",
    "tansho1_umaban",
    "tansho1_haraimodoshikin",
    "tansho1_ninkijun",
    "fukusho1_umaban",
    "fukusho1_haraimodoshikin",
    "fukusho1_ninkijun",
    "umaren1_kumiban1",
    "umaren1_kumiban2",
    "umaren1_haraimodoshikin",
    "umaren1_ninkijun",
    "wakuren1_kumiban1",
    "wakuren1_kumiban2",
    "wakuren1_haraimodoshikin",
    "sanrentan1_kumiban1",
    "sanrentan1_kumiban2",
    "sanrentan1_kumiban3",
    "sanrentan1_haraimodoshikin",
)


def build_annual_db(
    path: Path,
    *,
    payouts: bool = True,
    odds: bool = True,
) -> None:
    """確定・未確定・別年・障害・任意表の有無を持つ小さな DB。"""
    conn = _connect_rw(path)
    try:
        _create(conn, "race_shosai", RA_COLUMNS)
        _create(conn, "umagoto_race_joho", SE_COLUMNS)
        _create(conn, "kyosoba_master2", UM_COLUMNS)
        _create(
            conn,
            "jra_etl_status",
            ("id", "mode", "current_dataspec", "started_at", "last_heartbeat", "message"),
        )
        if payouts:
            _create(conn, "haraimodoshi", HR_COLUMNS)
        if odds:
            _create(
                conn,
                "odds1",
                (
                    "race_code",
                    "kaisai_nen",
                    "data_kubun",
                    "happyo_tsukihi_jifun",
                    "tansho_hyosu_gokei",
                ),
            )
            _create(conn, "odds1_tansho", ("race_code", "umaban", "odds", "ninki", "data_kubun"))
            _create(
                conn,
                "odds1_fukusho",
                ("race_code", "umaban", "odds_saitei", "odds_saikou", "ninki", "data_kubun"),
            )
        _insert(
            conn,
            "jra_etl_status",
            {
                "id": "1",
                "mode": "Yoku",
                "current_dataspec": "RACE",
                "started_at": "2026-12-01 00:00:00",
                "last_heartbeat": "2020-01-01 00:00:00",
                "message": "",
            },
        )
        _race(
            conn,
            RACE_2026,
            year="2026",
            gappi="1130",
            kubun="7",
            name="テストステークス",
            track="11",
            shiba="1",
            dirt="0",
            kohan_4f="468",
        )
        _race(
            conn,
            RACE_JUMP,
            year="2026",
            gappi="1130",
            kubun="7",
            name="テスト障害",
            track="51",
            shiba="3",
            dirt="1",
            race_no="02",
            kohan_4f="000",
        )
        _race(
            conn,
            RACE_2025,
            year="2025",
            gappi="1130",
            kubun="7",
            name="前年レース",
            track="11",
            shiba="1",
            dirt="0",
            kohan_4f="450",
        )
        _race(
            conn,
            RACE_ENTRY,
            year="2026",
            gappi="1206",
            kubun="2",
            name="出馬表段階",
            track="23",
            shiba="0",
            dirt="1",
            venue="07",
            kai="04",
            nichi="02",
            race_no="11",
            kohan_4f="000",
        )
        _race(
            conn,
            RACE_ODDS_SKIP,
            year="2026",
            gappi="1130",
            kubun="7",
            name="オッズ除外確認",
            track="11",
            shiba="1",
            dirt="0",
            race_no="03",
            kohan_4f="470",
        )
        _runner(
            conn,
            RACE_2026,
            "01",
            H_WIN,
            kubun="7",
            name="テスト\u3000ホース",
            odds="0156",
            weight="560",
            body="480",
            last3f="345",
            finish="01",
            time="1543",
            margin="000",
        )
        _runner(
            conn,
            RACE_2026,
            "02",
            H_HEAVY,
            kubun="7",
            name="体重異常",
            odds="0320",
            weight="540",
            body="999",
            last3f="360",
            finish="02",
            time="1548",
            margin="005",
        )
        _runner(
            conn,
            RACE_JUMP,
            "01",
            H_WIN,
            kubun="7",
            name="テストホース",
            odds="0210",
            weight="600",
            body="490",
            last3f="000",
            finish="01",
            time="3120",
            margin="000",
        )
        _runner(
            conn,
            RACE_2025,
            "01",
            H_WIN,
            kubun="7",
            name="前年の馬",
            odds="0110",
            weight="550",
            body="470",
            last3f="330",
            finish="01",
            time="1480",
            margin="000",
        )
        _runner(
            conn,
            RACE_ENTRY,
            "01",
            H_WIN,
            kubun="2",
            name="出馬表の馬",
            odds="0000",
            weight="580",
            body="",
            last3f="000",
            finish="00",
            time="0000",
            margin="",
        )
        _runner(
            conn,
            RACE_ODDS_SKIP,
            "01",
            H_WIN,
            kubun="7",
            name="オッズ確認馬",
            odds="0180",
            weight="550",
            body="475",
            last3f="350",
            finish="01",
            time="1500",
            margin="000",
        )
        _insert(
            conn,
            "kyosoba_master2",
            {
                "ketto_toroku_bango": H_WIN,
                "bamei": "テスト\u3000ホース",
                "ketto1_hanshoku_toroku_bango": "0000000001",
                "ketto1_bamei": "テスト\u3000サイアー",
                "ketto2_hanshoku_toroku_bango": "0000000002",
                "ketto2_bamei": "テストダム",
                "ketto5_hanshoku_toroku_bango": "0000000005",
                "ketto5_bamei": "テストダムサイアー",
            },
        )
        _insert(
            conn,
            "kyosoba_master2",
            {
                "ketto_toroku_bango": H_HEAVY,
                "bamei": "体重異常",
                "ketto1_hanshoku_toroku_bango": "0000000001",
                "ketto1_bamei": "テストサイアー",
                "ketto2_hanshoku_toroku_bango": "0000000002",
                "ketto2_bamei": "テストダム",
                "ketto5_hanshoku_toroku_bango": "0000000005",
                "ketto5_bamei": "テストダムサイアー",
            },
        )
        if payouts:
            _payout(conn, RACE_2026, kubun="2")
            _payout(conn, RACE_2026, kubun="1")
            _payout(conn, RACE_2025, kubun="2")
        if odds:
            _odds(conn, RACE_2026, kubun="5", win="0156", place_min="0120", place_max="0180")
            _odds(conn, RACE_2026, kubun="4", win="0999", place_min="0999", place_max="0999")
            _odds(conn, RACE_ODDS_SKIP, kubun="3", win="0180", place_min="0110", place_max="0140")
            _odds(conn, RACE_2025, kubun="5", win="0110", place_min="0110", place_max="0130")
        conn.commit()
    finally:
        conn.close()


def _race(
    conn: sqlite3.Connection,
    race_code: str,
    *,
    year: str,
    gappi: str,
    kubun: str,
    name: str,
    track: str,
    shiba: str,
    dirt: str,
    kohan_4f: str,
    venue: str = "05",
    kai: str = "05",
    nichi: str = "09",
    race_no: str = "01",
) -> None:
    _insert(
        conn,
        "race_shosai",
        {
            "race_code": race_code,
            "kaisai_nen": year,
            "kaisai_gappi": gappi,
            "keibajo_code": venue,
            "kaisai_kai": kai,
            "kaisai_nichime": nichi,
            "race_bango": race_no,
            "data_kubun": kubun,
            "kyosomei_hondai": name,
            "grade_code": "A",
            "kyoso_shubetsu_code": "11",
            "kyoso_kigo_code": "000",
            "juryo_shubetsu_code": "1",
            "kyoso_joken_meisho": "オープン",
            "track_code": track,
            "kyori": "1600",
            "hasso_jikoku": "1530",
            "toroku_tosu": "12",
            "shusso_tosu": "12",
            "nyusen_tosu": "11",
            "tenko_code": "1",
            "shiba_babajotai_code": shiba,
            "dirt_babajotai_code": dirt,
            "honshokin1": "10000",
            "lap_time1": "121",
            "lap_time2": "110",
            "lap_time3": "000",
            "zenhan_3f": "351",
            "zenhan_4f": "468",
            "kohan_3f": "345",
            "kohan_4f": kohan_4f,
            "corner1": "1",
            "kaku_tsuka_juni1": "1,2,3",
            "corner4": "4",
            "kaku_tsuka_juni4": "2,1,3",
        },
    )


def _runner(
    conn: sqlite3.Connection,
    race_code: str,
    umaban: str,
    ketto: str,
    *,
    kubun: str,
    name: str,
    odds: str,
    weight: str,
    body: str,
    last3f: str,
    finish: str,
    time: str,
    margin: str,
) -> None:
    _insert(
        conn,
        "umagoto_race_joho",
        {
            "race_code": race_code,
            "umaban": umaban,
            "ketto_toroku_bango": ketto,
            "wakuban": "1",
            "bamei": name,
            "seibetsu_code": "1",
            "barei": "04",
            "chokyoshimei_ryakusho": "調教師",
            "futan_juryo": weight,
            "kishumei_ryakusho": "騎手",
            "bataiju": body,
            "zogen_fugo": "+",
            "zogen_sa": "4",
            "ijo_kubun_code": "0",
            "kakutei_chakujun": finish,
            "soha_time": time,
            "corner1_juni": "03",
            "corner2_juni": "03",
            "corner3_juni": "02",
            "corner4_juni": "02",
            "tansho_odds": odds,
            "tansho_ninkijun": "01",
            "kakutoku_honshokin": "10000",
            "kohan_3f": last3f,
            "kohan_4f": "000",
            "time_sa": margin,
            "data_kubun": kubun,
            "mining_score": "999",
        },
    )


def _payout(conn: sqlite3.Connection, race_code: str, *, kubun: str) -> None:
    year = race_code[:4]
    gappi = race_code[4:8]
    _insert(
        conn,
        "haraimodoshi",
        {
            "race_code": race_code,
            "kaisai_nen": year,
            "kaisai_gappi": gappi,
            "data_kubun": kubun,
            "tokubarai_flag_tansho": "0",
            "tansho1_umaban": "01",
            "tansho1_haraimodoshikin": "000000160",
            "tansho1_ninkijun": "01",
            "fukusho1_umaban": "01",
            "fukusho1_haraimodoshikin": "000000110",
            "fukusho1_ninkijun": "01",
            "umaren1_kumiban1": "01",
            "umaren1_kumiban2": "02",
            "umaren1_haraimodoshikin": "000000450",
            "umaren1_ninkijun": "02",
            "wakuren1_kumiban1": "01",
            "wakuren1_kumiban2": "02",
            "wakuren1_haraimodoshikin": "000000300",
            "sanrentan1_kumiban1": "01",
            "sanrentan1_kumiban2": "02",
            "sanrentan1_kumiban3": "03",
            "sanrentan1_haraimodoshikin": "000001200",
        },
    )


def _odds(
    conn: sqlite3.Connection,
    race_code: str,
    *,
    kubun: str,
    win: str,
    place_min: str,
    place_max: str,
) -> None:
    _insert(
        conn,
        "odds1",
        {
            "race_code": race_code,
            "kaisai_nen": race_code[:4],
            "data_kubun": kubun,
            "happyo_tsukihi_jifun": "11301530",
            "tansho_hyosu_gokei": "00000012345",
        },
    )
    _insert(
        conn,
        "odds1_tansho",
        {
            "race_code": race_code,
            "umaban": "01",
            "odds": win,
            "ninki": "01",
            "data_kubun": kubun,
        },
    )
    _insert(
        conn,
        "odds1_fukusho",
        {
            "race_code": race_code,
            "umaban": "01",
            "odds_saitei": place_min,
            "odds_saikou": place_max,
            "ninki": "01",
            "data_kubun": kubun,
        },
    )


def _read_csv(path: Path) -> list[dict[str, str]]:
    raw = path.read_bytes()
    if path.suffix == ".gz" or path.name.endswith(".csv.gz"):
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _header(path: Path) -> list[str]:
    raw = path.read_bytes()
    if path.name.endswith(".csv.gz"):
        raw = gzip.decompress(raw)
    text = raw.decode("utf-8-sig")
    return next(csv.reader(io.StringIO(text)))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_export_writes_four_csv_and_manifest(tmp_path: Path):
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = db_dir / "jvdata.db"
    build_annual_db(db)
    out = tmp_path / "out"
    before = _sha256(db)
    report = export_annual_csv(
        db_path=db,
        out_dir=out,
        years=[2026],
        gzip_output=True,
        allow_path_override=True,
    )
    year_dir = out / "2026"
    races = _read_csv(year_dir / "races_2026.csv.gz")
    runs = _read_csv(year_dir / "runs_2026.csv.gz")
    payouts = _read_csv(year_dir / "payouts_2026.csv.gz")
    odds = _read_csv(year_dir / "odds_win_place_2026.csv.gz")
    manifest = json.loads((year_dir / "manifest.json").read_text(encoding="utf-8"))

    assert _header(year_dir / "races_2026.csv.gz") == list(RACE_COLUMNS)
    assert _header(year_dir / "runs_2026.csv.gz") == list(RUN_COLUMNS)
    assert _header(year_dir / "payouts_2026.csv.gz") == list(PAYOUT_COLUMNS)
    assert _header(year_dir / "odds_win_place_2026.csv.gz") == list(ODDS_COLUMNS)
    assert "mining_score" not in RUN_COLUMNS
    assert all("mining" not in key for row in runs for key in row)

    race = next(row for row in races if row["race_code"] == RACE_2026)
    assert race["race_date"] == "2026-11-30"
    assert race["venue"] == "東京"
    assert race["kohan_4f"] == "46.8"
    assert race["lap_times"] == "12.1|11.0"
    assert race["prize_1st"] == "1000000"
    assert race["going"] == "良"
    jump = next(row for row in races if row["race_code"] == RACE_JUMP)
    assert jump["track_type"] == "障害"
    assert jump["going"] == "重"

    winner = next(row for row in runs if row["race_code"] == RACE_2026 and row["umaban"] == "1")
    heavy = next(row for row in runs if row["race_code"] == RACE_2026 and row["umaban"] == "2")
    assert winner["horse_name"] == "テストホース"
    assert winner["win_odds"] == "15.6"
    assert winner["last_3f"] == "34.5"
    assert winner["last_4f"] == "46.8"
    assert winner["weight_carried"] == "56.0"
    assert winner["sire_name"] == "テストサイアー"
    assert winner["sire_no"] == "0000000001"
    assert heavy["body_weight"] == ""
    jump_run = next(row for row in runs if row["race_code"] == RACE_JUMP)
    assert jump_run["going"] == "重"

    bets = {(row["bet_type"], row["combination"], row["payout_yen_per_100"]) for row in payouts}
    assert ("単勝", "1", "160") in bets
    assert ("複勝", "1", "110") in bets
    assert ("馬連", "1-2", "450") in bets
    assert all(row["bet_type"] not in {"枠連", "3連単", "三連単"} for row in payouts)
    assert all(row["race_code"] != RACE_2025 for row in payouts)

    win_odds = next(row for row in odds if row["race_code"] == RACE_2026)
    assert win_odds["win_odds"] == "15.6"
    assert win_odds["place_odds_min"] == "12.0"
    assert win_odds["place_odds_max"] == "18.0"
    assert win_odds["data_kubun"] == "5"
    assert all(row["race_code"] != RACE_ODDS_SKIP for row in odds)

    assert {row["race_code"] for row in races} == {RACE_2026, RACE_JUMP, RACE_ODDS_SKIP}
    assert all(row["data_kubun"] == "7" for row in races)
    assert all(row["data_kubun"] == "7" for row in runs)
    assert RACE_ENTRY not in {row["race_code"] for row in races}
    assert RACE_2025 not in {row["race_code"] for row in races}

    assert manifest["year"] == 2026
    assert manifest["schema_version"] == "1"
    assert manifest["results_as_of"] == "2026-11-30"
    assert manifest["db_as_of"] == manifest["results_as_of"]
    assert manifest["created_at_jst"].endswith("+09:00")
    names = {item["name"] for item in manifest["files"]}
    assert names == {
        "races_2026.csv.gz",
        "runs_2026.csv.gz",
        "payouts_2026.csv.gz",
        "odds_win_place_2026.csv.gz",
    }
    for item in manifest["files"]:
        path = year_dir / item["name"]
        assert item["sha256"] == _sha256(path)
        assert item["bytes"] == path.stat().st_size
        assert item["compressed"] is True
        assert item["rows"] == len(_read_csv(path))
    assert report.years[0].files
    assert _sha256(db) == before
    assert "immutable" not in sqlite_uri(db)


def test_plain_csv_matches_gzip_and_bom(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    gz_dir = tmp_path / "gz"
    plain_dir = tmp_path / "plain"
    bom_dir = tmp_path / "bom"
    export_annual_csv(
        db_path=db, out_dir=gz_dir, years=[2026], gzip_output=True, allow_path_override=True
    )
    export_annual_csv(
        db_path=db, out_dir=plain_dir, years=[2026], gzip_output=False, allow_path_override=True
    )
    export_annual_csv(
        db_path=db,
        out_dir=bom_dir,
        years=[2026],
        gzip_output=False,
        bom=True,
        allow_path_override=True,
    )
    gz_rows = _read_csv(gz_dir / "2026" / "runs_2026.csv.gz")
    plain_rows = _read_csv(plain_dir / "2026" / "runs_2026.csv")
    assert gz_rows == plain_rows
    raw = (bom_dir / "2026" / "races_2026.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    no_bom = (plain_dir / "2026" / "races_2026.csv").read_bytes()
    assert not no_bom.startswith(b"\xef\xbb\xbf")


def test_missing_optional_tables_do_not_fail(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db, payouts=False, odds=False)
    out = tmp_path / "out"
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
    )
    manifest = json.loads((out / "2026" / "manifest.json").read_text(encoding="utf-8"))
    assert _read_csv(out / "2026" / "payouts_2026.csv") == []
    assert _read_csv(out / "2026" / "odds_win_place_2026.csv") == []
    assert "missing_table:haraimodoshi" in manifest["warnings"]
    assert "odds1" in manifest["missing_tables"]
    assert (out / "2026" / "races_2026.csv").is_file()


def test_rejects_output_inside_db_folder_and_keeps_source_readonly(tmp_path: Path):
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    db = db_dir / "jvdata.db"
    build_annual_db(db)
    with pytest.raises(AnnualCsvError):
        reject_output_inside_db_folder(db, db_dir)
    with pytest.raises(AnnualCsvError):
        export_annual_csv(
            db_path=db,
            out_dir=db_dir / "csv",
            years=[2026],
            allow_path_override=True,
        )
    before = db.read_bytes()
    export_annual_csv(
        db_path=db,
        out_dir=tmp_path / "out",
        years=[2026],
        gzip_output=False,
        allow_path_override=True,
    )
    assert db.read_bytes() == before
    conn = sqlite3.connect(sqlite_uri(db), uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO race_shosai (race_code) VALUES ('x')")
    finally:
        conn.close()


def test_cli_export_annual(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    out = tmp_path / "cli-out"
    env = os.environ.copy()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "backend.cli",
            "datalab",
            "export-annual",
            "--year",
            "2026",
            "--out-dir",
            str(out),
            "--db",
            str(db),
            "--no-gzip",
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["years"][0]["year"] == 2026
    assert (out / "2026" / "manifest.json").is_file()
    refused = subprocess.run(
        [
            sys.executable,
            "-m",
            "backend.cli",
            "datalab",
            "export-annual",
            "--year",
            "2026",
            "--out-dir",
            str(db.parent),
            "--db",
            str(db),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert refused.returncode != 0
    assert "配下" in refused.stderr or "フォルダ" in refused.stderr


def test_excludes_rows_after_results_as_of(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    conn = _connect_rw(db)
    try:
        _payout(conn, RACE_ENTRY, kubun="2")
        _odds(conn, RACE_ENTRY, kubun="5", win="0156", place_min="0120", place_max="0180")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
    )
    year_dir = out / "2026"
    races = _read_csv(year_dir / "races_2026.csv")
    runs = _read_csv(year_dir / "runs_2026.csv")
    payouts = _read_csv(year_dir / "payouts_2026.csv")
    odds = _read_csv(year_dir / "odds_win_place_2026.csv")
    leaked = {RACE_ENTRY}
    assert leaked.isdisjoint({row["race_code"] for row in races})
    assert leaked.isdisjoint({row["race_code"] for row in runs})
    assert leaked.isdisjoint({row["race_code"] for row in payouts})
    assert leaked.isdisjoint({row["race_code"] for row in odds})
    manifest = json.loads((year_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["results_as_of"] == "2026-11-30"


def test_year_dir_replace_is_atomic_and_drops_old_gzip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    out = tmp_path / "out"
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=True, allow_path_override=True
    )
    year_dir = out / "2026"
    before = {path.name: path.read_bytes() for path in year_dir.iterdir()}

    def boom(*_args, **_kwargs):
        raise RuntimeError("write failed")

    monkeypatch.setattr(annual_csv, "_atomic_write_csv", boom)
    with pytest.raises(RuntimeError, match="write failed"):
        export_annual_csv(
            db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
        )
    after = {path.name: path.read_bytes() for path in year_dir.iterdir()}
    assert after == before
    assert "races_2026.csv.gz" in after
    assert "races_2026.csv" not in after

    monkeypatch.undo()
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
    )
    names = {path.name for path in year_dir.iterdir()}
    assert "races_2026.csv" in names
    assert "runs_2026.csv" in names
    assert "payouts_2026.csv" in names
    assert "odds_win_place_2026.csv" in names
    assert "manifest.json" in names
    assert not any(name.endswith(".csv.gz") for name in names)


def test_duplicate_master_does_not_duplicate_runs(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    conn = _connect_rw(db)
    try:
        _insert(
            conn,
            "kyosoba_master2",
            {
                "ketto_toroku_bango": H_WIN,
                "bamei": "重複マスタ",
                "ketto1_hanshoku_toroku_bango": "0000000001",
                "ketto1_bamei": "テストサイアー",
                "ketto2_hanshoku_toroku_bango": "0000000002",
                "ketto2_bamei": "テストダム",
                "ketto5_hanshoku_toroku_bango": "0000000005",
                "ketto5_bamei": "テストダムサイアー",
            },
        )
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
    )
    runs = _read_csv(out / "2026" / "runs_2026.csv")
    keys = [(row["race_code"], row["umaban"]) for row in runs]
    assert len(keys) == len(set(keys))
    winners = [row for row in runs if row["race_code"] == RACE_2026 and row["umaban"] == "1"]
    assert len(winners) == 1


def test_excludes_non_jra_venues(tmp_path: Path):
    db = tmp_path / "db" / "jvdata.db"
    db.parent.mkdir()
    build_annual_db(db)
    conn = _connect_rw(db)
    try:
        _race(
            conn,
            RACE_NAR,
            year="2026",
            gappi="1130",
            kubun="7",
            name="地方レース",
            track="23",
            shiba="0",
            dirt="1",
            venue="42",
            kohan_4f="450",
        )
        _runner(
            conn,
            RACE_NAR,
            "01",
            H_WIN,
            kubun="7",
            name="地方の馬",
            odds="0200",
            weight="550",
            body="470",
            last3f="340",
            finish="01",
            time="1500",
            margin="000",
        )
        _payout(conn, RACE_NAR, kubun="2")
        _odds(conn, RACE_NAR, kubun="5", win="0200", place_min="0120", place_max="0160")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "out"
    export_annual_csv(
        db_path=db, out_dir=out, years=[2026], gzip_output=False, allow_path_override=True
    )
    year_dir = out / "2026"
    for name in (
        "races_2026.csv",
        "runs_2026.csv",
        "payouts_2026.csv",
        "odds_win_place_2026.csv",
    ):
        rows = _read_csv(year_dir / name)
        assert all(row["race_code"] != RACE_NAR for row in rows)


def test_snapshot_db_raises_annual_csv_error(tmp_path: Path):
    db = tmp_path / "db" / "snapshot.sqlite"
    db.parent.mkdir()
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE runs (race_code TEXT)")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AnnualCsvError, match="race_shosai"):
        export_annual_csv(
            db_path=db,
            out_dir=tmp_path / "out",
            years=[2026],
            allow_path_override=True,
        )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "backend.cli",
            "datalab",
            "export-annual",
            "--year",
            "2026",
            "--out-dir",
            str(tmp_path / "cli-out"),
            "--db",
            str(db),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode != 0
    assert "race_shosai" in completed.stderr
    assert "Traceback" not in completed.stderr
    assert "Traceback" not in completed.stdout
