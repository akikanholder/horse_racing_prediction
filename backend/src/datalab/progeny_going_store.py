"""産駒の道悪成績をローカルに保存し、スナップショットと蓄積から読む。

スナップショットの ``sire_going`` が底。``results_as_of`` より後の確定結果だけを足す。
対象日以降の走は混ぜない。JRA 公式へは取りに行かない。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from backend.datalab.codes import disposition_for_abnormal
from backend.datalab.post_d import PostDStore
from backend.datalab.progeny_going import (
    FLAT_SURFACES,
    ROLES,
    SCOPE_NOTE,
    SCOPE_NOTE_INCREMENT,
    SOFT_GOINGS,
    SOURCE_ALL_PROGENY,
    SOURCE_WITH_INCREMENT,
    SireGoingRow,
    breeding_no,
    row_from_mapping,
    snapshot_base_is_safe,
)
from backend.datalab.snapshot import DatalabReader
from backend.models.progeny_going import ProgenyGoingStat
from backend.utils.host_policy import state_dir

SIRE_GOING_EMPTY = "sire_going_empty"
SIRE_GOING_LOOKAHEAD = "sire_going_lookahead"
SIRE_NO_MISSING = "sire_no_missing"


def default_progeny_going_path() -> Path:
    """``state_dir()/datalab/progeny_going.sqlite``。"""
    return state_dir() / "datalab" / "progeny_going.sqlite"


@dataclass
class HorseGoing:
    """出走馬1頭の父・母父の産駒道悪。"""

    sire_going: list[ProgenyGoingStat] = field(default_factory=list)
    damsire_going: list[ProgenyGoingStat] = field(default_factory=list)
    warning: str | None = None


@dataclass
class ProgenyGoingBundle:
    """収集1回分。``status`` は ok / missing / datalab_unavailable / partial。"""

    status: str
    reason: str | None
    source: str | None
    warning: str | None
    by_horse: dict[str, HorseGoing]
    rows: list[SireGoingRow]


class ProgenyGoingStore:
    """ローカルの ``sire_going`` 保存。スナップショット本体は書き換えない。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_progeny_going_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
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
                scope_note TEXT,
                PRIMARY KEY (sire_no, role, surface, going)
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ProgenyGoingStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def save(self, rows: list[SireGoingRow], *, as_of: date | None, source: str | None) -> None:
        """集計結果を置き換えて保存する。"""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM sire_going")
            self._conn.executemany(
                "INSERT INTO sire_going ("
                "sire_no, role, surface, going, n1, n2, n3, n_out, starts, horses, "
                "as_of, source, scope_note"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        row.sire_no,
                        row.role,
                        row.surface,
                        row.going,
                        row.n1,
                        row.n2,
                        row.n3,
                        row.n_out,
                        row.starts,
                        row.horses,
                        None if row.as_of is None else row.as_of.isoformat(),
                        row.source,
                        row.scope_note,
                    )
                    for row in rows
                ],
            )
            self._put_meta("as_of", "" if as_of is None else as_of.isoformat())
            self._put_meta("source", source or "")
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def load(self) -> list[SireGoingRow]:
        rows: list[SireGoingRow] = []
        for raw in self._conn.execute("SELECT * FROM sire_going"):
            item = row_from_mapping({column: raw[column] for column in raw.keys()})
            if item is not None:
                rows.append(item)
        rows.sort(key=lambda item: item.key())
        return rows

    def _put_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def load_snapshot_sire_going(reader: DatalabReader) -> list[SireGoingRow]:
    """スナップショットの ``sire_going``。空なら空リスト。"""
    rows: list[SireGoingRow] = []
    for raw in reader.sire_going_rows():
        item = row_from_mapping(raw)
        if item is None:
            continue
        if item.as_of is None:
            item.as_of = reader.results_as_of
        item.source = SOURCE_ALL_PROGENY
        item.scope_note = item.scope_note or SCOPE_NOTE
        rows.append(item)
    return rows


