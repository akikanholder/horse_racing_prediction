"""Horse data models.

``Horse.performances`` は netkeiba の馬成績ページにある過去走。
今走の確定結果ではない。近走の能力評価にだけ使う。
"""

from datetime import date, datetime

from pydantic import BaseModel, Field, model_validator

from backend.models.race import TRACK_BIAS_UNAVAILABLE, TrackBias, horse_track_bias
from backend.models.running_style import RunningStyle, derive_running_style
from backend.models.training import Training, training_not_loaded

PEDIGREE_SOURCE_PROFILE = "profile"
PEDIGREE_SOURCE_PED = "netkeiba_ped"
PEDIGREE_SOURCE_BOTH = "profile+netkeiba_ped"
PEDIGREE_FETCH_FAILED = "pedigree fetch failed"
PEDIGREE_FORBIDDEN = "pedigree returned 403"
PEDIGREE_LOGIN = "pedigree requires login"
PEDIGREE_TABLE_NOT_FOUND = "pedigree table not found"
PEDIGREE_TABLE_MALFORMED = "pedigree table malformed"
PEDIGREE_ABSENT = "pedigree not on profile or ped page"
PEDIGREE_INCOMPLETE = "pedigree incomplete"


class HorsePerformance(BaseModel):
    """A single past-race performance from the horse result page.

    セルが無い、``**``、``取``、``計不`` のときは数値を作らず null。
    """

    race_date: date = Field(..., description="レース日")
    race_id: str | None = Field(None, description="レースID")
    race_name: str = Field(..., description="レース名")
    venue: str = Field(..., description="開催場所")
    distance: int | None = Field(None, description="距離")
    track_type: str | None = Field(None, description="コース種別 (芝/ダート/障害)")
    track_condition: str | None = Field(None, description="馬場状態")
    weather: str | None = Field(None, description="天候")
    entry_count: int | None = Field(None, description="出走頭数")
    horse_number: int | None = Field(None, description="馬番")
    rank: int | None = Field(None, description="着順")
    odds: float | None = Field(None, description="単勝オッズ")
    popularity: int | None = Field(None, description="人気")
    jockey_name: str | None = Field(None, description="騎手名")
    weight: float | None = Field(None, description="斤量")
    horse_weight: int | None = Field(None, description="馬体重")
    horse_weight_diff: int | None = Field(None, description="馬体重増減")
    finish_time: str | None = Field(None, description="タイム")
    margin: str | None = Field(None, description="着差")
    passing_order: str | None = Field(None, description="通過順位")
    last_3f: float | None = Field(None, description="上がり3F")
    prize_money: float | None = Field(None, description="賞金 (万円)")
    source: str | None = Field(
        None,
        description="この1走の出所。datalab（スナップショット）/ post_d（蓄積した accessS）/ jra_card（出馬表の馬柱）",
    )


class PedigreeHorse(BaseModel):
    """One ancestor taken from a netkeiba link. Missing sides are null, not guessed."""

    name: str | None = Field(None, description="馬名。ページに無いときは null")
    horse_id: str | None = Field(None, description="netkeiba の馬ID。リンクが無いときは null")
    breeding_no: str | None = Field(
        None,
        description="繁殖登録番号。競走馬の10桁登録番号とは別の番号体系",
    )


class PedigreeAncestor(BaseModel):
    """``ketto1`` から ``ketto14`` の1枠。"""

    slot: int = Field(..., description="1〜14。ketto1 が 1", ge=1, le=14)
    breeding_no: str | None = Field(None, description="繁殖登録番号")
    name: str | None = Field(None, description="馬名")


class HorseStat(BaseModel):
    """馬別成績の1行。距離帯・馬場などは ``key`` に入れる。"""

    scope: str = Field(
        ...,
        description="career / venue_surface / surface_distance / going / direction",
    )
    key: str = Field(..., description="all、中山|芝、芝|1601-1800、芝|重、芝|右")
    n1: int | None = Field(None, description="1着")
    n2: int | None = Field(None, description="2着")
    n3: int | None = Field(None, description="3着")
    n_out: int | None = Field(None, description="着外")
    starts: int | None = Field(None, description="出走数。取消・除外は含めない")
    source: str | None = Field(
        None,
        description="datalab_se_ra / datalab_master / post_d。増分を足した行は +post_d",
    )
    as_of: date | None = Field(None, description="この数字の最終日")


