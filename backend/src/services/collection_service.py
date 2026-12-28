"""開催ごとの収集。調教が失敗しても、他の項目は最後まで走る。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Protocol

from backend.datalab.horse_repo import HorseRepository
from backend.datalab.ids import normalize_registration
from backend.datalab.post_d import PostDStore
from backend.datalab.progeny_going_store import ProgenyGoingStore, assemble_progeny_going
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot
from backend.datalab.status import DatalabStatus, datalab_status
from backend.datalab.workouts import assemble_horse_training, workout_coverage
from backend.models.collection import (
    CollectedHorse,
    CollectedRace,
    CollectionReport,
    DataFreshness,
    ItemStatus,
)
from backend.models.race import RaceCard, horse_track_bias
from backend.scrapers.jra_gate import GATE_EXCEPTIONS, gate_reason, raise_if_gate
from backend.scrapers.netkeiba_training import Fetch, TrainingFetch, fetch_oikiri
from backend.services.settled_lookup import lookup_settled_race
from backend.utils.egress import EgressProof
from backend.utils.host_policy import CapExceeded, HostCooldown

MEETING_CALENDAR_UNAVAILABLE = "meeting_calendar_unavailable"


class MeetingSource(Protocol):
    """JRA 公式。テストは偽の実装を渡す。"""

    def list_races(self, on: date, venue: str) -> list[str]: ...

    def card(self, race_id: str) -> RaceCard | None: ...

    def odds(self, race_id: str) -> object: ...

    def track(self, on: date, venue: str) -> object: ...


def collect_meeting(
    on: date,
    venue: str,
    *,
    race_ids: list[str] | None = None,
    as_of: date | None = None,
    snapshot_path: str | None = None,
    post_d_path: str | None = None,
    source: MeetingSource,
    proof: EgressProof | None = None,
    fetch: Fetch | None = None,
    now: datetime | None = None,
    results_source: object | None = None,
) -> tuple[CollectionReport, int]:
    """項目は出馬表、馬、オッズ、馬場、調教。終了コードは JRA のゲートだけを見る。"""
    clock = now or datetime.now().astimezone()
    knowledge = as_of or on
    warnings: list[str] = []
    reader = _open(snapshot_path)
    expected = None
    if reader is None or reader.schema_version != "2" or reader.meeting_days() is None:
        warnings.append(MEETING_CALENDAR_UNAVAILABLE)
    else:
        expected = reader.meeting_days()
    status = datalab_status(
        snapshot_path,
        on_date=on,
        expected_meeting_dates=expected,
        post_d_path=post_d_path,
    )
    ids = list(race_ids) if race_ids is not None else _race_ids(source, on, venue)
    post = None
    going_store = None
    exit_code = 0
    races: list[CollectedRace] = []
    sources: list[str] = []
    skipped: list[str] = []
    try:
        if reader is not None:
            post = PostDStore(post_d_path)
            going_store = ProgenyGoingStore()
        for race_id in ids:
            race, code, race_sources, skip = _one_race(
                race_id,
                on=knowledge,
                venue=venue,
                reader=reader,
                post=post,
                going_store=going_store,
                status=status,
                source=source,
                proof=proof,
                fetch=fetch,
                now=clock,
                snapshot_path=snapshot_path,
                post_d_path=post_d_path,
                results_source=results_source,
            )
            races.append(race)
            exit_code = _merge_exit(exit_code, code)
            for item in race_sources:
                if item not in sources:
                    sources.append(item)
            if skip:
                skipped.append(race_id)
    finally:
        if going_store is not None:
            going_store.close()
        if post is not None:
            post.close()
        if reader is not None:
            reader.close()
    if any(_egress_denied(item.reason) for race in races for item in race.items):
        warnings.append("未接続のため未取得")
    for race in races:
        going = next((item for item in race.items if item.name == "sire_going"), None)
        if going is not None and going.status != "ok" and going.reason:
            if going.reason not in warnings:
                warnings.append(going.reason)
    report = CollectionReport(
        datalab_status=status,
        freshness=DataFreshness(
            workouts_slop_as_of=status.workouts_slop_as_of,
            workouts_wood_as_of=status.workouts_wood_as_of,
            entries_as_of=status.entries_as_of,
            results_as_of=status.results_as_of,
        ),
        sources=sources,
        skip_reason=skipped,
        warnings=warnings,
        races=races,
    )
    return report, exit_code


def _one_race(
    race_id: str,
    *,
    on: date,
    venue: str,
    reader,
    post: PostDStore | None,
    going_store: ProgenyGoingStore | None,
    status: DatalabStatus,
    source: MeetingSource,
    proof: EgressProof | None,
    fetch: Fetch | None,
    now: datetime,
    snapshot_path: str | None = None,
    post_d_path: str | None = None,
    results_source: object | None = None,
) -> tuple[CollectedRace, int, list[str], bool]:
    del status
    items: list[ItemStatus] = []
    exit_code = 0
    seen: list[str] = []
    card, card_code = _call(source.card, race_id, "entries", "jra")
    if isinstance(card, ItemStatus):
        items.append(card)
        exit_code = _merge_exit(exit_code, card_code)
        card = None
    else:
        items.append(ItemStatus(name="entries", status="ok", source="jra"))
        seen.append("jra")
    horses, horse_item, horse_code = _horses(card, reader, post, on)
    items.append(horse_item)
    exit_code = _merge_exit(exit_code, horse_code)
    if horse_item.source:
        seen.append(horse_item.source)
    going_item = _sire_going(horses, reader, post, going_store, on)
    items.append(going_item)
    if going_item.source and going_item.source not in seen:
        seen.append(going_item.source)
    odds_item, odds_code = _value_item(source.odds, race_id, "odds", "jra")
    items.append(odds_item)
    exit_code = _merge_exit(exit_code, odds_code)
    if odds_item.status == "ok":
        seen.append("jra")
    track_item, track_code = _value_item(lambda day: source.track(day, venue), on, "track", "jra")
    items.append(track_item)
    exit_code = _merge_exit(exit_code, track_code)
    if track_item.status == "ok":
        seen.append("jra")
    training_item, trained = _training(
        card,
        horses,
        reader=reader,
        on=on,
        proof=proof,
        fetch=fetch,
        now=now,
        race_id=race_id,
    )
    items.append(training_item)
    if training_item.source and training_item.source not in seen:
        seen.append(training_item.source)
    for horse, training in trained:
        matched = next((item for item in horses if item.horse_id == horse), None)
        if matched is not None and matched.basic is not None:
            matched.basic = matched.basic.model_copy(update={"training": training})
        if matched is not None:
            matched.training = training
    result_item, settled, result_source, results_as_of, result_code = _results(
        race_id,
        on=on,
        snapshot_path=snapshot_path,
        post_d_path=post_d_path,
        results_source=results_source,
        now=now,
    )
    items.append(result_item)
    exit_code = _merge_exit(exit_code, result_code)
    if result_item.source and result_item.source not in seen:
        seen.append(result_item.source)
    skip = odds_item.status != "ok"
    return (
        CollectedRace(
            race_id=race_id,
            items=items,
            horses=horses,
            settled=settled,
            results_as_of=results_as_of,
            result_source=result_source,
        ),
        exit_code,
        seen,
        skip,
    )


def _results(
    race_id: str,
    *,
    on: date,
    snapshot_path: str | None,
    post_d_path: str | None,
    results_source: object | None,
    now: datetime,
) -> tuple[ItemStatus, object, str | None, date | None, int]:
    """確定結果。境界日以前は HTTP 0。スナップショットが無くても他項目は止めない。"""
    try:
        outcome = lookup_settled_race(
            race_id,
            snapshot_path=snapshot_path,
            post_d_path=post_d_path,
            as_of=on,
            official=results_source,  # type: ignore[arg-type]
            fetch_missing=results_source is not None,
            now=now,
        )
    except GATE_EXCEPTIONS as exc:
        item, code = _from_gate("results", exc, "jra")
        return item, None, None, None, code
    except Exception as exc:
        raise_if_gate(exc)
        return (
            ItemStatus(name="results", status="missing", reason=str(exc), source=None),
            None,
            None,
            None,
            0,
        )
    if outcome.result is not None and outcome.result.results:
        status = "partial" if outcome.source == "datalab" and not outcome.result.payouts else "ok"
        return (
            ItemStatus(
                name="results",
                status=status,
                reason=outcome.result.warning,
                source=outcome.source,
            ),
            outcome.result,
            outcome.source,
            outcome.results_as_of,
            0,
        )
    status = "datalab_unavailable" if outcome.reason == "datalab_unavailable" else "missing"
    if outcome.reason == "as_of lookahead blocked":
        status = "missing"
    return (
        ItemStatus(name="results", status=status, reason=outcome.reason, source=outcome.source),
        outcome.result,
        outcome.source,
        outcome.results_as_of,
        0,
    )


def _horses(card: RaceCard | None, reader, post, on: date):
    if reader is None or post is None:
        return (
            [],
            ItemStatus(
                name="horses", status="datalab_unavailable", reason="not_found", source="datalab"
            ),
            0,
        )
    if card is None or not card.entries:
        return (
            [],
            ItemStatus(name="horses", status="missing", reason="no_card", source="datalab"),
            0,
        )
    try:
        repo = HorseRepository(reader, post)
        bias = card.race.track_bias or horse_track_bias()
        horses: list[CollectedHorse] = []
        for entry in card.entries:
            ketto = normalize_registration(entry.horse_id)
            if ketto is None or not entry.horse_name:
                continue
            basic = repo.assemble_basic(entry, before=on, bias=bias, training=None)
            horses.append(CollectedHorse(horse_id=ketto, horse_name=entry.horse_name, basic=basic))
        return horses, ItemStatus(name="horses", status="ok", source="datalab"), 0
    except GATE_EXCEPTIONS as exc:
        item, code = _from_gate("horses", exc, "datalab")
        return [], item, code


def _sire_going(horses, reader, post, going_store, on: date) -> ItemStatus:
    """父・母父の産駒道悪。スナップショットと蓄積だけを見る。公式ページは開かない。"""
    bundle = assemble_progeny_going(
        reader=reader,
        post=post,
        knowledge=on,
        horse_ids=[horse.horse_id for horse in horses],
        store=going_store,
    )
    for horse in horses:
        piece = bundle.by_horse.get(horse.horse_id)
        if piece is None:
            horse.progeny_going_warning = bundle.warning
            continue
        horse.sire_going = piece.sire_going
        horse.damsire_going = piece.damsire_going
        horse.progeny_going_warning = piece.warning or bundle.warning
    return ItemStatus(
        name="sire_going",
        status=bundle.status,
        reason=bundle.reason,
        source=bundle.source,
    )


def _training(card, horses, *, reader, on, proof, fetch, now, race_id):
    decision = workout_coverage(on, reader)
    try:
        fetched = _fetch_training(
            decision.state,
            race_id=race_id,
            card=card,
            proof=proof,
            fetch=fetch,
            now=now,
        )
    except GATE_EXCEPTIONS as exc:
        fetched = TrainingFetch(
            "cap" if isinstance(exc, CapExceeded) else "stopped",
            gate_reason(exc),
        )
    trained: list[tuple[str, object]] = []
    any_db = False
    for horse in horses:
        rows = []
        if fetched is not None:
            rows = fetched.by_horse.get(horse.horse_name, [])
        net_status = _net_status(decision.state, fetched)
        try:
            training = assemble_horse_training(
                target_date=on,
                reader=reader,
                ketto=horse.horse_id,
                netkeiba_workouts=rows,
                netkeiba_status=net_status,
            )
        except GATE_EXCEPTIONS as exc:
            item = _from_gate("workouts", exc, "netkeiba")[0]
            return item, []
        trained.append((horse.horse_id, training))
        if training.source and training.source.startswith("datalab"):
            any_db = True
    item = _workout_item(decision.state, fetched, any_db)
    return item, trained


def _fetch_training(state: str, *, race_id: str, card: RaceCard | None, proof, fetch, now):
    if state == "covered" or fetch is None:
        return None
    kai = card.race.round_number if card is not None else None
    day_number = card.race.day_number if card is not None else None
    race_date = card.race.race_date if card is not None else None
    return fetch_oikiri(
        race_id,
        kai=kai,
        day_number=day_number,
        race_date=race_date,
        proof=proof,
        fetch=fetch,
        now=now,
    )


def _workout_item(state: str, fetched: TrainingFetch | None, any_db: bool) -> ItemStatus:
    if state == "covered":
        return ItemStatus(name="workouts", status="ok", source="datalab")
    if state == "unavailable" and (fetched is None or fetched.status != "ok"):
        return ItemStatus(
            name="workouts",
            status="datalab_unavailable",
            reason=None if fetched is None else fetched.reason,
            source="datalab",
        )
    if fetched is not None and fetched.reason == "egress_not_allowed":
        return ItemStatus(
            name="workouts",
            status="partial" if any_db else "not_collected",
            reason="egress_not_allowed",
            source="datalab" if any_db else None,
        )
    if fetched is not None and fetched.status == "ok":
        source = "datalab+netkeiba" if any_db else "netkeiba"
        status = "partial" if any_db else "ok"
        return ItemStatus(name="workouts", status=status, source=source)
    if fetched is not None and fetched.status in {"stopped", "login_required", "cap"}:
        return ItemStatus(
            name="workouts",
            status="partial" if any_db else "missing",
            reason=fetched.reason,
            source="datalab" if any_db else "netkeiba",
        )
    if any_db:
        return ItemStatus(
            name="workouts",
            status="partial",
            reason=None if fetched is None else fetched.reason,
            source="datalab",
        )
    return ItemStatus(
        name="workouts",
        status="not_collected",
        reason=None if fetched is None else fetched.reason,
    )


def _net_status(state: str, fetched: TrainingFetch | None) -> str:
    if state == "covered":
        return "not_needed"
    if fetched is None:
        return "not_collected"
    if fetched.status == "ok":
        return "ok"
    if fetched.status == "stopped":
        return "stopped"
    if fetched.status == "cap":
        return "cap"
    return "not_collected"


def _value_item(method, argument, name: str, source: str) -> tuple[ItemStatus, int]:
    try:
        method(argument)
    except GATE_EXCEPTIONS as exc:
        return _from_gate(name, exc, source)
    except Exception as exc:
        raise_if_gate(exc)
        return ItemStatus(name=name, status="missing", reason=str(exc), source=source), 0
    return ItemStatus(name=name, status="ok", source=source), 0


def _call(method, argument, name: str, source: str):
    try:
        return method(argument), 0
    except GATE_EXCEPTIONS as exc:
        return _from_gate(name, exc, source)


def _from_gate(name: str, exc: BaseException, source: str) -> tuple[ItemStatus, int]:
    reason = gate_reason(exc)
    if isinstance(exc, HostCooldown):
        return ItemStatus(name=name, status="cooldown", reason=reason, source=source), 3
    if isinstance(exc, CapExceeded):
        return ItemStatus(name=name, status="cap", reason=reason, source=source), 1
    return ItemStatus(name=name, status="missing", reason=reason, source=source), 1


def _merge_exit(current: int, new: int) -> int:
    if current == 1 or new == 1:
        return 1
    if current == 3 or new == 3:
        return 3
    return 0


def _egress_denied(reason: str | None) -> bool:
    return reason in {
        "asn_not_allowed",
        "asn_not_in_rdap",
        "country",
        "egress_not_allowed",
        "rdap_malformed",
        "rdap_unreachable",
        "trace_malformed",
        "trace_unreachable",
        "warp_egress",
    }


def _open(path: str | None):
    try:
        return open_snapshot(path)
    except DatalabUnavailable:
        return None


def _race_ids(source: MeetingSource, on: date, venue: str) -> list[str]:
    try:
        return source.list_races(on, venue)
    except GATE_EXCEPTIONS:
        raise
    except Exception as exc:
        raise_if_gate(exc)
        return []
