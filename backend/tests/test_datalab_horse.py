"""馬情報の結合、サービス、CLI。ネットワークには出ない。"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import date, datetime

import pytest

from backend.cli import cmd_datalab_status, cmd_horse
from backend.datalab.convert import parse_last_3f, parse_last_4f, parse_win_odds
from backend.datalab.horse_repo import HorseRepository, merge_runs
from backend.datalab.post_d import PostDStore
from backend.datalab.results import convert_raw_run
from backend.datalab.snapshot import open_snapshot
from backend.datalab.status import datalab_status
from backend.models.race import CardPastStart, Race, RaceCard, RaceEntry, horse_track_bias
from backend.models.training import unavailable_training
from backend.services.race_service import HORSE_PAGE_UNSUPPORTED, RUNS_BEYOND_CARD, RaceService
from backend.utils.date_utils import TOKYO
from backend.utils.host_policy import HostCooldown
from tests.datalab_fixtures import (
    CONFIRMED_DAY,
    H_ABSENT,
    H_DEBUT,
    H_FEW,
    H_MANY,
    build_snapshot,
    settled_result,
)


class _QuietTraining:
    def training_for_race(self, race_id: str, race_name: str, names: list[str]):
        return {name: unavailable_training("not under test") for name in names}


def _race(day: date) -> Race:
    return Race(
        race_id=f"{day:%Y%m%d}0701",
        race_name="テストカップ",
        race_number=1,
        race_date=day,
        venue="中京",
        venue_code="07",
        distance=1800,
        track_type="ダート",
        direction="左",
    )


def _entry(horse_id: str, *starts: CardPastStart, name: str = "テストホース") -> RaceEntry:
    return RaceEntry(
        horse_name=name,
        horse_id=horse_id,
        sex="牡",
        age=4,
        sire_name="出馬表父",
        dam_name="出馬表母",
        damsire_name="出馬表母父",
        past_starts=list(starts),
    )


def _start(day: date, venue: str, title: str) -> CardPastStart:
    return CardPastStart(
        race_date=day,
        venue=venue,
        race_name=title,
        rank=1,
        entry_count=16,
        horse_number=1,
        distance=1800,
        track_type="ダート",
        track_condition="良",
    )


def test_runs_merge_cap_dedup_and_no_lookahead(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    post = PostDStore(tmp_path / "post.sqlite")
    reader = open_snapshot(snap)
    try:
        repo = HorseRepository(reader, post)
        before = date(2026, 12, 7)
        entry = _entry(
            H_MANY,
            _start(CONFIRMED_DAY, "東京", "同日の馬柱"),
            _start(date(2026, 12, 6), "中京", "馬柱後"),
            _start(before, "中京", "当日"),
        )
        horse = repo.assemble_horse(H_MANY, before=before, entry=entry)
        names = [item.race_name for item in horse.performances]
        assert len(horse.performances) == 20
        assert "NEW" in names
        assert "OLD" not in names
        assert "KUBUN2" not in names
        assert "AFTER_AS_OF" not in names
        assert "馬柱後" in names
        assert "同日の馬柱" not in names
        assert "当日" not in names
        assert horse.runs_source == "datalab+card"
        assert horse.data_as_of == CONFIRMED_DAY
        assert horse.performances[0].source == "jra_card"
        assert any(item.source == "datalab" for item in horse.performances)
        assert "fewer than 20" not in (horse.warning or "")
        assert RUNS_BEYOND_CARD not in (horse.warning or "")
        assert horse.pedigree is not None
        assert horse.pedigree.source == "datalab_snapshot"
        assert horse.pedigree.sire is not None
        assert horse.pedigree.sire.breeding_no == "0000000001"
        assert horse.pedigree.sire.name == "テストサイアー"
        assert "last_run_not_accumulated" in horse.gap_codes

        few = repo.assemble_horse(H_FEW, before=before)
        assert few.runs_source == "datalab"
        assert few.warning is not None
        assert "fewer than 20 runs (3)" in few.warning

        debut = repo.assemble_horse(H_DEBUT, before=before)
        assert debut.performances == []
        assert debut.warning == "debut"
        assert debut.gap_codes == []

        missing = repo.assemble_horse(H_ABSENT, before=before)
        assert "horse_not_in_snapshot" in missing.gap_codes
        assert "debut_profile_missing" in missing.gap_codes
        assert missing.warning == "datalab_horse_missing"
        assert missing.pedigree is not None
        assert missing.pedigree.source is None
    finally:
        reader.close()
        post.close()


def test_post_d_increments_four_scopes_and_not_direction(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    post = PostDStore(tmp_path / "post.sqlite")
    reader = open_snapshot(snap)
    try:
        assert post.record_settled(settled_result(H_MANY), None).recorded is True
        repo = HorseRepository(reader, post)
        horse = repo.assemble_horse(H_MANY, before=date(2026, 12, 7))
        assert horse.runs_source == "datalab+post_d"
        assert horse.warning is not None
        assert "stats_increment_partial" in horse.warning
        by_key = {(item.scope, item.key): item for item in horse.stats}
        career = by_key[("career", "all")]
        assert career.n1 == 6
        assert career.starts == 14
        assert career.source == "datalab_se_ra+post_d"
        assert career.as_of == date(2026, 12, 6)
        assert by_key[("venue_surface", "中京|ダート")].source == "post_d"
        assert by_key[("surface_distance", "ダート|1601-1800")].n1 == 1
        assert by_key[("going", "ダート|良")].starts == 1
        direction = by_key[("direction", "芝|左")]
        assert direction.n1 == 3
        assert direction.source == "datalab_se_ra"
        assert direction.as_of == CONFIRMED_DAY
        assert "last_run_not_accumulated" not in horse.gap_codes
    finally:
        reader.close()
        post.close()


def test_service_falls_back_to_the_card_without_a_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    service = RaceService(snapshot_path=str(tmp_path / "missing.sqlite"))
    service._training_scraper = _QuietTraining()  # type: ignore[assignment]
    start = _start(date(2026, 11, 1), "東京", "前走")
    card = RaceCard(
        race=_race(date(2026, 12, 7)),
        entries=[_entry(H_MANY, start)],
    )
    service._race_card = lambda race_id: card  # type: ignore[method-assign]
    horses = service.get_horses_for_race("202612070701")
    assert len(horses) == 1
    assert horses[0].warning == RUNS_BEYOND_CARD
    assert horses[0].source == "jra_html"
    assert [item.race_name for item in horses[0].recent_performances] == ["前走"]
    assert horses[0].runs_source is None
    assert service.get_horse_info(H_MANY, snapshot_path=str(tmp_path / "missing.sqlite")) is None
    assert service.datalab_unavailable_reason == "not_found"


def test_service_uses_the_snapshot_and_records_settled_results(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    post_path = tmp_path / "post.sqlite"
    service = RaceService(snapshot_path=str(snap), post_d_path=str(post_path))
    service._training_scraper = _QuietTraining()  # type: ignore[assignment]
    card = RaceCard(
        race=_race(date(2026, 12, 7)),
        entries=[
            _entry(H_MANY, _start(date(2026, 12, 6), "中京", "馬柱後")),
            _entry(H_ABSENT, name="未登録"),
        ],
    )
    service._race_card = lambda race_id: card  # type: ignore[method-assign]
    horses = service.get_horses_for_race("202612070701")
    by_id = {horse.horse_id: horse for horse in horses}
    assert by_id[H_MANY].runs_source == "datalab+card"
    assert "馬柱後" in [item.race_name for item in by_id[H_MANY].recent_performances]
    assert RUNS_BEYOND_CARD not in (by_id[H_MANY].warning or "")
    assert by_id[H_ABSENT].gap_codes == ["horse_not_in_snapshot", "debut_profile_missing"]
    assert by_id[H_ABSENT].warning == "datalab_horse_missing"

    settled = settled_result(H_MANY)
    service._results = type(
        "Results", (), {"get_settled_race_result": lambda self, race_id, **kwargs: settled}
    )()
    recorded = service.get_settled_race_result("202612060711")
    assert recorded.complete is True
    assert recorded.warning is None
    store = PostDStore(post_path)
    try:
        assert store.has_race("202612060711") is True
    finally:
        store.close()

    def _fail(self, settled_row, race):
        raise OSError("disk full")

    monkeypatch.setattr(PostDStore, "record_settled", _fail)
    failed = service.get_settled_race_result("202612060711")
    assert failed.results
    assert failed.warning is not None
    assert "post_d record failed" in failed.warning

    def _gate(self, settled_row, race):
        raise HostCooldown("jra", 10.0)

    monkeypatch.setattr(PostDStore, "record_settled", _gate)
    with pytest.raises(HostCooldown):
        service.get_settled_race_result("202612060711")


def test_cli_horse_and_datalab_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    missing = tmp_path / "missing.sqlite"
    cmd_horse(
        argparse.Namespace(
            horse_id=H_MANY,
            as_of=None,
            snapshot=str(missing),
            json=False,
        )
    )
    text = capsys.readouterr().out
    assert text.strip() == f"{HORSE_PAGE_UNSUPPORTED} (datalab_unavailable: not_found)"

    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    cmd_horse(
        argparse.Namespace(
            horse_id=H_DEBUT,
            as_of=date(2026, 12, 7),
            snapshot=str(snap),
            json=True,
        )
    )
    body = capsys.readouterr().out
    assert '"debut"' in body
    assert H_DEBUT in body

    status = datalab_status(
        str(snap),
        on_date=date(2026, 12, 7),
        expected_meeting_dates=[date(2026, 12, 6), date(2026, 11, 30)],
    )
    assert status.status == "ok"
    assert status.db_as_of == CONFIRMED_DAY
    assert status.entries_as_of == date(2026, 12, 6)
    assert status.days_behind == 7
    assert status.gap_dates == [date(2026, 12, 6)]
    assert "P16" in status.provisional_unconfirmed
    assert "P2" not in status.provisional_unconfirmed
    assert "P1" not in status.provisional_unconfirmed
    assert status.etl_current_dataspec == "RCVN"
    cmd_datalab_status(argparse.Namespace(snapshot=str(missing), on_date=None, json=True))
    printed = capsys.readouterr().out
    assert '"unavailable"' in printed
    assert '"not_found"' in printed


def test_reader_closes_when_post_d_path_is_a_directory(tmp_path, monkeypatch):
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    post_dir = tmp_path / "post-dir"
    post_dir.mkdir()
    opened: list[object] = []
    real_open = open_snapshot

    def _capture(path):
        reader = real_open(path)
        opened.append(reader)
        return reader

    monkeypatch.setattr("backend.datalab.snapshot.open_snapshot", _capture)
    service = RaceService(snapshot_path=str(snap), post_d_path=str(post_dir))
    with pytest.raises(sqlite3.OperationalError):
        service.get_horse_info(H_MANY)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].horses([H_MANY])  # type: ignore[attr-defined]

    opened.clear()
    service._training_scraper = _QuietTraining()  # type: ignore[assignment]
    service._race_card = lambda race_id: RaceCard(  # type: ignore[method-assign]
        race=_race(date(2026, 12, 7)),
        entries=[_entry(H_MANY)],
    )
    with pytest.raises(sqlite3.OperationalError):
        service.get_horses_for_race("202612070701")
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].horses([H_MANY])  # type: ignore[attr-defined]


def test_assemble_basic_matches_assemble_race(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    reader = open_snapshot(snap)
    post = PostDStore(tmp_path / "post.sqlite")
    try:
        repo = HorseRepository(reader, post)
        race = _race(date(2026, 12, 7))
        entries = [
            _entry(H_MANY, _start(date(2026, 12, 6), "中京", "馬柱後")),
            _entry(H_ABSENT, name="未登録"),
        ]
        bias = horse_track_bias()
        training = unavailable_training("not under test")
        by_name = {entry.horse_name: training for entry in entries}
        together = repo.assemble_race(race, entries, training_by_name=by_name, bias=bias)
        alone = [
            repo.assemble_basic(
                entry, before=race.race_date, bias=bias, training=by_name[entry.horse_name]
            )
            for entry in entries
        ]
        assert [horse.model_dump() for horse in together] == [horse.model_dump() for horse in alone]
    finally:
        reader.close()
        post.close()


def test_collection_converts_raw_odds_and_furlongs_with_shared_parsers():
    raw = {
        "race_date": date(2026, 11, 30),
        "venue": "東京",
        "venue_code": "05",
        "race_no": 1,
        "race_name": "換算",
        "tansho_odds": "0045",
        "kohan_3f": "345",
        "kohan_4f": "460",
        "finish_order": 1,
        "umaban": 1,
    }
    converted = convert_raw_run(raw)
    assert converted["win_odds"] == parse_win_odds("0045")
    assert converted["last_3f"] == parse_last_3f("345")
    assert converted["last_4f"] == parse_last_4f("460")
    merged = merge_runs([raw], [], [], before=date(2026, 12, 7))
    assert len(merged) == 1
    assert merged[0].odds == pytest.approx(4.5)
    assert merged[0].last_3f == pytest.approx(34.5)
    kept = merge_runs(
        [
            {
                "race_date": date(2026, 11, 23),
                "venue": "東京",
                "venue_code": "05",
                "race_no": 1,
                "race_name": "正規",
                "win_odds": 4.5,
                "last_3f": 34.5,
                "last_4f": 46.0,
            }
        ],
        [],
        [],
        before=date(2026, 12, 7),
    )
    assert kept[0].odds == pytest.approx(4.5)
    assert kept[0].last_3f == pytest.approx(34.5)


def test_snapshot_reader_keeps_normalized_odds_and_furlongs(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    reader = open_snapshot(snap)
    post = PostDStore(tmp_path / "post.sqlite")
    try:
        rows = reader.runs([H_MANY], before=date(2026, 12, 7))[H_MANY]
        newest = next(row for row in rows if row.get("race_name") == "NEW")
        assert newest["win_odds"] == pytest.approx(4.5)
        assert newest["last_3f"] == pytest.approx(34.5)
        horse = HorseRepository(reader, post).assemble_horse(H_MANY, before=date(2026, 12, 7))
        performance = next(item for item in horse.performances if item.race_name == "NEW")
        assert performance.odds == pytest.approx(4.5)
        assert performance.last_3f == pytest.approx(34.5)
    finally:
        reader.close()
        post.close()


def test_assemble_reraises_a_gate_exception(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "snap.sqlite"
    build_snapshot(snap)
    service = RaceService(snapshot_path=str(snap), post_d_path=str(tmp_path / "post.sqlite"))

    def _boom(*args, **kwargs):
        raise HostCooldown("jra", 4.0)

    monkeypatch.setattr(HorseRepository, "assemble_horse", _boom)
    with pytest.raises(HostCooldown):
        service.get_horse_info(H_MANY, before=datetime(2026, 12, 7, tzinfo=TOKYO).date())