class Pedigree(BaseModel):
    """父・母・母父。

    プロフィール表に無いときは ``/horse/ped/{horse_id}/`` の ``blood_table``。
    レース名や兄弟馬のリンクからは埋めない。母父が表に無いときは ``damsire`` だけ null。
    """

    sire: PedigreeHorse | None = Field(None, description="父")
    dam: PedigreeHorse | None = Field(None, description="母")
    damsire: PedigreeHorse | None = Field(None, description="母父")
    ancestors: list[PedigreeAncestor] = Field(
        default_factory=list,
        description="slot 1〜14 の祖先。スナップショットの ketto1〜14。無いときは空",
    )
    source: str | None = Field(
        None,
        description=(
            "profile / netkeiba_ped / profile+netkeiba_ped / datalab_snapshot / jra_html。"
            "取れないときは null"
        ),
    )
    warning: str | None = Field(
        None,
        description=(
            "父と母が揃わない理由。"
            "pedigree fetch failed / pedigree returned 403 / pedigree requires login / "
            "pedigree table not found / pedigree table malformed / "
            "pedigree not on profile or ped page / pedigree incomplete"
        ),
    )


def absent_pedigree() -> Pedigree:
    return Pedigree(warning=PEDIGREE_ABSENT)


class Horse(BaseModel):
    """競走馬情報。

    performances は ``/horse/result/{horse_id}/`` の過去走であり、
    今走のレース結果ではない。近走の能力評価にだけ使う。
    """

    horse_id: str = Field(..., description="馬ID")
    horse_name: str = Field(..., description="馬名")
    english_name: str | None = Field(None, description="英名")
    sex: str = Field(..., description="性別 (牡/牝/セ)")
    birth_date: date | None = Field(None, description="生年月日")
    birth_year: int | None = Field(None, description="生年")
    coat_color: str | None = Field(None, description="毛色")
    sire_name: str | None = Field(None, description="父名")
    sire_id: str | None = Field(None, description="父ID")
    dam_name: str | None = Field(None, description="母名")
    dam_id: str | None = Field(None, description="母ID")
    damsire_name: str | None = Field(None, description="母父名")
    damsire_id: str | None = Field(None, description="母父ID")
    breeder_name: str | None = Field(None, description="生産者")
    breeder_location: str | None = Field(None, description="産地")
    owner_name: str | None = Field(None, description="馬主名")
    trainer_name: str | None = Field(None, description="調教師名")
    trainer_id: str | None = Field(None, description="調教師ID")
    training_center: str | None = Field(None, description="所属 (美浦/栗東)")
    total_races: int | None = Field(None, description="総出走数")
    total_wins: int | None = Field(None, description="勝利数")
    total_earnings: int | None = Field(None, description="総獲得賞金 (万円)")
    performances: list[HorsePerformance] = Field(
        default_factory=list,
        description="過去成績。ログイン無しで見える近走。今走の確定結果ではない",
    )
    runs_fetched: int = Field(
        0,
        description="返した近走の数。performances の長さ。失敗時は 0",
    )
    login_required_for_more: bool | None = Field(
        None,
        description=(
            "ページが、返した走より先はログインが必要と示しているとき true。"
            "全成績でログイン不要と示しているとき false。どちらとも読めなければ null"
        ),
    )
    source: str | None = Field(
        None,
        description=(
            "近走を得た方法。netkeiba_html / netkeiba_js / headless。"
            "混ざるときは netkeiba_html+netkeiba_js。1走も無いときは null"
        ),
    )
    fetched_at: datetime = Field(..., description="取得日時")
    pedigree: Pedigree | None = Field(
        None,
        description="父・母・母父。プロフィールに無いときは血統表。無い祖先は null",
    )
    running_style: RunningStyle | None = Field(
        None,
        description="近走の通過順から集計した脚質。成績を検証したあと必ず入る",
    )
    track_bias: TrackBias = Field(
        default_factory=horse_track_bias,
        description=(
            "当日のトラックバイアス。馬ペイロードには開催日が無いので"
            "競馬場・芝ダート・距離・馬場も null。"
            f"warning は {TRACK_BIAS_UNAVAILABLE}"
        ),
    )
    training: Training | None = Field(
        None,
        description=(
            "調教。speedkeiba の今週の重賞記事、競馬ブックの調教ページ、"
            "ログインできたときの調教履歴。ページに無い時計は null。"
            "オッズ・人気・レース名からは作らない"
        ),
    )
    warning: str | None = Field(
        None,
        description=(
            "近走が取れない、または要求した走数に公開分が足りない理由。"
            "horse result fetch failed / horse result table not found / "
            "horse result table malformed / no performances on horse result page / "
            "horse result returned 403 / horse result requires login / "
            "horse result blocked by captcha / "
            "fewer than N recent runs available without login / "
            "headless browser is not installed"
        ),
    )
    runs_source: str | None = Field(
        None,
        description=(
            "近走をどの出所で組んだか。"
            "datalab / datalab+post_d / datalab+post_d+card / datalab+card / "
            "post_d / post_d+card / card"
        ),
    )
    data_as_of: date | None = Field(
        None,
        description="スナップショットの確定結果の最終日（results_as_of）。スナップショットが無いときは null",
    )
    stats: list[HorseStat] = Field(default_factory=list, description="馬別成績。長形式")
    gap_codes: list[str] = Field(
        default_factory=list,
        description=(
            "accessU が必要になる理由。"
            "horse_not_in_snapshot / last_run_not_accumulated / debut_profile_missing"
        ),
    )

    @model_validator(mode="after")
    def _fill_derived(self) -> "Horse":
        if self.pedigree is None:
            self.pedigree = absent_pedigree()
        if self.training is None:
            self.training = training_not_loaded()
        if "runs_fetched" not in self.model_fields_set:
            self.runs_fetched = len(self.performances)
        self.running_style = derive_running_style(self.performances)
        return self