def apply_official_increment(
    rows: list[SireGoingRow],
    *,
    reader: DatalabReader,
    post: PostDStore,
    knowledge: date,
) -> tuple[list[SireGoingRow], bool]:
    """``results_as_of`` より後、``knowledge`` より前の蓄積確定結果を足す。"""
    increment_runs = post.runs_between(after=reader.results_as_of, before=knowledge)
    if not increment_runs:
        return rows, False
    horses = reader.all_horses()
    prior = _prior_soft_starts(reader, knowledge=knowledge)
    by_key = {row.key(): _copy_row(row) for row in rows}
    latest = reader.results_as_of
    touched = False
    for run in increment_runs:
        raced = run.get("race_date")
        if not isinstance(raced, date) or not (reader.results_as_of < raced < knowledge):
            continue
        ketto = str(run.get("ketto_toroku_bango") or "")
        horse = horses.get(ketto)
        if horse is None:
            continue
        surface = run.get("track_type") if isinstance(run.get("track_type"), str) else None
        going = run.get("going") if isinstance(run.get("going"), str) else None
        if surface not in FLAT_SURFACES or going not in SOFT_GOINGS:
            continue
        finish = run.get("finish_order") if isinstance(run.get("finish_order"), int) else None
        disposition = disposition_for_abnormal(run.get("abnormal"), finish)
        if disposition is None or disposition == "skip":
            continue
        counted = _counted_from_disposition(disposition, finish)
        if counted is None:
            continue
        for role, column in (("sire", "sire_no"), ("damsire", "damsire_no")):
            sire_no = breeding_no(horse.get(column))
            if sire_no is None:
                continue
            key = (sire_no, role, surface, going)
            item = by_key.get(key)
            if item is None:
                item = SireGoingRow(
                    sire_no=sire_no,
                    role=role,
                    surface=surface,
                    going=going,
                    as_of=reader.results_as_of,
                    source=SOURCE_ALL_PROGENY,
                    scope_note=SCOPE_NOTE,
                )
                by_key[key] = item
            _bump(item, counted)
            already = ketto in prior.get(key, set()) or ketto in item.horse_ids
            if not already and _can_count_new_horse(reader, ketto):
                item.horses += 1
            item.horse_ids.add(ketto)
            touched = True
        if raced > latest:
            latest = raced
    if not touched:
        return rows, False
    out = []
    for item in by_key.values():
        item.source = SOURCE_WITH_INCREMENT
        item.scope_note = SCOPE_NOTE_INCREMENT
        item.as_of = latest
        out.append(item)
    out.sort(key=lambda item: item.key())
    return out, True


def assemble_progeny_going(
    *,
    reader: DatalabReader | None,
    post: PostDStore | None,
    knowledge: date,
    horse_ids: list[str],
    store: ProgenyGoingStore | None = None,
) -> ProgenyGoingBundle:
    """収集用。追加 HTTP はしない。空や先読みになる底は欠損として返す。"""
    empty = {horse_id: HorseGoing() for horse_id in horse_ids}
    if reader is None or post is None:
        return ProgenyGoingBundle(
            "datalab_unavailable",
            "not_found",
            "datalab",
            "datalab_unavailable",
            empty,
            [],
        )
    if not snapshot_base_is_safe(reader.results_as_of, knowledge):
        return ProgenyGoingBundle(
            "missing",
            SIRE_GOING_LOOKAHEAD,
            "datalab",
            SIRE_GOING_LOOKAHEAD,
            empty,
            [],
        )
    base = load_snapshot_sire_going(reader)
    if not base:
        return ProgenyGoingBundle(
            "missing",
            SIRE_GOING_EMPTY,
            "datalab",
            SIRE_GOING_EMPTY,
            empty,
            [],
        )
    rows, incremented = apply_official_increment(
        base, reader=reader, post=post, knowledge=knowledge
    )
    source = SOURCE_WITH_INCREMENT if incremented else SOURCE_ALL_PROGENY
    if store is not None:
        latest = max(
            (row.as_of for row in rows if row.as_of is not None), default=reader.results_as_of
        )
        store.save(rows, as_of=latest, source=source)
    indexed = {(row.sire_no, row.role): [] for row in rows}
    for row in rows:
        indexed.setdefault((row.sire_no, row.role), []).append(_to_stat(row))
    snapshot_horses = reader.horses(horse_ids)
    by_horse: dict[str, HorseGoing] = {}
    missing_keys = False
    found_any = False
    for horse_id in horse_ids:
        horse = snapshot_horses.get(horse_id)
        piece = HorseGoing()
        if horse is None:
            piece.warning = SIRE_NO_MISSING
            missing_keys = True
            by_horse[horse_id] = piece
            continue
        sire_no = breeding_no(horse.get("sire_no"))
        damsire_no = breeding_no(horse.get("damsire_no"))
        if sire_no is None and damsire_no is None:
            piece.warning = SIRE_NO_MISSING
            missing_keys = True
        if sire_no is not None:
            piece.sire_going = list(indexed.get((sire_no, "sire"), []))
            if piece.sire_going:
                found_any = True
        if damsire_no is not None:
            piece.damsire_going = list(indexed.get((damsire_no, "damsire"), []))
            if piece.damsire_going:
                found_any = True
        by_horse[horse_id] = piece
    status = "ok"
    reason = None
    warning = None
    if missing_keys and found_any:
        status = "partial"
        reason = SIRE_NO_MISSING
        warning = SIRE_NO_MISSING
    elif missing_keys and not found_any:
        status = "missing"
        reason = SIRE_NO_MISSING
        warning = SIRE_NO_MISSING
    return ProgenyGoingBundle(status, reason, source, warning, by_horse, rows)


