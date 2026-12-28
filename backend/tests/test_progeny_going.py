"""産駒の道悪集計、増分、収集。合成 SQLite だけを使い、外には出ない。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from backend.datalab.post_d import PostDStore
from backend.datalab.progeny_going import (
    SOURCE_ALL_PROGENY,
    SOURCE_WITH_INCREMENT,
    aggregate_sire_going,
    aggregate_sire_going_from_path,
)
from backend.datalab.progeny_going_store import (
    SIRE_GOING_EMPTY,
    SIRE_GOING_LOOKAHEAD,
    ProgenyGoingStore,
    assemble_progeny_going,
)
from backend.datalab.snapshot import open_snapshot
from backend.datalab.snapshot_schema import apply_snapshot_schema
from backend.models.race import Race, RaceCard, RaceEntry, SettledFinisher, SettledRaceResult
from backend.services.collection_service import collect_meeting
from backend.utils.date_utils import TOKYO
from tests.datalab_fixtures import CONFIRMED_DAY, H_MANY, build_snapshot_v2, meta_values

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
ON = date(2026, 12, 7)
RACE = "202612060711"
AS_OF = date(2026, 11, 30)

SIRE_A = "0000000001"
SIRE_B = "0000000099"
DAMSIRE_A = "0000000005"
H1 = "1000000101"
H2 = "1000000102"
H3 = "1000000103"
H4 = "1000000104"


def _source_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE race_shosai (
                race_code TEXT, data_kubun TEXT, track_code TEXT,
                shiba_babajotai_code TEXT, dirt_babajotai_code TEXT,
                kaisai_nen TEXT, kaisai_gappi TEXT, keibajo_code TEXT
            );
            CREATE TABLE umagoto_race_joho (
                race_code TEXT, ketto_toroku_bango TEXT, data_kubun TEXT,
                ijo_kubun_code TEXT, nyusen_juni TEXT
            );
            CREATE TABLE kyosoba_master2 (
                ketto_toroku_bango TEXT,
                ketto1_hanshoku_toroku_bango TEXT,
                ketto1_bamei TEXT,
                ketto5_hanshoku_toroku_bango TEXT,
                ketto5_bamei TEXT
            );
            """
        )
        horses = [
            (H1, SIRE_A, "同名サイアー", DAMSIRE_A, "母父A"),
            (H2, SIRE_B, "同名サイアー", DAMSIRE_A, "母父A"),
            (H3, SIRE_A, "同名サイアー", "0000000008", "母父B"),
            (H4, SIRE_A, "同名サイアー", DAMSIRE_A, "母父A"),
        ]
        conn.executemany(
            "INSERT INTO kyosoba_master2 VALUES (?, ?, ?, ?, ?)",
            horses,
        )
        races = [
            # 芝・重。集計する
            ("2026112205010101", "7", "11", "3", "0", "2026", "1122", "05"),
            # ダート・不良。集計する
            ("2026112305010102", "7", "23", "0", "4", "2026", "1123", "05"),
            # 芝・良。除外
            ("2026112405010103", "7", "11", "1", "0", "2026", "1124", "05"),
            # ダート・稍重。除外
            ("2026112505010104", "7", "24", "0", "2", "2026", "1125", "05"),
            # 障害。除外
            ("2026112605010105", "7", "51", "3", "3", "2026", "1126", "05"),
            # 地方。除外
            ("2026112742010106", "7", "23", "0", "4", "2026", "1127", "42"),
            # data_kubun 違い
            ("2026111505010107", "1", "11", "3", "0", "2026", "1115", "05"),
            ("2026111605010108", "2", "11", "3", "0", "2026", "1116", "05"),
            ("2026111705010109", "A", "11", "3", "0", "2026", "1117", "05"),
            ("2026111805010110", None, "11", "3", "0", "2026", "1118", "05"),
            ("2026111905010111", "", "11", "3", "0", "2026", "1119", "05"),
            # 対象日以降。先読み防止
            ("2026120105010112", "7", "11", "4", "0", "2026", "1201", "05"),
            # 取消
            ("2026112805010113", "7", "11", "3", "0", "2026", "1128", "05"),
            # 中止
            ("2026112905010114", "7", "11", "4", "0", "2026", "1129", "05"),
        ]
        conn.executemany("INSERT INTO race_shosai VALUES (?, ?, ?, ?, ?, ?, ?, ?)", races)
        runners = [
            ("2026112205010101", H1, "7", "0", "01"),
            ("2026112205010101", H2, "7", "0", "02"),
            ("2026112305010102", H1, "7", "0", "03"),
            ("2026112405010103", H1, "7", "0", "01"),
            ("2026112505010104", H1, "7", "0", "01"),
            ("2026112605010105", H1, "7", "0", "01"),
            ("2026112742010106", H1, "7", "0", "01"),
            ("2026111505010107", H1, "1", "0", "01"),
            ("2026111605010108", H1, "2", "0", "01"),
            ("2026111705010109", H1, "A", "0", "01"),
            ("2026111805010110", H1, None, "0", "01"),
            ("2026111905010111", H1, "", "0", "01"),
            ("2026112205010101", H3, "1", "0", "04"),
            ("2026120105010112", H1, "7", "0", "01"),
            ("2026112805010113", H4, "7", "1", "00"),
            ("2026112905010114", H4, "7", "3", "00"),
        ]
        conn.executemany("INSERT INTO umagoto_race_joho VALUES (?, ?, ?, ?, ?)", runners)
        conn.commit()
    finally:
        conn.close()


