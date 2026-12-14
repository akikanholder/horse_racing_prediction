"""収集。JRA も netkeiba も外には出ない。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from backend.datalab.horse_repo import HorseRepository
from backend.models.race import Race, RaceCard, RaceEntry
from backend.services.collection_service import MEETING_CALENDAR_UNAVAILABLE, collect_meeting
from backend.utils.egress import EgressProof
from backend.utils.host_policy import HostCooldown
from tests.datalab_fixtures import H_ABSENT, H_MANY, build_snapshot, build_snapshot_v2

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
ON = datetime(2026, 12, 7, tzinfo=UTC).date()
RACE = "202612060711"


def _entry(horse_id: str, name: str) -> RaceEntry:
    return RaceEntry(horse_name=name, horse_id=horse_id, sex="牡", age=4)


def _card(*entries: RaceEntry) -> RaceCard:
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
        entries=list(entries),
    )


class _Jra:
    def __init__(self, card: RaceCard | None, *, fail: Exception | None = None):
        self.card_value = card
        self.fail = fail
        self.calls: list[str] = []

    def list_races(self, on, venue):
        return [RACE]

    def card(self, race_id: str):
        self.calls.append("card")
        if self.fail is not None:
            raise self.fail
        return self.card_value

    def odds(self, race_id: str):
        self.calls.append("odds")
        if self.fail is not None:
            raise self.fail
        return {"status": "ok"}

    def track(self, on, venue: str):
        self.calls.append("track")
        if self.fail is not None:
            raise self.fail
        return {"status": "ok"}


class _Fetch:
    """既定は出口を判定できない。``asn`` を渡したときだけ調教 URL まで進む。"""

    def __init__(self, asn: str | None = None) -> None:
        self.asn = asn
        self.urls: list[str] = []

    def get(self, url: str, params=None, headers=None, encoding=None) -> str:
        self.urls.append(url)
        if self.asn is None:
            return "<html><p>空</p></html>"
        if "cdn-cgi/trace" in url:
            return "warp=off\nloc=JP\ngateway=off\nip=203.0.113.55\n"
        if "rdap.org" in url:
            return (
                '{"country":"JP","name":"OCN","arin_originas0_originautnums":"' + self.asn + '"}'
            )
        return "<html><p>空</p></html>"


def _proof() -> EgressProof:
    return EgressProof(
        id="p",
        asn=4713,
        org=None,
        country="JP",
        checked_at=NOW,
        expires_at=NOW + timedelta(minutes=10),
        matched_by="asn",
    )


def _item(report, name: str):
    return next(item for item in report.races[0].items if item.name == name)


def test_egress_block_keeps_the_other_items_and_exits_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "v2.sqlite"
    build_snapshot_v2(snap)
    fetch = _Fetch()
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(_card(_entry(H_MANY, "テストホース"), _entry(H_ABSENT, "未登録"))),
        proof=None,
        fetch=fetch,
        now=NOW,
    )
    assert code == 0
    assert all("oikiri.html" not in url for url in fetch.urls)
    assert _item(report, "entries").status == "ok"
    assert _item(report, "horses").status == "ok"
    assert _item(report, "odds").status == "ok"
    assert _item(report, "track").status == "ok"
    workouts = _item(report, "workouts")
    assert workouts.status == "partial"
    assert workouts.reason == "trace_malformed"
    assert all("oikiri.html" not in url for url in fetch.urls)
    assert report.freshness.workouts_slop_as_of == datetime(2026, 11, 20).date()
    assert report.freshness.workouts_wood_as_of == datetime(2026, 11, 25).date()
    assert report.freshness.results_as_of == datetime(2026, 11, 30).date()
    assert report.freshness.entries_as_of == datetime(2026, 12, 6).date()
    assert [horse.horse_id for horse in report.races[0].horses] == [H_MANY, H_ABSENT]
    assert report.datalab_status.status == "ok"
    assert report.datalab_status.workouts_through == datetime(2026, 11, 20).date()
    assert report.datalab_status.gap_dates == [datetime(2026, 12, 6).date()]
    assert MEETING_CALENDAR_UNAVAILABLE not in report.warnings
    assert report.skip_reason == []


def test_jra_cooldown_sets_exit_3_and_still_calls_netkeiba(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "v2.sqlite"
    build_snapshot_v2(snap)
    fetch = _Fetch(asn="4713")
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=["202607040211"],
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(None, fail=HostCooldown("jra", 1_700_000_000.0)),
        proof=_proof(),
        fetch=fetch,
        now=NOW,
    )
    assert code == 3
    assert _item(report, "entries").status == "cooldown"
    assert _item(report, "entries").reason is not None
    assert _item(report, "entries").reason.startswith("jra_cooldown:")
    assert _item(report, "odds").status == "cooldown"
    assert any("oikiri.html" in url for url in fetch.urls)
    assert "202607040211" in report.skip_reason


def test_missing_snapshot_still_finishes(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    fetch = _Fetch()
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(tmp_path / "missing.sqlite"),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(_card(_entry(H_MANY, "テストホース"))),
        proof=None,
        fetch=fetch,
        now=NOW,
    )
    assert code == 0
    assert report.datalab_status.status == "unavailable"
    assert _item(report, "horses").status == "datalab_unavailable"
    assert _item(report, "workouts").status == "datalab_unavailable"
    assert _item(report, "entries").status == "ok"
    assert MEETING_CALENDAR_UNAVAILABLE in report.warnings
    assert report.datalab_status.gap_dates is None
    assert all("oikiri.html" not in url for url in fetch.urls)


def test_v1_snapshot_has_no_gap_dates(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "v1.sqlite"
    build_snapshot(snap)
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(_card(_entry(H_MANY, "テストホース"))),
        proof=None,
        fetch=_Fetch(),
        now=NOW,
    )
    assert code == 0
    assert report.datalab_status.gap_dates is None
    assert MEETING_CALENDAR_UNAVAILABLE in report.warnings
    assert report.datalab_status.workouts_slop_as_of is None


def test_horse_repo_gate_is_not_swallowed(tmp_path, monkeypatch):
    monkeypatch.setenv("HRP_STATE_DIR", str(tmp_path / "state"))
    snap = tmp_path / "v2.sqlite"
    build_snapshot_v2(snap)

    def _boom(*_args, **_kwargs):
        raise HostCooldown("jra", 4.0)

    monkeypatch.setattr(HorseRepository, "assemble_basic", _boom)
    report, code = collect_meeting(
        ON,
        "中京",
        race_ids=[RACE],
        snapshot_path=str(snap),
        post_d_path=str(tmp_path / "post.sqlite"),
        source=_Jra(_card(_entry(H_MANY, "テストホース"))),
        proof=None,
        fetch=_Fetch(),
        now=NOW,
    )
    assert code == 3
    assert _item(report, "horses").status == "cooldown"
    assert _item(report, "odds").status == "ok"
    assert _item(report, "workouts").status in {"partial", "not_collected", "ok", "missing"}
