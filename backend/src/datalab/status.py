"""スナップショットと蓄積の状態。差が開いていること自体は異常にしない。"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from backend.datalab.post_d import PostDStore, default_post_d_path
from backend.datalab.provisional import unconfirmed_ids
from backend.datalab.snapshot import DatalabUnavailable, open_snapshot


class DatalabStatus(BaseModel):
    """``datalab status`` が返す。実 DB は開かない。"""

    status: str = Field(..., description="ok / unavailable / schema_mismatch / unreadable")
    reason: str | None = Field(None, description="unavailable のとき not_found")
    db_as_of: date | None = Field(None, description="確定結果の最終日。results_as_of と同じ")
    results_as_of: date | None = Field(
        None, description="確定結果（data_kubun=7）の最終日。書き出した DB から読む"
    )
    entries_as_of: date | None = Field(
        None, description="出走（出馬表段階を含む）の最終日。書き出した DB から読む"
    )
    snapshot_created_at: datetime | None = Field(
        None, description="スナップショットの作成時刻（JST）"
    )
    accumulated_through: date | None = Field(None, description="蓄積した確定結果の最新日")
    gap_dates: list[date] | None = Field(
        None,
        description=(
            "expected_meeting_dates を渡したときだけ。"
            "確定日より後、対象日より前で、蓄積に確定結果が無い開催日"
        ),
    )
    days_behind: int | None = Field(
        None,
        description="対象日 − 確定日。差が開いていても status は ok のまま",
    )
    provisional_unconfirmed: list[str] = Field(
        default_factory=list,
        description="confirmed が False の仮置き ID",
    )
    etl_mode: str | None = None
    etl_current_dataspec: str | None = None
    etl_started_at: str | None = None
    etl_message: str | None = None
    workouts_slop_as_of: date | None = Field(
        None, description="坂路の最終調教日。書き出した DB から読む。v1 は null"
    )
    workouts_wood_as_of: date | None = Field(
        None, description="ウッドの最終調教日。書き出した DB から読む。v1 は null"
    )
    workouts_through: date | None = Field(
        None, description="坂路とウッドの早い方。片方が無ければ null"
    )
    detail: str | None = Field(None, description="schema_mismatch / unreadable の補足")


def datalab_status(
    snapshot_path: str | None = None,
    *,
    on_date: date | None = None,
    expected_meeting_dates: list[date] | None = None,
    post_d_path: str | None = None,
) -> DatalabStatus:
    """スナップショットを読み、蓄積の最新日と仮置きの未確定 ID を付ける。"""
    accumulated = _accumulated_through(post_d_path)
    meetings = _meeting_dates(post_d_path)
    pending = unconfirmed_ids()
    try:
        reader = open_snapshot(snapshot_path)
    except DatalabUnavailable as exc:
        status = "unavailable" if exc.reason == "not_found" else exc.reason
        return DatalabStatus(
            status=status,
            reason=exc.reason if exc.reason == "not_found" else None,
            accumulated_through=accumulated,
            gap_dates=_gap_dates(None, on_date, expected_meeting_dates, meetings),
            provisional_unconfirmed=pending,
            detail=exc.detail or None,
        )
    try:
        meta = reader.meta
        days = None
        if on_date is not None:
            days = (on_date - reader.db_as_of).days
        slop_as_of, wood_as_of = reader.workouts_as_of()
        through = min(slop_as_of, wood_as_of) if slop_as_of and wood_as_of else None
        return DatalabStatus(
            status="ok",
            db_as_of=reader.db_as_of,
            results_as_of=reader.results_as_of,
            entries_as_of=reader.entries_as_of,
            snapshot_created_at=reader.created_at,
            accumulated_through=accumulated,
            gap_dates=_gap_dates(reader.db_as_of, on_date, expected_meeting_dates, meetings),
            days_behind=days,
            provisional_unconfirmed=pending,
            etl_mode=meta.get("etl_mode") or None,
            etl_current_dataspec=meta.get("etl_current_dataspec") or None,
            etl_started_at=meta.get("etl_started_at") or None,
            etl_message=meta.get("etl_message") or None,
            workouts_slop_as_of=slop_as_of,
            workouts_wood_as_of=wood_as_of,
            workouts_through=through,
        )
    finally:
        reader.close()


def _existing_store(post_d_path: str | None) -> PostDStore | None:
    """状態表示では、まだ無い蓄積ファイルを作らない。"""
    location = Path(post_d_path) if post_d_path else default_post_d_path()
    if not location.is_file():
        return None
    try:
        return PostDStore(location)
    except OSError:
        return None


def _accumulated_through(post_d_path: str | None) -> date | None:
    store = _existing_store(post_d_path)
    if store is None:
        return None
    try:
        return store.accumulated_through()
    finally:
        store.close()


def _meeting_dates(post_d_path: str | None) -> set[date]:
    store = _existing_store(post_d_path)
    if store is None:
        return set()
    try:
        return store.meeting_dates()
    finally:
        store.close()


def _gap_dates(
    db_as_of: date | None,
    on_date: date | None,
    expected: list[date] | None,
    meetings: set[date],
) -> list[date] | None:
    if expected is None:
        return None
    if db_as_of is None or on_date is None:
        return []
    return sorted(day for day in expected if db_as_of < day < on_date and day not in meetings)
