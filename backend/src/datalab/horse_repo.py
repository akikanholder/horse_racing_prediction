"""スナップショット、蓄積、出馬表の馬柱から馬情報を組む。

対象日より前の走だけを使う。同じ日の別レースも入れない。
"""

from __future__ import annotations

from datetime import date, datetime

from backend.datalab.codes import disposition_for_abnormal, pedigree_roles
from backend.datalab.convert import passing_order
from backend.datalab.ids import normalize_registration
from backend.datalab.post_d import PostDStore
from backend.datalab.snapshot import DatalabReader
from backend.datalab.snapshot_schema import INCREMENT_SCOPES, distance_band
from backend.models.horse import (
    Horse,
    HorseBasicInfo,
    HorsePerformance,
    HorseStat,
    Pedigree,
    PedigreeAncestor,
    PedigreeHorse,
)
from backend.models.race import CardPastStart, Race, RaceEntry, TrackBias
from backend.models.training import Training
from backend.scrapers.race_ids import VENUE_BY_NAME, VENUE_CODES, jra_race_id
from backend.scrapers.runner_status import join_warnings
from backend.utils.date_utils import tokyo_now

HORSE_MISSING = "datalab_horse_missing"
STATS_INCREMENT_PARTIAL = "stats_increment_partial"
DEBUT = "debut"
GAP_NOT_IN_SNAPSHOT = "horse_not_in_snapshot"
GAP_LAST_RUN = "last_run_not_accumulated"
GAP_DEBUT = "debut_profile_missing"
_RUN_LIMIT = 20


def canonical_venue(name: object, code: object) -> str:
    """場名を ``VENUE_CODES`` の名称に揃える。"""
    if isinstance(code, str) and code in VENUE_CODES:
        return VENUE_CODES[code]
    if isinstance(name, str) and name in VENUE_BY_NAME:
        return name
    if isinstance(name, str) and name.strip():
        return name.strip()
    return ""


def fewer_than_20(count: int) -> str:
    return f"fewer than 20 runs ({count})"


def _yen_to_man(prize_yen: object) -> float | None:
    if prize_yen is None:
        return None
    return int(prize_yen) / 10000


def _performance_from_row(row: dict[str, object], source: str) -> HorsePerformance | None:
    raced = row.get("race_date")
    venue = canonical_venue(row.get("venue"), row.get("venue_code"))
    if not isinstance(raced, date) or not venue:
        return None
    order = passing_order(
        row.get("corner1"), row.get("corner2"), row.get("corner3"), row.get("corner4")
    )
    race_no = row.get("race_no")
    venue_code = row.get("venue_code")
    race_id = None
    if isinstance(venue_code, str) and isinstance(race_no, int):
        race_id = jra_race_id(raced, venue_code, race_no)
    return HorsePerformance(
        race_date=raced,
        race_id=race_id,
        race_name=str(row.get("race_name") or ""),
        venue=venue,
        distance=row.get("distance") if isinstance(row.get("distance"), int) else None,
        track_type=row.get("track_type") if isinstance(row.get("track_type"), str) else None,
        track_condition=row.get("going") if isinstance(row.get("going"), str) else None,
        weather=row.get("weather") if isinstance(row.get("weather"), str) else None,
        entry_count=row.get("field_size") if isinstance(row.get("field_size"), int) else None,
        horse_number=row.get("umaban") if isinstance(row.get("umaban"), int) else None,
        rank=row.get("finish_order") if isinstance(row.get("finish_order"), int) else None,
        odds=row.get("win_odds") if isinstance(row.get("win_odds"), (int, float)) else None,
        popularity=row.get("popularity") if isinstance(row.get("popularity"), int) else None,
        jockey_name=row.get("jockey") if isinstance(row.get("jockey"), str) else None,
        weight=row.get("weight_carried")
        if isinstance(row.get("weight_carried"), (int, float))
        else None,
        horse_weight=row.get("body_weight") if isinstance(row.get("body_weight"), int) else None,
        horse_weight_diff=(
            row.get("body_weight_diff") if isinstance(row.get("body_weight_diff"), int) else None
        ),
        finish_time=row.get("finish_time") if isinstance(row.get("finish_time"), str) else None,
        margin=row.get("margin") if isinstance(row.get("margin"), str) else None,
        passing_order=order,
        last_3f=row.get("last_3f") if isinstance(row.get("last_3f"), (int, float)) else None,
        prize_money=_yen_to_man(row.get("prize_yen")),
        source=source,
    )