class HorseBasicInfo(BaseModel):
    """Basic horse information for race cards."""

    horse_id: str = Field(..., description="馬ID")
    horse_name: str = Field(..., description="馬名")
    sex: str = Field(..., description="性別")
    age: int = Field(..., description="馬齢")
    sire_name: str | None = Field(None, description="父名")
    dam_name: str | None = Field(None, description="母名")
    trainer_name: str | None = Field(None, description="調教師名")
    training_center: str | None = Field(None, description="所属")
    recent_performances: list[HorsePerformance] = Field(
        default_factory=list,
        description="近走成績。ログイン無しで見える過去走であり、当該レースの確定結果ではない",
    )
    runs_fetched: int = Field(0, description="返した近走の数。失敗時は 0")
    login_required_for_more: bool | None = Field(
        None,
        description=(
            "成績ページが、返した走より先はログインが必要と示しているとき true。"
            "示していなければ false。不明なら null"
        ),
    )
    source: str | None = Field(
        None,
        description="近走を得た方法。netkeiba_html / netkeiba_js / headless。無ければ null",
    )
    fetched_at: datetime | None = Field(None, description="近走を得た時刻。失敗時は null")
    warning: str | None = Field(
        None,
        description=(
            "近走が取れない、または要求した走数に公開分が足りない理由。出走馬一覧の要求は 5 走"
        ),
    )
    pedigree: Pedigree | None = Field(
        None,
        description="父・母・母父。出走馬一覧では /horse/ped/ だけを見る",
    )
    running_style: RunningStyle | None = Field(
        None,
        description="recent_performances の通過順から集計した脚質。この一覧は近走最大5走",
    )
    track_bias: TrackBias = Field(
        default_factory=horse_track_bias,
        description=(
            "このレースの馬場条件と、accessD / JRA 馬場情報にラベルがあるときの当日バイアス。"
            "ラベルが無いときは null と warning"
        ),
    )
    training: Training | None = Field(
        None,
        description=(
            "このレースの調教。競馬ブックの調教ページ、ログイン時の調教履歴、"
            "無ければ speedkeiba の重賞記事。どれにも無ければ null と warning"
        ),
    )
    runs_source: str | None = Field(
        None,
        description=(
            "近走をどの出所で組んだか。"
            "datalab / datalab+post_d / datalab+post_d+card / datalab+card / "
            "post_d / post_d+card / card"
        ),
    )
    data_as_of: date | None = Field(
        None,
        description="スナップショットの確定結果の最終日。スナップショットが無いときは null",
    )
    stats: list[HorseStat] = Field(default_factory=list, description="馬別成績。長形式")
    gap_codes: list[str] = Field(
        default_factory=list,
        description=(
            "accessU が必要になる理由。"
            "horse_not_in_snapshot / last_run_not_accumulated / debut_profile_missing"
        ),
    )

    @model_validator(mode="after")
    def _fill_derived(self) -> "HorseBasicInfo":
        if self.pedigree is None:
            self.pedigree = absent_pedigree()
        if self.training is None:
            self.training = training_not_loaded()
        if "runs_fetched" not in self.model_fields_set:
            self.runs_fetched = len(self.recent_performances)
        self.running_style = derive_running_style(self.recent_performances)
        return self
