"""Main entry point for the horse racing prediction backend."""

import logging
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import AfterValidator

from backend.models.course import Course, CourseCondition, WeeklyVenueSchedule
from backend.models.export import DailyRaceCsvExport
from backend.models.historical import HistoricalBatch, HistoricalExport
from backend.models.horse import Horse, HorseBasicInfo
from backend.models.odds import FinalRaceOdds, RaceOdds
from backend.models.race import Race, RaceCard, RaceSchedule, SettledRaceResult
from backend.models.race_trends import Going, RaceTrendReport
from backend.models.track import TrackInfo
from backend.scrapers.track_freshness import parse_race_day, require_finite_seconds
from backend.services.csv_export_service import CsvExportService, NoRacesFoundError
from backend.services.prediction_report import (
    diff_editions,
    export_backtest,
    parse_edition,
    parse_race_id,
    roi_summary,
)
from backend.services.prediction_store import (
    DuplicateRecordError,
    PredictionStore,
    PredictionValidationError,
    parse_meeting_date,
    resolve_predictions_dir,
)
from backend.services.race_service import RaceService
from backend.services.track_info_service import TrackInfoService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

race_service: RaceService | None = None
track_info_service: TrackInfoService | None = None


def _retry_seconds(value: float) -> float:
    return require_finite_seconds(value, "retry_interval")


def _max_wait_seconds(value: float) -> float:
    return require_finite_seconds(value, "max_wait")


RetrySeconds = Annotated[float, AfterValidator(_retry_seconds)]
MaxWaitSeconds = Annotated[float, AfterValidator(_max_wait_seconds)]


def _mode_arg(fetch_mode: str) -> dict[str, str]:
    """Pass fetch_mode only when it is not the HTTP default.

    Existing tests replace service methods with fakes that do not take the new
    argument. The default request keeps that call shape.
    """
    if fetch_mode == "html":
        return {}
    return {"fetch_mode": fetch_mode}