def _performance_from_card(start: CardPastStart) -> HorsePerformance | None:
    if start.race_date is None or not start.venue:
        return None
    venue = canonical_venue(start.venue, None)
    if not venue:
        return None
    return HorsePerformance(
        race_date=start.race_date,
        race_name=start.race_name or "",
        venue=venue,
        distance=start.distance,
        track_type=start.track_type,
        track_condition=start.track_condition,
        entry_count=start.entry_count,
        horse_number=start.horse_number,
        rank=start.rank,
        popularity=start.popularity,
        jockey_name=start.jockey_name,
        weight=start.weight,
        horse_weight=start.horse_weight,
        finish_time=start.finish_time,
        margin=start.margin,
        passing_order=start.passing_order,
        last_3f=start.last_3f,
        source="jra_card",
    )


def _runs_source(perfs: list[HorsePerformance]) -> str | None:
    order = (("datalab", "datalab"), ("post_d", "post_d"), ("jra_card", "card"))
    parts = [token for origin, token in order if any(item.source == origin for item in perfs)]
    if not parts:
        return None
    return "+".join(parts)


def merge_runs(
    snapshot_runs: list[dict[str, object]],
    post_runs: list[dict[str, object]],
    card_starts: list[CardPastStart],
    *,
    before: date,
) -> list[HorsePerformance]:
    """新しい順に最大 20 走。馬柱は、結合済みの最新日より後だけ足す。"""
    chosen: list[HorsePerformance] = []
    seen: set[tuple[date, str]] = set()

    def add(perf: HorsePerformance | None) -> None:
        if perf is None or not perf.race_date < before:
            return
        key = (perf.race_date, perf.venue)
        if key in seen:
            return
        seen.add(key)
        chosen.append(perf)

    for row in snapshot_runs:
        add(_performance_from_row(row, "datalab"))
    for row in post_runs:
        add(_performance_from_row(row, "post_d"))
    latest = max((item.race_date for item in chosen), default=None)
    for start in card_starts:
        perf = _performance_from_card(start)
        if perf is None or not perf.race_date < before:
            continue
        if latest is not None and perf.race_date <= latest:
            continue
        add(perf)
    chosen.sort(key=lambda item: (item.race_date, item.venue), reverse=True)
    return chosen[:_RUN_LIMIT]


def _pedigree_from_snapshot(
    horse: dict[str, object],
    ancestors: list[dict[str, object]],
) -> Pedigree:
    roles = pedigree_roles()
    by_slot = {int(row["slot"]): row for row in ancestors if isinstance(row.get("slot"), int)}
    members: dict[str, PedigreeHorse | None] = {"sire": None, "dam": None, "damsire": None}
    role_to_field = {"sire": "sire", "dam": "dam", "dam_sire": "damsire"}
    column = {
        "sire": ("sire_no", "sire_name"),
        "dam": ("dam_no", "dam_name"),
        "dam_sire": ("damsire_no", "damsire_name"),
    }
    for slot, role in roles.items():
        field = role_to_field.get(role)
        if field is None:
            continue
        row = by_slot.get(slot)
        number_key, name_key = column[role]
        breeding = horse.get(number_key)
        name = horse.get(name_key)
        if row is not None:
            breeding = row.get("breeding_no") or breeding
            name = row.get("name") or name
        if breeding or name:
            members[field] = PedigreeHorse(
                name=str(name) if name else None,
                breeding_no=str(breeding) if breeding else None,
            )
    listed = [
        PedigreeAncestor(
            slot=int(row["slot"]),
            breeding_no=str(row["breeding_no"]) if row.get("breeding_no") else None,
            name=str(row["name"]) if row.get("name") else None,
        )
        for row in ancestors
        if isinstance(row.get("slot"), int) and 1 <= int(row["slot"]) <= 14
    ]
    listed.sort(key=lambda item: item.slot)
    warning = None
    if members["sire"] is None or members["dam"] is None:
        warning = "pedigree not on the race card"
    return Pedigree(
        sire=members["sire"],
        dam=members["dam"],
        damsire=members["damsire"],
        ancestors=listed,
        source="datalab_snapshot",
        warning=warning if members["sire"] is None or members["dam"] is None else None,
    )


