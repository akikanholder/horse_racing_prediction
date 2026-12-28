"""収集の項目ステータス。CSV はここには出さない。確定結果は境界日で取得元を分ける。"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field

from backend.datalab.status import DatalabStatus
from backend.models.horse import HorseBasicInfo
from backend.models.progeny_going import ProgenyGoingStat
from backend.models.race import SettledRaceResult
from backend.models.training import Training


class ItemStatus(BaseModel):
    """1 項目。``reason`` は ``jra_cooldown: ...`` や ``egress_not_allowed``。"""

    name: str
    status: str = Field(
        ...,
        description=(
            "ok / missing / not_collected / cooldown / cap / "
            "datalab_gap / datalab_unavailable / partial"
        ),
    )
    reason: str | None = None
    source: str | None = None


class CollectedHorse(BaseModel):
    """出走馬 1 頭。出馬表に無い馬は作らない。"""

    horse_id: str
    horse_name: str
    basic: HorseBasicInfo | None = None
    training: Training | None = None
    sire_going: list[ProgenyGoingStat] = Field(
        default_factory=list,
        description="父産駒の道悪成績。繁殖登録番号キー。取れないときは空",
    )
    damsire_going: list[ProgenyGoingStat] = Field(
        default_factory=list,
        description="母父産駒の道悪成績。繁殖登録番号キー。取れないときは空",
    )
    progeny_going_warning: str | None = Field(
        None,
        description="産駒道悪が欠ける理由。sire_going_empty / sire_going_lookahead / sire_no_missing / datalab_unavailable",
    )


class CollectedRace(BaseModel):
    race_id: str
    items: list[ItemStatus] = Field(default_factory=list)
    horses: list[CollectedHorse] = Field(default_factory=list)
    settled: SettledRaceResult | None = Field(
        None, description="確定結果。境界日以前はスナップショット。以後は蓄積か公式"
    )
    results_as_of: date | None = Field(
        None, description="このレースの確定結果を切ったスナップショットの最終日"
    )
    result_source: str | None = Field(
        None, description="datalab / post_d / jra_accessS。取れないときは null"
    )


class DataFreshness(BaseModel):
    """書き出した DB の最終日。コードに日付は固定しない。それより後だけを外から補う。"""

    workouts_slop_as_of: date | None = Field(None, description="坂路の最終調教日。後は netkeiba")
    workouts_wood_as_of: date | None = Field(None, description="ウッドの最終調教日。後は netkeiba")
    entries_as_of: date | None = Field(
        None, description="出走（出馬表段階を含む）の最終日。後は JRA公式"
    )
    results_as_of: date | None = Field(
        None, description="確定結果（data_kubun=7）の最終日。後は JRA公式"
    )


class CollectionReport(BaseModel):
    """日付 × 競馬場の収集。``skip_reason`` はオッズが取れず予想を見送るレース。"""

    datalab_status: DatalabStatus
    freshness: DataFreshness = Field(
        default_factory=DataFreshness,
        description="調教・出走・確定結果の最終日。DB は不定期に更新される",
    )
    sources: list[str] = Field(default_factory=list)
    skip_reason: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    races: list[CollectedRace] = Field(default_factory=list)
