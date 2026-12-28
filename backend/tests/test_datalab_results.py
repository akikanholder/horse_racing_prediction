"""確定結果・払戻・最終オッズ。合成 SQLite だけを使い、外には出ない。"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from backend.datalab.codes import (
    is_confirmed_data_kubun,
    is_final_odds_data_kubun,
    is_payout_data_kubun,
)
from backend.datalab.convert import parse_win_odds
from backend.datalab.post_d import PostDStore
from backend.datalab.results import convert_raw_run, read_snapshot_races, settled_from_snapshot
from backend.datalab.snapshot import open_snapshot
from backend.models.race import Race, RaceCard, RaceEntry, SettledFinisher, SettledRaceResult
from backend.services.collection_service import collect_meeting
from backend.services.result_backfill import backfill_settled_results
from backend.services.settled_lookup import lookup_settled_race
from backend.utils.host_policy import HostCooldown
from tests.datalab_fixtures import H_MANY, build_snapshot_v2, settled_result

AS_OF = date(2026, 12, 14)
BOUNDARY = date(2026, 12, 13)
AFTER = date(2026, 12, 14)
RACE_BEFORE = "202612130501"
RACE_AFTER = "202612140501"
CODE_BEFORE = "2026121305050801"
CODE_MIXED = "2026121205050801"


def _add_run(conn: sqlite3.Connection, **fields: object) -> None:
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
        "track_type",
        "distance",
        "going",
        "field_size",
        "umaban",
        "finish_order",
        "win_odds",
        "data_kubun",
        "finish_time",
        "last_3f",
        "last_4f",
        "weight_carried",
        "body_weight",
        "margin",
    ]
    row = {
        "ketto_toroku_bango": H_MANY,
        "race_code": CODE_BEFORE,
        "race_date": BOUNDARY.isoformat(),
        "venue_code": "05",
        "venue": "東京",
        "race_no": 1,
        "kai": 5,
        "nichime": 8,
        "race_name": "確定",
        "track_type": "芝",
        "distance": 1600,
        "going": "良",
        "field_size": 1,
        "umaban": 1,
        "finish_order": 1,
        "win_odds": 4.5,
        "data_kubun": "7",
        "finish_time": "1:34.0",
        "last_3f": 34.5,
        "last_4f": 46.0,
        "weight_carried": 56.0,
        "body_weight": 480,
        "margin": "0.0",
    }
    row.update(fields)
    conn.execute(
        f"INSERT INTO runs ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [row[column] for column in columns],
    )


def _snapshot(path: Path, *, payouts: bool = True, odds: bool = True, empty_payouts: bool = False) -> None:
    build_snapshot_v2(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE meta SET value = ? WHERE key = 'results_as_of'", (BOUNDARY.isoformat(),))
        conn.execute("UPDATE meta SET value = ? WHERE key = 'db_as_of'", (BOUNDARY.isoformat(),))
        _add_run(conn)
        for index, kubun in enumerate(("1", "2", "A", None, ""), start=2):
            _add_run(
                conn,
                ketto_toroku_bango=f"10000000{index:02d}",
                race_code=CODE_MIXED,
                race_date="2026-12-12",
                race_name=f"混在{kubun}",
                umaban=index,
                finish_order=index,
                data_kubun=kubun,
            )
        _add_run(
            conn,
            race_code=CODE_MIXED,
            race_date="2026-12-12",
            race_name="混在確定",
            umaban=1,
            finish_order=1,
            data_kubun="7",
        )
        if payouts:
            conn.execute(
                "CREATE TABLE payouts ("
                "race_code TEXT, race_date TEXT, bet_type TEXT, combination TEXT, "
                "payout INTEGER, popularity INTEGER, data_kubun TEXT)"
            )
            if not empty_payouts:
                conn.execute(
                    "INSERT INTO payouts VALUES (?, ?, '単勝', '1', 450, 1, '2')",
                    (CODE_BEFORE, BOUNDARY.isoformat()),
                )
                conn.execute(
                    "INSERT INTO payouts VALUES (?, ?, '単勝', '1', 999, 1, '7')",
                    (CODE_BEFORE, BOUNDARY.isoformat()),
                )
                conn.execute(
                    "INSERT INTO payouts VALUES (?, ?, '単勝', '1', 111, 1, '1')",
                    (CODE_BEFORE, BOUNDARY.isoformat()),
                )
        if odds:
            conn.execute(
                "CREATE TABLE final_win_odds ("
                "race_code TEXT, race_date TEXT, umaban INTEGER, win_odds TEXT, "
                "popularity INTEGER, data_kubun TEXT)"
            )
            conn.execute(
                "INSERT INTO final_win_odds VALUES (?, ?, 1, '0045', 1, '5')",
                (CODE_BEFORE, BOUNDARY.isoformat()),
            )
            conn.execute(
                "INSERT INTO final_win_odds VALUES (?, ?, 1, '0099', 1, '4')",
                (CODE_BEFORE, BOUNDARY.isoformat()),
            )
        conn.commit()
    finally:
        conn.close()


class _Official:
    def __init__(self, *, fail: Exception | None = None):
        self.fail = fail
        self.calls: list[str] = []
        self.listed: list[date] = []

    def list_races(self, meeting: date):
        self.listed.append(meeting)
        self.calls.append(f"list:{meeting.isoformat()}")
        if self.fail is not None:
            raise self.fail
        return [RACE_AFTER]

    def get_settled_race_result(self, race_id: str, **kwargs):
        del kwargs
        self.calls.append(race_id)
        if self.fail is not None:
            raise self.fail
        return SettledRaceResult(
            race_id=race_id,
            race_name="公式",
            race_date=AFTER,
            venue="東京",
            entry_count=1,
            fetched_at=datetime(2026, 12, 14, 16, 0, tzinfo=UTC),
            complete=True,
            result_phase="confirmed",
            source="jra_html",
            results=[
                SettledFinisher(
                    rank=1,
                    status="finished",
                    horse_number=1,
                    horse_name="公式馬",
                    horse_id=H_MANY,
                    odds=3.2,
                )
            ],
        )


def test_data_kubun_filters_keep_only_confirmed_rows(tmp_path: Path):
    snap = tmp_path / "snap.sqlite"
    _snapshot(snap)
    reader = open_snapshot(snap)
    try:
        races = {race.race_code: race for race in read_snapshot_races(reader)}
        mixed = races[CODE_MIXED]
        assert [row["data_kubun"] for row in mixed.runs] == ["7"]
        assert mixed.runs[0]["umaban"] == 1
        confirmed = races[CODE_BEFORE]
        assert confirmed.payouts[0].payout == 450
        assert all(item.payout != 999 and item.payout != 111 for item in confirmed.payouts)
        assert confirmed.win_odds[1][0] == 4.5
        settled = settled_from_snapshot(confirmed)
        assert settled.results[0].odds == 4.5
        assert settled.source == "datalab"
    finally:
        reader.close()
    assert is_confirmed_data_kubun("7") is True
    assert is_confirmed_data_kubun("1") is False
    assert is_payout_data_kubun("2") is True
    assert is_payout_data_kubun("7") is False
    assert is_final_odds_data_kubun("5") is True
    assert is_final_odds_data_kubun("2") is False


def test_missing_and_empty_payout_odds_tables_are_safe(tmp_path: Path):
    missing = tmp_path / "missing-tables.sqlite"
    _snapshot(missing, payouts=False, odds=False)
    reader = open_snapshot(missing)
    try:
        races = read_snapshot_races(reader, on=BOUNDARY)
        assert races
        assert races[0].payouts == []
        assert races[0].payouts_available is False
        assert races[0].odds_available is False
        settled = settled_from_snapshot(races[0])
        assert settled.results
        assert "unavailable" in (settled.warning or "")
    finally:
        reader.close()
    empty = tmp_path / "empty-tables.sqlite"
    _snapshot(empty, payouts=True, odds=True, empty_payouts=True)
    conn = sqlite3.connect(empty)
    try:
        conn.execute("DELETE FROM final_win_odds")
        conn.commit()
    finally:
        conn.close()
    reader = open_snapshot(empty)
    try:
        races = read_snapshot_races(reader, on=BOUNDARY)
        assert races[0].payouts_available is True
        assert races[0].payouts == []
        assert races[0].odds_available is True
        assert races[0].win_odds == {}
    finally:
        reader.close()


def test_boundary_uses_snapshot_without_http_and_after_prefers_post_d(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    post_path = tmp_path / "post.sqlite"
    _snapshot(snap)
    official = _Official()
    before = lookup_settled_race(
        RACE_BEFORE,
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
    )
    assert before.source == "datalab"
    assert before.http_calls == 0
    assert official.calls == []
    assert before.result is not None
    assert before.results_as_of == BOUNDARY
    store = PostDStore(post_path)
    try:
        stored = settled_result(H_MANY, race_date=AFTER)
        stored = stored.model_copy(update={"race_id": RACE_AFTER, "race_date": AFTER, "venue": "東京"})
        assert store.record_settled(stored, None).recorded is True
    finally:
        store.close()
    cached = lookup_settled_race(
        RACE_AFTER,
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
    )
    assert cached.source == "post_d"
    assert cached.http_calls == 0
    assert official.calls == []
    missing_path = tmp_path / "post-miss.sqlite"
    fetched = lookup_settled_race(
        RACE_AFTER,
        snapshot_path=str(snap),
        post_d_path=str(missing_path),
        official=official,
    )
    assert fetched.source == "jra_accessS"
    assert fetched.http_calls == 1
    assert official.calls == [RACE_AFTER]
    again = lookup_settled_race(
        RACE_AFTER,
        snapshot_path=str(snap),
        post_d_path=str(missing_path),
        official=official,
    )
    assert again.source == "post_d"
    assert official.calls == [RACE_AFTER]


def test_backfill_splits_days_skips_stored_and_does_not_swallow_gate(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    post_path = tmp_path / "post.sqlite"
    _snapshot(snap)
    official = _Official()
    first = backfill_settled_results(
        until=date(2026, 12, 15),
        max_days=1,
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
        meeting_days=[date(2026, 12, 14), date(2026, 12, 15)],
    )
    assert first.fetched_days == [date(2026, 12, 14)]
    assert first.remaining_days == [date(2026, 12, 15)]
    assert official.listed == [date(2026, 12, 14)]
    second = backfill_settled_results(
        until=date(2026, 12, 15),
        max_days=1,
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
        meeting_days=[date(2026, 12, 14), date(2026, 12, 15)],
    )
    assert second.skipped_days == [date(2026, 12, 14)]
    assert second.fetched_days == [date(2026, 12, 15)]
    blocked = _Official(fail=HostCooldown("jra", 1_700_000_000.0))
    with pytest.raises(HostCooldown):
        backfill_settled_results(
            until=date(2026, 12, 16),
            max_days=1,
            snapshot_path=str(snap),
            post_d_path=str(tmp_path / "post-gate.sqlite"),
            official=blocked,
            meeting_days=[date(2026, 12, 16)],
        )


def test_as_of_blocks_lookahead_and_missing_snapshot_continues(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    _snapshot(snap)
    official = _Official()
    blocked = lookup_settled_race(
        RACE_BEFORE,
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        as_of=BOUNDARY,
        official=official,
    )
    assert blocked.result is None
    assert blocked.reason == "as_of lookahead blocked"
    assert official.calls == []
    allowed = lookup_settled_race(
        RACE_BEFORE,
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        as_of=AS_OF,
        official=official,
    )
    assert allowed.result is not None
    assert allowed.source == "datalab"

    class _Jra:
        def list_races(self, on, venue):
            return ["202612140501"]

        def card(self, race_id: str):
            return RaceCard(
                race=Race(
                    race_id=race_id,
                    race_name="テスト",
                    race_number=1,
                    race_date=AFTER,
                    venue="東京",
                    venue_code="05",
                    distance=1600,
                    track_type="芝",
                ),
                entries=[RaceEntry(horse_name="テストホース", horse_id=H_MANY, sex="牡", age=4)],
            )

        def odds(self, race_id: str):
            return {"status": "ok"}

        def track(self, on, venue: str):
            return {"status": "ok"}

    report, code = collect_meeting(
        AFTER,
        "東京",
        race_ids=[RACE_AFTER],
        snapshot_path=str(tmp_path / "no-such.sqlite"),
        post_d_path=str(tmp_path / "post-missing.sqlite"),
        source=_Jra(),
        now=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
        as_of=date(2026, 12, 15),
    )
    assert code == 0
    names = {item.name: item for item in report.races[0].items}
    assert names["entries"].status == "ok"
    assert names["results"].status in {"missing", "datalab_unavailable"}
    raw = convert_raw_run(
        {
            "tansho_odds": "0045",
            "futan_juryo": "560",
            "bataiju": "480",
            "soha_time": "1340",
            "time_sa": "000",
            "kohan_3f": "345",
            "kohan_4f": "460",
            "track_code": "17",
            "shiba_babajotai_code": "1",
            "dirt_babajotai_code": "3",
        }
    )
    assert raw["win_odds"] == parse_win_odds("0045")
    assert raw["finish_time"] == "1:34.0"
    assert raw["last_3f"] == 34.5
    assert raw["last_4f"] == 46.0
    assert raw["weight_carried"] == 56.0
    assert raw["body_weight"] == 480
    assert raw["going"] == "良"
    heavy = convert_raw_run({"bataiju": "999"})
    assert heavy["body_weight"] is None


def test_ambiguous_project_id_before_boundary_does_not_call_official(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    _snapshot(snap)
    official = _Official()
    missing = lookup_settled_race(
        "202601040502",
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        official=official,
    )
    assert missing.http_calls == 0
    assert official.calls == []
    assert missing.source == "datalab"
    assert missing.reason == "snapshot race missing"
    assert missing.results_as_of == BOUNDARY


def test_ambiguous_project_id_hits_post_d_without_key_shift(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    post_path = tmp_path / "post.sqlite"
    _snapshot(snap)
    conn = sqlite3.connect(snap)
    try:
        conn.execute("UPDATE meta SET value = '2026-01-31' WHERE key = 'results_as_of'")
        conn.execute("UPDATE meta SET value = '2026-01-31' WHERE key = 'db_as_of'")
        conn.commit()
    finally:
        conn.close()
    stored = SettledRaceResult(
        race_id="202602010501",
        race_name="蓄積",
        race_date=date(2026, 2, 1),
        venue="東京",
        entry_count=1,
        fetched_at=datetime(2026, 2, 1, 16, 0, tzinfo=UTC),
        complete=True,
        result_phase="confirmed",
        source="jra_html",
        results=[
            SettledFinisher(
                rank=1,
                status="finished",
                horse_number=1,
                horse_name="蓄積馬",
                horse_id=H_MANY,
            )
        ],
    )
    store = PostDStore(post_path)
    try:
        assert store.record_settled(stored, None).recorded is True
        assert store.has_race("202602010501") is True
        assert store.has_race("202602010201") is False
    finally:
        store.close()
    official = _Official()
    hit = lookup_settled_race(
        "202602010501",
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
    )
    assert hit.source == "post_d"
    assert hit.http_calls == 0
    assert official.calls == []
    assert hit.result is not None
    assert hit.result.race_id == "202602010501"
    assert hit.result.race_date == date(2026, 2, 1)


def test_backfill_does_not_mark_empty_list_complete(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    post_path = tmp_path / "post.sqlite"
    _snapshot(snap)

    class _Empty(_Official):
        def list_races(self, meeting: date):
            self.listed.append(meeting)
            self.calls.append(f"list:{meeting.isoformat()}")
            return []

    official = _Empty()
    report = backfill_settled_results(
        until=date(2026, 12, 14),
        max_days=1,
        snapshot_path=str(snap),
        post_d_path=str(post_path),
        official=official,
        meeting_days=[date(2026, 12, 14)],
    )
    assert report.fetched_days == []
    assert report.remaining_days == [date(2026, 12, 14)]
    store = PostDStore(post_path)
    try:
        assert store.day_complete(date(2026, 12, 14)) is False
    finally:
        store.close()