def _pedigree_from_card(entry: RaceEntry | None) -> Pedigree:
    if entry is None:
        return Pedigree(warning="pedigree not on the race card")
    sire = PedigreeHorse(name=entry.sire_name) if entry.sire_name else None
    dam = PedigreeHorse(name=entry.dam_name) if entry.dam_name else None
    damsire = PedigreeHorse(name=entry.damsire_name) if entry.damsire_name else None
    return Pedigree(
        sire=sire,
        dam=dam,
        damsire=damsire,
        source="jra_html" if sire or dam else None,
        warning=None if sire and dam else "pedigree not on the race card",
    )


def _stats_from_rows(rows: list[dict[str, object]]) -> list[HorseStat]:
    stats: list[HorseStat] = []
    for row in rows:
        as_of = row.get("as_of")
        stats.append(
            HorseStat(
                scope=str(row.get("scope") or ""),
                key=str(row.get("key") or ""),
                n1=row.get("n1") if isinstance(row.get("n1"), int) else None,
                n2=row.get("n2") if isinstance(row.get("n2"), int) else None,
                n3=row.get("n3") if isinstance(row.get("n3"), int) else None,
                n_out=row.get("n_out") if isinstance(row.get("n_out"), int) else None,
                starts=row.get("starts") if isinstance(row.get("starts"), int) else None,
                source=row.get("source") if isinstance(row.get("source"), str) else None,
                as_of=as_of if isinstance(as_of, date) else None,
            )
        )
    return stats


def _bump(stat: HorseStat, disposition: str, finish_order: int | None) -> None:
    stat.starts = (stat.starts or 0) + 1
    if disposition == "unplaced" or finish_order not in {1, 2, 3}:
        stat.n_out = (stat.n_out or 0) + 1
    elif finish_order == 1:
        stat.n1 = (stat.n1 or 0) + 1
    elif finish_order == 2:
        stat.n2 = (stat.n2 or 0) + 1
    else:
        stat.n3 = (stat.n3 or 0) + 1
    if not stat.source:
        stat.source = "post_d"
    elif not str(stat.source).endswith("post_d"):
        stat.source = f"{stat.source}+post_d"


def apply_stat_increment(
    stats: list[HorseStat],
    post_runs: list[dict[str, object]],
) -> tuple[list[HorseStat], str | None]:
    """蓄積した走を 4 scope に足す。``direction`` は足さない。"""
    if not post_runs:
        return stats, None
    latest = max(row["race_date"] for row in post_runs if isinstance(row.get("race_date"), date))
    touched: set[tuple[str, str]] = set()
    for row in post_runs:
        finish = row.get("finish_order") if isinstance(row.get("finish_order"), int) else None
        disposition = disposition_for_abnormal(row.get("abnormal"), finish)
        if disposition is None or disposition == "skip":
            continue
        surface = row.get("track_type") if isinstance(row.get("track_type"), str) else None
        venue = canonical_venue(row.get("venue"), row.get("venue_code"))
        going = row.get("going") if isinstance(row.get("going"), str) else None
        band = distance_band(row.get("distance") if isinstance(row.get("distance"), int) else None)
        keys: list[tuple[str, str]] = [("career", "all")]
        if venue and surface:
            keys.append(("venue_surface", f"{venue}|{surface}"))
        if surface and band:
            keys.append(("surface_distance", f"{surface}|{band}"))
        if surface and going:
            keys.append(("going", f"{surface}|{going}"))
        for scope, key in keys:
            if scope not in INCREMENT_SCOPES:
                continue
            matches = [item for item in stats if item.scope == scope and item.key == key]
            if not matches:
                created = HorseStat(scope=scope, key=key, source="post_d", as_of=latest)
                _bump(created, disposition, finish)
                created.as_of = latest if isinstance(latest, date) else None
                stats.append(created)
                touched.add((scope, key))
                continue
            for item in matches:
                _bump(item, disposition, finish)
                if isinstance(latest, date):
                    item.as_of = latest
                touched.add((scope, key))
    return stats, STATS_INCREMENT_PARTIAL if touched or post_runs else None