def _to_stat(row: SireGoingRow) -> ProgenyGoingStat:
    return ProgenyGoingStat(
        sire_no=row.sire_no,
        role=row.role,
        surface=row.surface,
        going=row.going,
        n1=row.n1,
        n2=row.n2,
        n3=row.n3,
        n_out=row.n_out,
        starts=row.starts,
        horses=row.horses,
        as_of=row.as_of,
        source=row.source,
        scope_note=row.scope_note,
    )


def _copy_row(row: SireGoingRow) -> SireGoingRow:
    return SireGoingRow(
        sire_no=row.sire_no,
        role=row.role,
        surface=row.surface,
        going=row.going,
        n1=row.n1,
        n2=row.n2,
        n3=row.n3,
        n_out=row.n_out,
        starts=row.starts,
        horses=row.horses,
        as_of=row.as_of,
        source=row.source,
        scope_note=row.scope_note,
        horse_ids=set(row.horse_ids),
    )


def _bump(item: SireGoingRow, counted: str) -> None:
    item.starts += 1
    if counted == "1":
        item.n1 += 1
    elif counted == "2":
        item.n2 += 1
    elif counted == "3":
        item.n3 += 1
    else:
        item.n_out += 1


def _can_count_new_horse(reader: DatalabReader, ketto: str) -> bool:
    """近走が20走で切れている馬は、底に同じ区分の走が隠れていないと言い切れない。"""
    horse = reader.horses([ketto]).get(ketto)
    if horse is None:
        return False
    starts = horse.get("career_starts")
    visible = reader.confirmed_runs(
        [ketto],
        before=reader.results_as_of + timedelta(days=1),
        on_or_before=reader.results_as_of,
    ).get(ketto, [])
    if isinstance(starts, int) and starts <= len(visible):
        return True
    return len(visible) < 20


def _counted_from_disposition(disposition: str, finish: int | None) -> str | None:
    if disposition == "unplaced":
        return "out"
    if finish == 1:
        return "1"
    if finish == 2:
        return "2"
    if finish == 3:
        return "3"
    if finish is None:
        return None
    return "out"


def _prior_soft_starts(
    reader: DatalabReader,
    *,
    knowledge: date,
) -> dict[tuple[str, str, str, str], set[str]]:
    """底の期間に、その区分で既に数えた産駒。頭数の二重加算を避ける。"""
    horses = reader.all_horses()
    kettos = list(horses)
    prior: dict[tuple[str, str, str, str], set[str]] = {}
    snapshot_runs = reader.confirmed_runs(
        kettos, before=knowledge, on_or_before=reader.results_as_of
    )
    for ketto, runs in snapshot_runs.items():
        horse = horses.get(ketto)
        if horse is None:
            continue
        for run in runs:
            _remember_prior(prior, horse, ketto, run)
    return prior


def _remember_prior(
    prior: dict[tuple[str, str, str, str], set[str]],
    horse: dict[str, object],
    ketto: str,
    run: dict[str, object],
) -> None:
    surface = run.get("track_type") if isinstance(run.get("track_type"), str) else None
    going = run.get("going") if isinstance(run.get("going"), str) else None
    if surface not in FLAT_SURFACES or going not in SOFT_GOINGS:
        return
    finish = run.get("finish_order") if isinstance(run.get("finish_order"), int) else None
    disposition = disposition_for_abnormal(run.get("abnormal"), finish)
    if disposition is None or disposition == "skip":
        return
    for role, column in (("sire", "sire_no"), ("damsire", "damsire_no")):
        sire_no = breeding_no(horse.get(column))
        if sire_no is None or role not in ROLES:
            continue
        prior.setdefault((sire_no, role, surface, going), set()).add(ketto)