JraFetchMode = Annotated[
    Literal["html", "headless", "auto"],
    Query(
        description=(
            "JRA公式の取得。html（既定）/ headless / auto。"
            "ブラウザが無い headless は HTTP に戻り警告する。"
            "403・ログイン・captcha は HTTP に戻さない"
        )
    ),
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global race_service, track_info_service
    race_service = RaceService()
    track_info_service = TrackInfoService()
    logger.info("Race service initialized")
    logger.info("Track info service initialized")
    yield
    if race_service:
        race_service.close()
    if track_info_service:
        track_info_service.close()
    logger.info("Services closed")


app = FastAPI(
    title="競馬予測 API",
    description="JRA競馬のレース情報、競走馬情報、コース情報を提供するAPI",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/", tags=["General"])
async def root():
    """API root endpoint."""
    return {
        "message": "競馬予測 API",
        "version": "1.0.0",
        "endpoints": {
            "races": "/api/races",
            "race_detail": "/api/races/{race_id}",
            "race_card": "/api/races/{race_id}/card",
            "race_result": "/api/races/{race_id}/result",
            "race_history": "/api/races/{race_id}/history",
            "race_history_dates": "/api/races/history?date=YYYY-MM-DD",
            "race_history_export": "/api/races/history/export?date=YYYY-MM-DD&format=jsonl",
            "race_trends": "/api/races/trends?date=YYYY-MM-DD",
            "race_odds": (
                "/api/races/{race_id}/odds?bet_types=win,wide,umaren,sanrenpuku&prefer=live"
            ),
            "final_odds": ("/api/races/{race_id}/final-odds?bet_types=wide,umaren,sanrenpuku"),
            "horses": "/api/horses/{horse_id}",
            "courses": "/api/courses",
            "course_detail": "/api/courses/{venue}",
            "venues": "/api/venues",
            "tracks": "/api/tracks",
            "race_csv_export": "/api/races/export?date=YYYY-MM-DD",
            "predictions": "/api/predictions?date=YYYYMMDD",
            "predictions_settle": "/api/predictions/settle?date=YYYYMMDD",
            "predictions_export": "/api/predictions/export?from=YYYYMMDD&to=YYYYMMDD",
            "predictions_diff": "/api/predictions/diff?date=YYYYMMDD",
            "predictions_roi": "/api/predictions/roi?from=YYYYMMDD&to=YYYYMMDD",
        },
    }


@app.get("/api/races", response_model=RaceSchedule, tags=["Races"])
async def get_weekly_races(fetch_mode: JraFetchMode = "html"):
    """今週のレース情報を取得する。

    JRAとnetkeibaから今週のレーススケジュールを取得します。

    Returns:
        RaceSchedule: 今週のレース一覧
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        schedule = race_service.get_weekly_races(**_mode_arg(fetch_mode))
        return schedule
    except Exception as e:
        logger.error(f"Failed to get weekly races: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _history_output_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "csv_output" / "historical"


@app.get("/api/races/history", response_model=HistoricalBatch, tags=["Races"])
async def get_race_history_span(
    on_date: Annotated[
        date | None, Query(alias="date", description="その日だけ YYYY-MM-DD")
    ] = None,
    date_from: Annotated[
        date | None, Query(description="開始日。2025年より前は取りにいかない")
    ] = None,
    date_to: Annotated[date | None, Query(description="終了日。含む")] = None,
    venue: Annotated[
        list[str] | None,
        Query(description="競馬場。繰り返す。優先は東京、京都、中山、阪神"),
    ] = None,
    flat_only: Annotated[bool, Query(description="障害を除く。既定は true")] = True,
    priority_venues: Annotated[bool, Query(description="東京・京都・中山・阪神だけ")] = False,
    resume_from: Annotated[
        str | None,
        Query(description="このレースIDから再開する。それより前はキャッシュだけ"),
    ] = None,
    fetch_mode: JraFetchMode = "html",
):
    """2025年以降の平地レースを、日付または日付範囲で返す。

    1レースずつ、間隔を空けて取る。ページはローカルにキャッシュする。
    確定オッズは、ページが確定オッズと出すかレース後のページのときだけ。
    発売中のオッズは確定にしない。欠測は null と warning。
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    if on_date is None and date_from is None:
        raise HTTPException(status_code=400, detail="date or date_from is required")
    try:
        return race_service.get_historical_races(
            on_date=on_date,
            date_from=date_from,
            date_to=date_to,
            venues=venue,
            flat_only=flat_only,
            priority_venues=priority_venues,
            resume_from=resume_from,
            **_mode_arg(fetch_mode),
        )
    except Exception as e:
        logger.error(f"Failed to get historical races: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/races/history/export", response_model=HistoricalExport, tags=["Races"])
async def export_race_history(
    on_date: Annotated[date | None, Query(alias="date")] = None,
    date_from: Annotated[date | None, Query()] = None,
    date_to: Annotated[date | None, Query()] = None,
    venue: Annotated[list[str] | None, Query()] = None,
    flat_only: Annotated[bool, Query()] = True,
    priority_venues: Annotated[bool, Query()] = False,
    resume_from: Annotated[str | None, Query()] = None,
    export_format: Annotated[
        Literal["jsonl", "csv"],
        Query(alias="format", description="jsonl は1レース1行。csv は馬の行と芝・ダート別"),
    ] = "jsonl",
    fetch_mode: JraFetchMode = "html",
):
    """範囲内のレースを、面で校正できる JSONL または CSV に書く。

    範囲外のレースはファイルに入れない。
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    if on_date is None and date_from is None:
        raise HTTPException(status_code=400, detail="date or date_from is required")
    try:
        batch = race_service.get_historical_races(
            on_date=on_date,
            date_from=date_from,
            date_to=date_to,
            venues=venue,
            flat_only=flat_only,
            priority_venues=priority_venues,
            resume_from=resume_from,
            **_mode_arg(fetch_mode),
        )
        return race_service.export_historical_races(
            batch, str(_history_output_dir()), export_format
        )
    except Exception as e:
        logger.error(f"Failed to export historical races: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


def _meeting_day(value: str | None) -> date | None:
    """``YYYYMMDD`` or ``YYYY-MM-DD``. An unreadable string is 400."""
    if value is None or value == "":
        return None
    day, warning = parse_race_day(value.strip())
    if day is None or warning:
        raise HTTPException(status_code=400, detail="date was not YYYYMMDD or YYYY-MM-DD")
    return day


@app.get("/api/races/trends", response_model=RaceTrendReport, tags=["Races"])
async def get_race_trends(
    on_date: Annotated[
        str | None,
        Query(alias="date", description="その日だけ。YYYYMMDD または YYYY-MM-DD"),
    ] = None,
    date_from: Annotated[
        str | None,
        Query(description="開始日。含む。YYYYMMDD または YYYY-MM-DD"),
    ] = None,
    date_to: Annotated[
        str | None,
        Query(description="終了日。含む。YYYYMMDD または YYYY-MM-DD"),
    ] = None,
    venue: Annotated[list[str] | None, Query(description="競馬場。繰り返す")] = None,
    surface: Annotated[Literal["芝", "ダート"] | None, Query(description="芝またはダート")] = None,
    distance: Annotated[int | None, Query(ge=1, description="距離 (m)")] = None,
    race_class: Annotated[str | None, Query(alias="class", description="クラス")] = None,
    going: Annotated[Going | None, Query(description="良 / 稍重 / 重 / 不良")] = None,
    recent_meeting: Annotated[
        bool,
        Query(description="当日の確定レースと、同じ競馬場の前開催日だけ"),
    ] = False,
    as_of: Annotated[
        date | None, Query(description="recent meeting の当日。無ければ今日（Asia/Tokyo）")
    ] = None,
    today: Annotated[
        bool,
        Query(description="開催日は今日（Asia/Tokyo）の1日。ほかの日付と一緒には使えない"),
    ] = False,
    fetch_mode: JraFetchMode = "html",
):
    """人気、馬番、枠、脚質、騎手、父の勝率と回収。

    確定かつ complete のレースだけを数える。未確定は races_pending。
    欠測は null と warning。403 とログイン画面は再試行しない。
    未確定の result.html はキャッシュから返さない。
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    meeting_day = _meeting_day(on_date)
    start = _meeting_day(date_from)
    end = _meeting_day(date_to)
    if today and (meeting_day or start or end or recent_meeting or as_of):
        raise HTTPException(
            status_code=400,
            detail="today is the Asia/Tokyo meeting day and does not take another date",
        )
    if not today and not recent_meeting and meeting_day is None and start is None:
        raise HTTPException(status_code=400, detail="date or date_from is required")
    try:
        return race_service.get_race_trends(
            venues=venue,
            surface=surface,
            distance=distance,
            race_class=race_class,
            going=going,
            on_date=meeting_day,
            date_from=start,
            date_to=end,
            recent_meeting=recent_meeting,
            as_of=as_of,
            today=today,
            **_mode_arg(fetch_mode),
        )
    except Exception as e:
        logger.error(f"Failed to get race trends: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/races/{race_id}", response_model=Race, tags=["Races"])
async def get_race(race_id: str, fetch_mode: JraFetchMode = "html"):
    """特定のレース情報を取得する。

    Args:
        race_id: レースID

    Returns:
        Race: レース情報
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        race_card = race_service.get_race_card(race_id, **_mode_arg(fetch_mode))
        if not race_card:
            raise HTTPException(status_code=404, detail=f"Race {race_id} not found")
        return race_card.race
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get race {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/races/{race_id}/card", response_model=RaceCard, tags=["Races"])
async def get_race_card(race_id: str, fetch_mode: JraFetchMode = "html"):
    """レースの出馬表を取得する。

    Args:
        race_id: レースID

    ``race.track_bias`` はページにある競馬場・芝/ダート・距離・馬場状態。
    内外とペースは accessD か JRA 馬場情報のラベルがあるときだけ。
    無いときは null と warning。

    Returns:
        RaceCard: 出馬表（レース情報と出走馬リスト）
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        race_card = race_service.get_race_card(race_id, **_mode_arg(fetch_mode))
        if not race_card:
            raise HTTPException(status_code=404, detail=f"Race card for {race_id} not found")
        return race_card
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get race card for {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/races/{race_id}/result", response_model=SettledRaceResult, tags=["Races"])
async def get_race_result(
    race_id: str,
    fetch_mode: JraFetchMode = "html",
    wait_complete: bool = False,
    retry_interval: RetrySeconds = 60,
    max_wait: MaxWaitSeconds = 600,
):
    """確定した1レースの着順と払戻を取得する。

    ``cli horse`` や ``/api/horses/{horse_id}`` の近走成績ではない。
    レース前の期待値の入力に混ぜない。
    未確定、取得失敗、表が読めないときは着順と払戻は空で ``warning`` が入る。
    払戻の金額は結果ページにあるものだけ。無い馬券種は作らない。

    Args:
        race_id: レースID

    Returns:
        SettledRaceResult: このレースの確定結果
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        extra: dict[str, object] = {}
        if wait_complete:
            extra = {
                "wait_complete": True,
                "retry_interval": retry_interval,
                "max_wait": max_wait,
            }
        return race_service.get_settled_race_result(race_id, **_mode_arg(fetch_mode), **extra)
    except Exception as e:
        logger.error(f"Failed to get race result for {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/races/{race_id}/history", response_model=HistoricalBatch, tags=["Races"])
async def get_race_history(
    race_id: str,
    venue: Annotated[list[str] | None, Query()] = None,
    flat_only: Annotated[bool, Query()] = True,
    priority_venues: Annotated[bool, Query()] = False,
    fetch_mode: JraFetchMode = "html",
):
    """1レースの確定着順、払戻、返還、確定オッズ。

    2025年より前や障害でもレコードは返す。``in_scope`` が false で warning が付く。
    確定オッズがページに無いときは ``final_odds`` は null。
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    try:
        return race_service.get_historical_races(
            race_id=race_id,
            venues=venue,
            flat_only=flat_only,
            priority_venues=priority_venues,
            **_mode_arg(fetch_mode),
        )
    except Exception as e:
        logger.error(f"Failed to get historical race {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/races/{race_id}/odds", response_model=RaceOdds, tags=["Races"])
async def get_race_odds(
    race_id: str,
    bet_types: Annotated[
        str,
        Query(
            description=(
                "カンマ区切り。win（単勝）、wide（ワイド）、umaren（馬連）、"
                "sanrenpuku（三連複）。"
                "応答の encoding は utf-8、race_phase は pre（レース前）か post（レース後）。"
                "prefer=live が unavailable でも yoso へは自動で切り替えない"
            )
        ),
    ] = "win",
    prefer: Annotated[
        Literal["live", "yoso"],
        Query(
            description=(
                "希望する種別。kind は書き換えない。"
                "live が取れないときに予想が必要なら prefer=yoso を明示する"
            )
        ),
    ] = "live",
    fetch_mode: JraFetchMode = "html",
):
    """レースの単勝・ワイド・馬連・三連複オッズを取得する。

    期待値計算はここで返す OddsQuote を使う。RaceEntry.odds は使わない。
    発売後の市場オッズは source=netkeiba_live / kind=live。
    発売前のAI予想オッズが API に載っているときだけ source=netkeiba_yoso / kind=yoso。
    prefer は kind を書き換えない。prefer=live で市場オッズが無いとき、
    予想オッズへは自動で切り替えない。予想が必要なら prefer=yoso を明示する。
    数値が無いとき、HTTP 400、壊れた JSON のときは quotes が空で status=unavailable。
    失敗理由は reason（着順の warning に相当）。価格は作らない。
    encoding は常に utf-8。組み合わせは ASCII の馬番で、馬成績ページの EUC-JP では読まない。
    race_phase は pre（API status の yoso と middle。レース前）か
    post（API status の result。レース後の確定）。判別できない失敗は null。
    レース後のオッズが HTTP 400 や空でも quotes は空のまま。
    ワイドの組み合わせは ``3-7``（馬番の小さい順）で、価格は odds_min と odds_max。
    馬連の組み合わせも ``3-7``（馬番の小さい順）で、価格は単一の odds。
    馬連の変動値は範囲ではないので odds_min / odds_max は空のまま。
    三連複の組み合わせは ``1-2-5``（馬番3つの小さい順）で、価格は単一の odds。
    三連複の変動値も範囲ではないので odds_min / odds_max は空のまま。

    Args:
        race_id: レースID
        bet_types: 馬券種。win、wide、umaren、sanrenpuku。カンマ区切りで同時に取得できる
        prefer: live または yoso。kind は書き換えない

    Returns:
        RaceOdds: 単勝・ワイド・馬連・三連複のオッズ
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        return race_service.get_race_odds(
            race_id, bet_types=bet_types, prefer=prefer, **_mode_arg(fetch_mode)
        )
    except Exception as e:
        logger.error(f"Failed to get odds for {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/races/{race_id}/final-odds", response_model=FinalRaceOdds, tags=["Races"])
async def get_final_combination_odds(
    race_id: str,
    bet_types: Annotated[
        str,
        Query(
            description=(
                "カンマ区切り。wide（ワイド）、umaren（馬連）、sanrenpuku（三連複）。"
                "encoding は utf-8。race_phase は確定オッズを載せたとき post。"
                "result_phase が confirmed かつ complete のときだけ odds_final"
            )
        ),
    ] = "wide,umaren,sanrenpuku",
    fetch_mode: JraFetchMode = "html",
):
    """過去レースのワイド・馬連・三連複の確定オッズ。

    着順が確定かつ complete のときだけ価格を返す。それ以外は quotes が空で warning。
    ワイドは odds_min と odds_max。馬連と三連複は単一の odds。
    人気がページにあれば popularity。無いときは null。
    fetched_at は Asia/Tokyo（+09:00）。source はページの取得元。
    取り方は HTML、ページ内の JSON、ページ自身が呼ぶ同一サイトのオッズAPI、ヘッドレス。
    fetch_mode が html のときはヘッドレスを開かない。
    403、ログイン、captcha はそこで止め、別の身元では取りにいかない。
    払戻からオッズは作らない。
    確定かつ complete のとき、依頼した馬券種の確定払戻を ``payouts`` に載せる。
    ページに無い馬券種は入れず、``confirmed payout was not on the result`` を warning に足す。

    Args:
        race_id: レースID
        bet_types: wide、umaren、sanrenpuku。カンマ区切り

    Returns:
        FinalRaceOdds: 確定の組み合わせオッズ。欠測は null と warning
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        return race_service.get_final_combination_odds(
            race_id, bet_types=bet_types, **_mode_arg(fetch_mode)
        )
    except Exception as e:
        logger.error(f"Failed to get final odds for {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/races/{race_id}/horses", response_model=list[HorseBasicInfo], tags=["Races"])
async def get_race_horses(race_id: str):
    """レースに出走する競走馬の情報を取得する。

    ``recent_performances`` は各馬の成績ページにある、ログイン無しで見える過去走で、
    最大5走。このレースの確定結果ではない。
    ``runs_fetched``、``login_required_for_more``、``source``、``fetched_at``、``warning``
    はその取得の結果。5走に足りないときは warning。netkeiba にはログインしない。
    ``pedigree`` は ``/horse/ped/{horse_id}/`` の父・母・母父。無い祖先は null。
    ``running_style`` はその近走最大5走の通過順だけから集計する。オッズやレース名からは作らない。
    ``track_bias`` は出馬表にある競馬場・芝/ダート・距離・馬場状態を写す。
    内外とペースは accessD か JRA 馬場情報にラベルがあるときだけ。無いときは null と warning。
    ``training`` は競馬ブックの調教ページにその馬があるとき、無ければ speedkeiba の重賞記事。
    ``KEIBABOOK_LOGIN_ID`` と ``KEIBABOOK_PASSWORD``（または ``KEIBABOOK_COOKIE``）があり
    ログインチェックが成功したときだけ、出馬表リンクの umacd で調教履歴を補う。
    認証が無い、失敗、対応するリンクが無い馬は null。

    Args:
        race_id: レースID

    Returns:
        list[HorseBasicInfo]: 出走馬の基本情報リスト
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    from backend.scrapers.race_ids import jra_only_command_block

    blocked = jra_only_command_block(race_id)
    if blocked:
        raise HTTPException(status_code=400, detail=blocked)

    try:
        horses = race_service.get_horses_for_race(race_id)
        return horses
    except Exception as e:
        logger.error(f"Failed to get horses for race {race_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/races/export", response_model=DailyRaceCsvExport, tags=["Races"])
async def export_races_csv(
    race_date: Annotated[date, Query(alias="date", description="対象日 (YYYY-MM-DD)")],
    include_horse_details: Annotated[
        bool, Query(description="出走馬の血統など詳細情報も取得する")
    ] = False,
):
    """指定日の全レース情報を日付・競馬場ごとのCSVに出力する。

    出力先は `backend/csv_output/{日付}/{競馬場}/` です。
    レース、出馬表、レース結果、競走馬、コース、馬場をそれぞれ別のCSVに書き出します。

    Args:
        race_date: 対象日
        include_horse_details: True のとき競走馬の詳細ページも取得する

    Returns:
        DailyRaceCsvExport: 出力したディレクトリとファイル
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    exporter = CsvExportService(
        race_service,
        track_info_service,
        include_horse_details=include_horse_details,
    )
    try:
        return exporter.export_date(race_date)
    except NoRacesFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except Exception as e:
        logger.error(f"Failed to export races for {race_date}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/horses/{horse_id}", response_model=Horse, tags=["Horses"])
async def get_horse(horse_id: str):
    """競走馬の近走履歴を取得する。

    ``performances`` は ``/horse/result/{horse_id}/`` の、ログイン無しで見える過去走であり、
    今走の確定結果ではない。着順の精算には使わず、近走の能力評価にだけ使う。
    ``runs_fetched`` は返した走数。``login_required_for_more`` はページの表示。
    ``source`` は netkeiba_html / netkeiba_js / headless。
    公開分が 9 走より少ないときは ``warning``。成績を取れないときも ``performances`` は空。
    netkeiba のログインや Cookie は使わない。403 とログイン画面は止める。
    ``pedigree`` はプロフィール表と ``/horse/ped/{horse_id}/`` の血統表。
    父・母が取れないときは null と pedigree.warning。レース名からは埋めない。
    ``running_style`` は performances の通過順の最初の数字。3走未満や同数は label が null。
    ``track_bias`` は馬単体には開催日が無いので条件もバイアスも null。
    warning は day-of track bias unavailable without a race card。
    ``training`` は speedkeiba の今週の重賞記事で馬名が一致したとき。
    環境変数で競馬ブックにログインできたときは、馬検索のリンクと生年月日が
    netkeiba のプロフィールと一致した umacd の調教履歴も使う。
    一致しない、認証が無い、ログインに失敗したときは null。

    Args:
        horse_id: 馬ID

    Returns:
        Horse: 馬名、通算成績、過去走。今走のレース結果は含まない
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    from backend.scrapers.race_ids import jra_only_command_block

    blocked = jra_only_command_block(horse_id)
    if blocked:
        raise HTTPException(status_code=400, detail=blocked)

    try:
        horse = race_service.get_horse_info(horse_id)
        if not horse:
            raise HTTPException(status_code=404, detail=f"Horse {horse_id} not found")
        return horse
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get horse {horse_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/courses", response_model=list[Course], tags=["Courses"])
async def get_all_courses():
    """全競馬場のコース情報を取得する。

    Returns:
        list[Course]: 全競馬場のコース情報
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        courses = race_service.get_all_course_info()
        return courses
    except Exception as e:
        logger.error(f"Failed to get courses: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/courses/{venue}", response_model=Course, tags=["Courses"])
async def get_course(venue: str):
    """特定競馬場のコース情報を取得する。

    Args:
        venue: 競馬場名 (東京/中山/阪神/京都/中京/小倉/新潟/福島/札幌/函館)

    Returns:
        Course: コース情報
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        course = race_service.get_course_info(venue)
        if not course:
            raise HTTPException(status_code=404, detail=f"Course {venue} not found")
        return course
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get course {venue}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/courses/{venue}/conditions", response_model=CourseCondition, tags=["Courses"])
async def get_course_conditions(venue: str):
    """競馬場の現在の馬場状態を取得する。

    Args:
        venue: 競馬場名

    Returns:
        CourseCondition: 馬場状態
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        conditions = race_service.get_course_conditions(venue)
        if not conditions:
            raise HTTPException(status_code=404, detail=f"Conditions for {venue} not found")
        return conditions
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get conditions for {venue}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/tracks", response_model=dict[str, TrackInfo], tags=["Tracks"])
async def get_track_info(
    venue: str | None = None,
    date: str | None = None,
    merge: bool = False,
    fetch_mode: JraFetchMode = "html",
    wait_fresh: bool = False,
    retry_interval: RetrySeconds = 60,
    max_wait: MaxWaitSeconds = 600,
):
    """馬場情報（馬場状態、含水率、クッション値）を取得する。

    JRAの馬場情報ページとnetkeibaの馬場情報ページを参照する。

    Args:
        venue: 競馬場名（例: 中山）。省略時は掲載中の競馬場
        date: netkeiba用の日付 (YYYYMMDD)
        merge: Trueのとき両ソースを統合したデータを merged キーで返す
    """
    if not track_info_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        extra: dict[str, object] = {}
        if wait_fresh:
            extra = {
                "wait_fresh": True,
                "retry_interval": retry_interval,
                "max_wait": max_wait,
            }
        results = track_info_service.get_track_info(
            racecourse=venue, date=date, merge=merge, **_mode_arg(fetch_mode), **extra
        )
        if not results:
            raise HTTPException(status_code=404, detail="Track info not found")
        return results
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get track info: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/venues", response_model=list[WeeklyVenueSchedule], tags=["Venues"])
async def get_venue_schedules():
    """今週の開催競馬場スケジュールを取得する。

    Returns:
        list[WeeklyVenueSchedule]: 開催競馬場のスケジュール
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")

    try:
        schedules = race_service.get_venue_schedules()
        return schedules
    except Exception as e:
        logger.error(f"Failed to get venue schedules: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _prediction_store() -> PredictionStore:
    return PredictionStore(resolve_predictions_dir())


def _prediction_error(exc: PredictionValidationError, *, status_code: int = 422) -> HTTPException:
    return HTTPException(status_code=status_code, detail=str(exc))


@app.post("/api/predictions", tags=["Predictions"])
async def add_prediction(request: Request):
    """予想記録を検証して開催日の JSONL へ追記する。

    本体は1件のオブジェクト、またはその配列。``result`` は pending。
    同じ ``record_id`` は 409。検証失敗は 422。ファイルは変えない。
    """
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="prediction body must be JSON") from exc
    if isinstance(body, dict):
        records = [body]
    elif isinstance(body, list):
        records = body
    else:
        raise HTTPException(status_code=422, detail="prediction body must be an object or a list")
    try:
        stored = _prediction_store().add(records)
    except DuplicateRecordError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PredictionValidationError as exc:
        raise _prediction_error(exc) from exc
    except Exception as exc:
        logger.error("Failed to add prediction: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    days = sorted({record["race"]["date"] for record in stored})
    store = _prediction_store()
    return {
        "records": stored,
        "paths": [str(store.path_for(date.fromisoformat(day))) for day in days],
    }


@app.get("/api/predictions", tags=["Predictions"])
async def show_predictions(
    date_text: Annotated[str, Query(alias="date", description="YYYYMMDD または YYYY-MM-DD")],
):
    """開催日の予想記録。ファイルが無い日は空の配列。"""
    try:
        day = parse_meeting_date(date_text)
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    try:
        return _prediction_store().show(day)
    except PredictionValidationError as exc:
        raise _prediction_error(exc) from exc
    except Exception as exc:
        logger.error("Failed to show predictions: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/predictions/settle", tags=["Predictions"])
def settle_predictions(
    date_text: Annotated[str, Query(alias="date", description="YYYYMMDD または YYYY-MM-DD")],
    fetch_mode: JraFetchMode = "html",
):
    """pending のうち、確定かつ complete のレースだけ result を埋める。

    取得は ``GET /api/races/{race_id}/result`` と同じ。1レース1回。
    未確定は pending のまま報告する。401 / 403 とログインは取り直さない。
    """
    if not race_service:
        raise HTTPException(status_code=503, detail="Service not initialized")
    try:
        day = parse_meeting_date(date_text)
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    try:
        return _prediction_store().settle(
            day,
            lambda race_id: race_service.get_settled_race_result(  # type: ignore[union-attr]
                race_id,
                **_mode_arg(fetch_mode),
            ),
        )
    except PredictionValidationError as exc:
        raise _prediction_error(exc) from exc
    except Exception as exc:
        logger.error("Failed to settle predictions: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _prediction_span(date_from: str, date_to: str | None) -> tuple[date, date]:
    try:
        start = parse_meeting_date(date_from)
        end = parse_meeting_date(date_to) if date_to else start
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    if end < start:
        raise _prediction_error(
            PredictionValidationError("date range ends before it starts"),
            status_code=400,
        )
    return start, end


@app.get("/api/predictions/export", tags=["Predictions"])
def export_predictions_api(
    date_from: Annotated[str, Query(alias="from", description="YYYYMMDD または YYYY-MM-DD")],
    date_to: Annotated[str | None, Query(alias="to", description="終了日。含む")] = None,
    bins: Annotated[int, Query(description="等幅の確率帯。1 から 100")] = 10,
    edition: Annotated[
        str,
        Query(
            description=(
                "day_before / pre_post_30m / pre_post_45m / final。"
                "既定 final は当日の最新、無ければ前日の最新"
            )
        ),
    ] = "final",
):
    """馬ごとの予想と、settle 済みの着順・勝敗。校正表、Brier、対数損失。

    確定単勝オッズはこの API では取りにいかない。``final_odds`` は null で、
    warning は ``final win odds were not on the prediction record``。
    払戻からオッズは作らない。勝敗か勝率が null の行は校正に入れない。
    ``edition`` の既定は ``final``。前日と当日は足さない。
    """
    start, end = _prediction_span(date_from, date_to)
    try:
        return export_backtest(
            _prediction_store(), start, end, bins=bins, edition=parse_edition(edition)
        )
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    except Exception as exc:
        logger.error("Failed to export predictions: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/predictions/diff", tags=["Predictions"])
def diff_predictions_api(
    date_text: Annotated[str, Query(alias="date", description="YYYYMMDD または YYYY-MM-DD")],
    race_id: Annotated[str | None, Query(alias="race", description="12桁の race_id")] = None,
):
    """同じレースの前日（day_before）と、当日の最新（pre_post_30m か pre_post_45m）。

    確率、印、馬券、精算済みの収支差。未精算の収支は null。
    """
    try:
        day = parse_meeting_date(date_text)
        selected = parse_race_id(race_id)
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    try:
        return diff_editions(_prediction_store(), day, race_id=selected)
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    except Exception as exc:
        logger.error("Failed to diff predictions: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/predictions/roi", tags=["Predictions"])
def roi_predictions_api(
    date_from: Annotated[str, Query(alias="from", description="YYYYMMDD または YYYY-MM-DD")],
    date_to: Annotated[str | None, Query(alias="to", description="終了日。含む")] = None,
    by: Annotated[
        str,
        Query(description="day、bet_type、surface、odds_band。カンマ区切り"),
    ] = "day,bet_type,surface,odds_band",
    odds_bands: Annotated[
        str | None,
        Query(alias="odds_bands", description="増加する正の境界。既定は 1,3,5,10,20,50,100"),
    ] = None,
    edition: Annotated[
        str,
        Query(
            description=(
                "day_before / pre_post_30m / pre_post_45m / final。"
                "既定 final は当日の最新、無ければ前日の最新"
            )
        ),
    ] = "final",
):
    """bought の的中率と回収。reference は入れない。

    返還は賭け金と払戻に入り、的中率の分母からは外す。
    ワイドのオッズ帯は null。未精算は集計しない。
    ``edition`` の既定は ``final``。同じレースの前日と当日は足さない。
    """
    start, end = _prediction_span(date_from, date_to)
    try:
        return roi_summary(
            _prediction_store(),
            start,
            end,
            by=by,
            odds_bands=odds_bands,
            edition=parse_edition(edition),
        )
    except PredictionValidationError as exc:
        raise _prediction_error(exc, status_code=400) from exc
    except Exception as exc:
        logger.error("Failed to summarize prediction ROI: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