def _gap_codes(
    *,
    in_snapshot: bool,
    card_starts: list[CardPastStart],
    post_runs: list[dict[str, object]],
    before: date,
    db_as_of: date,
) -> list[str]:
    gaps: list[str] = []
    if not in_snapshot:
        gaps.append(GAP_NOT_IN_SNAPSHOT)
    card_dates = [
        start.race_date
        for start in card_starts
        if start.race_date is not None and start.race_date < before
    ]
    if card_dates:
        latest_card = max(card_dates)
        post_dates = {row.get("race_date") for row in post_runs}
        if latest_card > db_as_of and latest_card not in post_dates:
            gaps.append(GAP_LAST_RUN)
    card_used = [
        start
        for start in card_starts
        if start.race_date is not None and start.venue and start.race_date < before
    ]
    if not in_snapshot and not card_used and not post_runs:
        gaps.append(GAP_DEBUT)
    return gaps


def _run_warning(
    perfs: list[HorsePerformance], *, in_snapshot: bool, gaps: list[str]
) -> str | None:
    if not perfs:
        if in_snapshot and GAP_DEBUT not in gaps:
            return DEBUT
        return None
    if len(perfs) < _RUN_LIMIT:
        return fewer_than_20(len(perfs))
    return None


def _horse_identity(
    horse: dict[str, object] | None, entry: RaceEntry | None, ketto: str
) -> tuple[str, str]:
    name = ""
    sex = "不明"
    if horse is not None:
        if isinstance(horse.get("name"), str) and horse["name"]:
            name = str(horse["name"])
        if isinstance(horse.get("sex"), str) and horse["sex"]:
            sex = str(horse["sex"])
    if entry is not None:
        if not name:
            name = entry.horse_name
        if sex == "不明" and entry.sex:
            sex = entry.sex
    if not name:
        name = "不明"
    return name, sex