def _by_key(rows):
    return {(row.sire_no, row.role, row.surface, row.going): row for row in rows}


def test_only_confirmed_kubun_is_counted(tmp_path: Path):
    db = tmp_path / "se_ra.sqlite"
    _source_db(db)
    rows = _by_key(aggregate_sire_going_from_path(db, as_of=AS_OF, before=date(2026, 12, 1)))
    turf_soft = rows[(SIRE_A, "sire", "芝", "重")]
    assert turf_soft.starts == 1
    assert turf_soft.n1 == 1
    assert turf_soft.source == SOURCE_ALL_PROGENY
    dirt = rows[(SIRE_A, "sire", "ダート", "不良")]
    assert dirt.starts == 1
    assert dirt.n3 == 1
    assert (SIRE_A, "sire", "芝", "不良") in rows
    conn = sqlite3.connect(db)
    try:
        raw = aggregate_sire_going(conn, as_of=AS_OF, before=date(2026, 12, 1))
    finally:
        conn.close()
    assert _by_key(raw)[(SIRE_A, "sire", "芝", "重")].starts == 1


def test_going_and_surface_filters(tmp_path: Path):
    db = tmp_path / "se_ra.sqlite"
    _source_db(db)
    rows = aggregate_sire_going_from_path(db, as_of=AS_OF, before=date(2026, 12, 1))
    surfaces = {(row.surface, row.going) for row in rows}
    assert surfaces <= {("芝", "重"), ("芝", "不良"), ("ダート", "重"), ("ダート", "不良")}
    assert ("芝", "重") in surfaces
    assert ("ダート", "不良") in surfaces
    keyed = _by_key(rows)
    # 取消は入らない。中止は着外。
    bad = keyed[(SIRE_A, "sire", "芝", "不良")]
    assert bad.starts == 1
    assert bad.n_out == 1
    assert keyed[(SIRE_A, "sire", "芝", "重")].horses == 1


def test_sire_and_damsire_keys_do_not_mix_same_name(tmp_path: Path):
    db = tmp_path / "se_ra.sqlite"
    _source_db(db)
    rows = _by_key(aggregate_sire_going_from_path(db, as_of=AS_OF, before=date(2026, 12, 1)))
    a = rows[(SIRE_A, "sire", "芝", "重")]
    b = rows[(SIRE_B, "sire", "芝", "重")]
    assert a.starts == 1 and a.n1 == 1
    assert b.starts == 1 and b.n2 == 1
    damsire = rows[(DAMSIRE_A, "damsire", "芝", "重")]
    assert damsire.starts == 2
    assert damsire.horses == 2
    assert (SIRE_A, "damsire", "芝", "重") not in rows


def test_as_of_does_not_look_ahead(tmp_path: Path):
    db = tmp_path / "se_ra.sqlite"
    _source_db(db)
    before = _by_key(
        aggregate_sire_going_from_path(db, as_of=date(2026, 12, 13), before=date(2026, 12, 1))
    )
    after = _by_key(aggregate_sire_going_from_path(db, as_of=date(2026, 12, 13)))
    assert (SIRE_A, "sire", "芝", "不良") in before
    assert before[(SIRE_A, "sire", "芝", "不良")].starts == 1
    assert after[(SIRE_A, "sire", "芝", "不良")].starts == 2


def _snapshot_with_going(path: Path, *, empty: bool = False) -> None:
    build_snapshot_v2(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM sire_going")
        if not empty:
            conn.execute(
                "INSERT INTO sire_going (sire_no, role, surface, going, n1, n2, n3, n_out, "
                "starts, horses, as_of, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (SIRE_A, "sire", "芝", "重", 1, 0, 0, 2, 3, 3, CONFIRMED_DAY.isoformat(), "snap"),
            )
            conn.execute(
                "INSERT INTO sire_going (sire_no, role, surface, going, n1, n2, n3, n_out, "
                "starts, horses, as_of, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    DAMSIRE_A,
                    "damsire",
                    "ダート",
                    "不良",
                    0,
                    1,
                    0,
                    0,
                    1,
                    1,
                    CONFIRMED_DAY.isoformat(),
                    "snap",
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _record_soft(path: Path, horse_id: str, raced: date, going: str, rank: int) -> None:
    store = PostDStore(path)
    try:
        store.record_settled(
            SettledRaceResult(
                race_id="202612060711",
                race_name="増分",
                race_date=raced,
                venue="中京",
                distance=1800,
                track_type="芝",
                track_condition=going,
                weather="雨",
                entry_count=1,
                results=[
                    SettledFinisher(
                        rank=rank,
                        status="finished",
                        horse_number=1,
                        horse_name="テストホース",
                        horse_id=horse_id,
                        weight=58.0,
                        jockey_name="騎手",
                        finish_time="1:50.0",
                        margin="0.1",
                        last_3f=36.5,
                        popularity=1,
                        odds=2.5,
                        passing_order="1-1-1-1",
                        horse_weight=480,
                        horse_weight_diff=0,
                    )
                ],
                fetched_at=datetime(2026, 12, 6, 16, 0, tzinfo=TOKYO),
                complete=True,
                result_phase="confirmed",
                source="jra_html",
            ),
            Race(
                race_id="202612060711",
                race_name="増分",
                race_number=11,
                race_date=raced,
                venue="中京",
                venue_code="07",
                distance=1800,
                track_type="芝",
                round_number=4,
                day_number=2,
            ),
        )
    finally:
        store.close()


def test_increment_after_results_as_of_and_as_of_guard(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    _snapshot_with_going(snap)
    post_path = tmp_path / "post.sqlite"
    _record_soft(post_path, H_MANY, date(2026, 12, 6), "重", 2)
    _record_soft(post_path, H_MANY, date(2026, 12, 8), "重", 1)
    reader = open_snapshot(snap)
    post = PostDStore(post_path)
    store = ProgenyGoingStore(tmp_path / "going.sqlite")
    try:
        bundle = assemble_progeny_going(
            reader=reader,
            post=post,
            knowledge=ON,
            horse_ids=[H_MANY],
            store=store,
        )
        assert bundle.status == "ok"
        turf = next(row for row in bundle.by_horse[H_MANY].sire_going if row.going == "重")
        assert turf.starts == 4
        assert turf.n2 == 1
        assert turf.source == SOURCE_WITH_INCREMENT
        assert turf.scope_note is not None
        saved = store.load()
        assert saved[0].source == SOURCE_WITH_INCREMENT
        blocked = assemble_progeny_going(
            reader=reader,
            post=post,
            knowledge=CONFIRMED_DAY,
            horse_ids=[H_MANY],
            store=None,
        )
        assert blocked.status == "missing"
        assert blocked.reason == SIRE_GOING_LOOKAHEAD
        assert blocked.by_horse[H_MANY].sire_going == []
    finally:
        store.close()
        post.close()
        reader.close()


class _Jra:
    def __init__(self, card: RaceCard):
        self.card_value = card
        self.calls: list[str] = []

    def list_races(self, on, venue):
        return [RACE]

    def card(self, race_id: str):
        self.calls.append("card")
        return self.card_value

    def odds(self, race_id: str):
        self.calls.append("odds")
        return {"status": "ok"}

    def track(self, on, venue: str):
        self.calls.append("track")
        return {"status": "ok"}


class _Fetch:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def get(self, url: str, params=None, headers=None, encoding=None) -> str:
        self.urls.append(url)
        return "<html><p>空</p></html>"


def _card() -> RaceCard:
    return RaceCard(
        race=Race(
            race_id=RACE,
            race_name="テスト",
            race_number=11,
            race_date=ON,
            venue="中京",
            venue_code="07",
            distance=1800,
            track_type="ダート",
            round_number=4,
            day_number=2,
        ),
        entries=[
            RaceEntry(horse_name="テストホース", horse_id=H_MANY, sex="牡", age=4),
        ],
    )


def _item(report, name: str):
    return next(item for item in report.races[0].items if item.name == name)


def test_collect_reads_local_going_without_extra_http(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    _snapshot_with_going(snap)
    post_path = tmp_path / "post.sqlite"
    _record_soft(post_path, H_MANY, date(2026, 12, 6), "重", 2)
    fetch = _Fetch()
    source = _Jra(_card())
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        source=source,
        proof=None,
        fetch=fetch,
        now=NOW,
        as_of=ON,
    )
    assert code == 0
    assert source.calls == ["card", "odds", "track"]
    assert all("jra.go.jp" not in url and "horse" not in url for url in fetch.urls)
    going = _item(report, "sire_going")
    assert going.status == "ok"
    assert going.source == SOURCE_WITH_INCREMENT
    horse = report.races[0].horses[0]
    turf = next(row for row in horse.sire_going if row.surface == "芝" and row.going == "重")
    assert turf.starts == 4
    assert turf.sire_no == SIRE_A
    assert horse.damsire_going
    assert horse.damsire_going[0].role == "damsire"


def test_collect_empty_or_missing_snapshot_does_not_fetch_official(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    empty = tmp_path / "empty.sqlite"
    _snapshot_with_going(empty, empty=True)
    fetch = _Fetch()
    source = _Jra(_card())
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(empty),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=source,
        proof=None,
        fetch=fetch,
        now=NOW,
    )
    assert code == 0
    assert _item(report, "sire_going").status == "missing"
    assert _item(report, "sire_going").reason == SIRE_GOING_EMPTY
    assert SIRE_GOING_EMPTY in report.warnings
    assert report.races[0].horses[0].sire_going == []
    assert source.calls == ["card", "odds", "track"]
    missing_fetch = _Fetch()
    missing_source = _Jra(_card())
    missing, missing_code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(tmp_path / "no-such.sqlite"),
        post_d_path=str(tmp_path / "post2.sqlite"),
        source=missing_source,
        proof=None,
        fetch=missing_fetch,
        now=NOW,
    )
    assert missing_code == 0
    assert missing.datalab_status.status == "unavailable"
    assert _item(missing, "sire_going").status == "datalab_unavailable"
    assert _item(missing, "horses").status == "datalab_unavailable"
    assert missing_source.calls == ["card", "odds", "track"]


def test_collect_as_of_on_or_before_results_does_not_use_snapshot_totals(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    _snapshot_with_going(snap)
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        as_of=CONFIRMED_DAY,
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(_card()),
        proof=None,
        fetch=_Fetch(),
        now=NOW,
    )
    assert code == 0
    assert _item(report, "sire_going").reason == SIRE_GOING_LOOKAHEAD
    assert report.races[0].horses[0].sire_going == []


def test_store_roundtrip(tmp_path: Path):
    store = ProgenyGoingStore(tmp_path / "going.sqlite")
    try:
        from backend.datalab.progeny_going import SireGoingRow

        store.save(
            [
                SireGoingRow(
                    sire_no=SIRE_A,
                    role="sire",
                    surface="芝",
                    going="重",
                    n1=1,
                    starts=1,
                    horses=1,
                    as_of=AS_OF,
                    source=SOURCE_ALL_PROGENY,
                )
            ],
            as_of=AS_OF,
            source=SOURCE_ALL_PROGENY,
        )
        loaded = store.load()
        assert len(loaded) == 1
        assert loaded[0].sire_no == SIRE_A
        assert loaded[0].starts == 1
    finally:
        store.close()


def test_empty_snapshot_table_is_readable(tmp_path: Path):
    path = tmp_path / "bare.sqlite"
    conn = sqlite3.connect(path)
    try:
        apply_snapshot_schema(conn)
        for key, value in meta_values(schema_version="1").items():
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
    finally:
        conn.close()
    reader = open_snapshot(path)
    try:
        assert reader.sire_going_rows() == []
    finally:
        reader.close()