class HorseRepository:
    """1 回開いたスナップショットと蓄積から、馬を組む。"""

    def __init__(self, reader: DatalabReader, post: PostDStore):
        self.reader = reader
        self.post = post

    def assemble_horse(
        self,
        horse_id: str,
        *,
        before: date,
        entry: RaceEntry | None = None,
        fetched_at: datetime | None = None,
    ) -> Horse:
        ketto = normalize_registration(horse_id) or horse_id
        built = self._build([ketto], before=before, entries={ketto: entry} if entry else {})
        piece = built[ketto]
        name, sex = _horse_identity(piece["horse"], entry, ketto)
        horse_row = piece["horse"] or {}
        birth = horse_row.get("birth_date") if isinstance(horse_row, dict) else None
        prize = horse_row.get("career_prize_yen") if isinstance(horse_row, dict) else None
        return Horse(
            horse_id=ketto,
            horse_name=name,
            sex=sex,
            birth_date=birth if isinstance(birth, date) else None,
            coat_color=horse_row.get("coat_color")
            if isinstance(horse_row.get("coat_color"), str)
            else None,
            sire_name=_text(horse_row.get("sire_name")) or (entry.sire_name if entry else None),
            dam_name=_text(horse_row.get("dam_name")) or (entry.dam_name if entry else None),
            damsire_name=_text(horse_row.get("damsire_name"))
            or (entry.damsire_name if entry else None),
            owner_name=_text(horse_row.get("owner_name")),
            trainer_name=_text(horse_row.get("trainer_name"))
            or (entry.trainer_name if entry else None),
            training_center=_text(horse_row.get("tozai")),
            total_races=horse_row.get("career_starts")
            if isinstance(horse_row.get("career_starts"), int)
            else None,
            total_wins=horse_row.get("career_1")
            if isinstance(horse_row.get("career_1"), int)
            else None,
            total_earnings=int(prize) // 10000 if isinstance(prize, int) else None,
            performances=piece["perfs"],
            fetched_at=fetched_at or tokyo_now(),
            pedigree=piece["pedigree"],
            warning=piece["warning"],
            runs_source=piece["runs_source"],
            data_as_of=self.reader.db_as_of,
            stats=piece["stats"],
            gap_codes=piece["gaps"],
        )

    def assemble_basic(
        self,
        entry: RaceEntry,
        *,
        before: date,
        bias: TrackBias,
        training: Training | None,
        fetched_at: datetime | None = None,
    ) -> HorseBasicInfo:
        ketto = normalize_registration(entry.horse_id) or (entry.horse_id or "")
        built = self._build([ketto], before=before, entries={ketto: entry})
        piece = built[ketto]
        name, sex = _horse_identity(piece["horse"], entry, ketto)
        return HorseBasicInfo(
            horse_id=ketto,
            horse_name=name,
            sex=sex,
            age=entry.age or 0,
            sire_name=entry.sire_name or _text((piece["horse"] or {}).get("sire_name")),
            dam_name=entry.dam_name or _text((piece["horse"] or {}).get("dam_name")),
            trainer_name=entry.trainer_name or _text((piece["horse"] or {}).get("trainer_name")),
            training_center=_text((piece["horse"] or {}).get("tozai")),
            recent_performances=piece["perfs"],
            fetched_at=fetched_at or entry.fetched_at,
            warning=piece["warning"],
            pedigree=piece["pedigree"],
            track_bias=bias,
            training=training,
            runs_source=piece["runs_source"],
            data_as_of=self.reader.db_as_of,
            stats=piece["stats"],
            gap_codes=piece["gaps"],
        )

    def assemble_race(
        self,
        race: Race,
        entries: list[RaceEntry],
        *,
        training_by_name: dict[str, Training],
        bias: TrackBias,
    ) -> list[HorseBasicInfo]:
        """出馬表の馬をまとめて読む。スナップショットは開き直さない。"""
        pairs: list[tuple[str, RaceEntry]] = []
        for entry in entries:
            if not entry.horse_id:
                continue
            ketto = normalize_registration(entry.horse_id)
            if ketto is None:
                continue
            pairs.append((ketto, entry))
        built = self._build(
            [ketto for ketto, _entry in pairs],
            before=race.race_date,
            entries=dict(pairs),
        )
        horses: list[HorseBasicInfo] = []
        for ketto, entry in pairs:
            piece = built[ketto]
            name, sex = _horse_identity(piece["horse"], entry, ketto)
            horses.append(
                HorseBasicInfo(
                    horse_id=ketto,
                    horse_name=name,
                    sex=sex,
                    age=entry.age or 0,
                    sire_name=entry.sire_name or _text((piece["horse"] or {}).get("sire_name")),
                    dam_name=entry.dam_name or _text((piece["horse"] or {}).get("dam_name")),
                    trainer_name=entry.trainer_name
                    or _text((piece["horse"] or {}).get("trainer_name")),
                    training_center=_text((piece["horse"] or {}).get("tozai")),
                    recent_performances=piece["perfs"],
                    fetched_at=entry.fetched_at,
                    warning=piece["warning"],
                    pedigree=piece["pedigree"],
                    track_bias=bias,
                    training=training_by_name.get(entry.horse_name),
                    runs_source=piece["runs_source"],
                    data_as_of=self.reader.db_as_of,
                    stats=piece["stats"],
                    gap_codes=piece["gaps"],
                )
            )
        return horses

    def _build(
        self,
        kettos: list[str],
        *,
        before: date,
        entries: dict[str, RaceEntry | None],
    ) -> dict[str, dict[str, object]]:
        horses = self.reader.horses(kettos)
        ancestors = self.reader.ancestors(kettos)
        raw_stats = self.reader.stats(kettos)
        snapshot_runs = self.reader.runs(kettos, before=before)
        post_runs = self.post.runs_for_many(kettos, after=self.reader.db_as_of, before=before)
        out: dict[str, dict[str, object]] = {}
        for ketto in kettos:
            entry = entries.get(ketto)
            in_snapshot = ketto in horses
            card_starts = list(entry.past_starts) if entry is not None else []
            perfs = merge_runs(
                snapshot_runs.get(ketto, []),
                post_runs.get(ketto, []),
                card_starts,
                before=before,
            )
            gaps = _gap_codes(
                in_snapshot=in_snapshot,
                card_starts=card_starts,
                post_runs=post_runs.get(ketto, []),
                before=before,
                db_as_of=self.reader.db_as_of,
            )
            stats = _stats_from_rows(raw_stats.get(ketto, []))
            stats, partial = apply_stat_increment(stats, post_runs.get(ketto, []))
            notes = []
            if not in_snapshot:
                notes.append(HORSE_MISSING)
            run_note = _run_warning(perfs, in_snapshot=in_snapshot, gaps=gaps)
            if run_note:
                notes.append(run_note)
            if partial:
                notes.append(partial)
            if in_snapshot:
                pedigree = _pedigree_from_snapshot(horses[ketto], ancestors.get(ketto, []))
            else:
                pedigree = _pedigree_from_card(entry)
            out[ketto] = {
                "horse": horses.get(ketto),
                "perfs": perfs,
                "stats": stats,
                "gaps": gaps,
                "warning": join_warnings(*notes),
                "runs_source": _runs_source(perfs),
                "pedigree": pedigree,
            }
        return out


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None
