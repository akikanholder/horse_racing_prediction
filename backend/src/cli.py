#!/usr/bin/env python3
"""CLI tool for testing horse racing scrapers."""

import argparse
import json
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from backend.models.historical import HistoricalBatch, HistoricalRace
from backend.models.horse import Horse, HorsePerformance, PedigreeHorse
from backend.models.odds import FinalRaceOdds, OddsQuote
from backend.models.race import RacePayout, SettledFinisher, SettledRaceResult, TrackBias
from backend.models.race_trends import RaceTrendReport, TrendBucket
from backend.models.running_style import RunningStyle
from backend.models.training import Training
from backend.scrapers.race_ids import NAR_VENUE_BY_NAME, jra_only_command_block, parse_race_id
from backend.scrapers.runner_status import join_warnings
from backend.scrapers.track_freshness import parse_race_day, require_finite_seconds
from backend.services.prediction_report import (
    FinalWinOdds,
    diff_editions,
    export_backtest,
    format_calibration,
    format_diff,
    format_roi,
    iter_meeting_records,
    roi_as_csv,
    roi_summary,
    rows_as_csv,
    rows_as_jsonl,
    select_for_edition,
    unique_race_ids,
)
from backend.services.prediction_store import (
    PredictionStore,
    PredictionValidationError,
    parse_meeting_date,
    resolve_predictions_dir,
)
from backend.services.race_id_service import RaceIdService
from backend.services.race_service import RaceService
from backend.services.track_info_service import TrackInfoService
from backend.utils.date_utils import TOKYO
from backend.utils.host_policy import (
    CapExceeded,
    GateStateError,
    HostCooldown,
    HostStopped,
    PolicyViolation,
    ResumeNotConfirmed,
    UnknownHost,
)
from backend.utils.shared_gate import active_gate, describe_state, format_history, set_wait_policy

logger = logging.getLogger(__name__)


def _finite_arg(name: str) -> Callable[[str], float]:
    """Argparse type: a finite number of seconds, zero or more."""

    def parse(value: str) -> float:
        try:
            parsed = float(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} must be a finite number >= 0") from exc
        try:
            return require_finite_seconds(parsed, name)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return parse


def setup_logging(verbose: bool = False):
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


def _jra_fetch_flags() -> argparse.ArgumentParser:
    """``--fetch-mode`` for JRA official pages. The default stays the HTTP path."""
    flags = argparse.ArgumentParser(add_help=False)
    flags.add_argument(
        "--fetch-mode",
        choices=["html", "headless", "auto"],
        default="html",
        help=(
            "JRA公式の取得。html は HTTP。headless はブラウザ。auto は HTML のあと JSON、同一サイト、ヘッドレス。"
            "拒否のあとにヘッドレスへは切り替えない。"
            "JRA公式の 403・429・captcha・チャレンジは 5・10・20・40・60 分の間隔で最大5回、同じリクエストを開き直す。"
            "5回失敗したらサイト全体を停止し、host-state resume <host> --confirm まで再開しない。"
            "JRA以外（netkeiba を含む）は初回で停止。401（ログイン画面）は再試行しない。"
            "User-Agent の差し替えや captcha の解決はしない。"
            "待つのは --wait-cooldown のときだけ"
        ),
    )
    flags.add_argument(
        "--wait-cooldown",
        action="store_true",
        help="JRA公式の再試行待ちをこのプロセスで行う。付けないときは待たずに戻る",
    )
    flags.add_argument(
        "--cooldown-max-wait",
        type=_finite_arg("cooldown-max-wait"),
        default=None,
        help=(
            "--wait-cooldown の待ちの上限（分）。超える待ちは待たずに戻る。"
            "馬場の --max-wait とは別で、あちらは測定の待ち（秒）"
        ),
    )
    return flags


def _track_stopped(results: dict[str, Any]) -> None:
    """Exit 1 when every returned track was refused. A live fallback stays 0."""
    refused = {"captcha", "challenge", "login", "http_403", "http_429"}

    def stopped(info: Any) -> bool:
        return getattr(info, "blocked_reason", None) in refused or getattr(
            info, "http_status", None
        ) in {
            401,
            403,
            429,
        }

    if results and all(stopped(info) for info in results.values()):
        _exit_if_blocked(next(iter(results.values())))


def _exit_if_blocked(model: Any) -> None:
    """A refused page is an error. A missing race stays exit 0."""
    reason = getattr(model, "blocked_reason", None)
    status = getattr(model, "http_status", None)
    warning = getattr(model, "warning", None) or ""
    if reason in {"captcha", "challenge", "login", "http_403", "http_429"} or status in {
        401,
        403,
        429,
    }:
        sys.exit(1)
    if warning == "unsupported NAR venue" or getattr(model, "reason", None) in {
        "unsupported NAR venue",
        "NAR race id is not supported by this command",
    }:
        sys.exit(1)


def _refuse_jra_only(race_id: str | None) -> None:
    """NAR ids do not go through odds, history, or training."""
    if not race_id:
        return
    note = jra_only_command_block(race_id)
    if note:
        print(note, file=sys.stderr)
        sys.exit(1)


def _add_circuit(parser: argparse.ArgumentParser) -> None:
    """南関は選べない。南関形の race id は未対応として返す。"""
    parser.add_argument(
        "--circuit",
        choices=["auto", "jra"],
        default="auto",
        help=(
            "中央競馬（JRA公式）だけ。auto も jra も同じ。"
            "南関の race id は未対応。nar は選べない。"
            "JRA公式の 403・429・captcha・チャレンジは 5・10・20・40・60 分で最大5回開き直す。"
            "401（ログイン画面）は再試行しない"
        ),
    )


def _add_id_check(parser: argparse.ArgumentParser) -> None:
    """Optional date and venue. The race list is opened once and not retried."""
    parser.add_argument(
        "--date",
        dest="expect_date",
        default=None,
        help="この開催日のレース一覧と race id を照合する。YYYY-MM-DD または YYYYMMDD",
    )
    parser.add_argument(
        "--venue",
        dest="expect_venue",
        default=None,
        help="照合する競馬場。--date と一緒に渡す。401（ログイン画面）は再試行しない",
    )


def _open_service(factory: Callable[[], Any], args: Any) -> Any:
    """Construct a service and set JRA fetch mode when the service has one."""
    service = factory()
    mode = getattr(args, "fetch_mode", "html")
    if hasattr(service, "fetch_mode"):
        service.fetch_mode = mode
    scraper = getattr(service, "_jra_scraper", None)
    if scraper is not None and hasattr(scraper, "fetch_mode"):
        scraper.fetch_mode = mode
    netkeiba = getattr(service, "_netkeiba_scraper", None)
    if netkeiba is not None and hasattr(netkeiba, "fetch_mode"):
        netkeiba.fetch_mode = mode
    return service


def _json_ready(data):
    """Turn models, including ones nested in dicts, into JSON values."""
    if hasattr(data, "model_dump"):
        return data.model_dump(mode="json")
    if isinstance(data, dict):
        return {str(key): _json_ready(value) for key, value in data.items()}
    if isinstance(data, (list, tuple)) and not isinstance(data, (str, bytes)):
        return [_json_ready(item) for item in data]
    return data


def print_json(data, indent: int = 2):
    """Print data as formatted JSON."""
    data = _json_ready(data)

    def date_handler(obj):
        if isinstance(obj, date):
            return obj.isoformat()
        raise TypeError(f"Object of type {type(obj)} is not JSON serializable")

    print(json.dumps(data, indent=indent, ensure_ascii=False, default=date_handler))


def cmd_race_id(args):
    """List netkeiba and JRA ids from that day's race list."""
    meeting, warning = parse_race_day(args.date)
    if meeting is None:
        print(warning or "race date was not a date")
        return
    with RaceIdService() as service:
        listed = service.resolve(meeting, args.venue, args.race_number)
    if args.json:
        print_json(listed)
        return
    print(f"\n=== レースID: {listed.race_date.isoformat()} ===")
    if listed.venue:
        print(f"競馬場: {listed.venue}")
    if listed.race_number is not None:
        print(f"レース番号: {listed.race_number}")
    print(f"取得時刻: {listed.fetched_at}")
    if listed.source:
        print(f"取得元: {listed.source}")
    if listed.warning:
        print(f"警告: {listed.warning}")
    if not listed.races:
        return
    print()
    for row in listed.races:
        print(
            f"{row.venue or '不明'} {row.race_number or '-'}R {row.race_name or ''} "
            f"netkeiba={row.netkeiba_race_id or 'null'} jra={row.jra_race_id or 'null'}"
        )
        if row.warning:
            print(f"  警告: {row.warning}")


def cmd_races(args):
    """Get weekly races."""
    with _open_service(RaceService, args) as service:
        schedule = service.get_weekly_races()
        if args.json:
            print_json(schedule)
            return

        print(f"\n=== 今週のレース ({schedule.week_start} ~ {schedule.week_end}) ===")
        print(f"取得時刻: {schedule.fetched_at}")
        print(f"レース数: {len(schedule.races)}\n")

        for race in schedule.races:
            print(
                f"[{race.race_date}] {race.venue} {race.race_number}R "
                f"{race.race_name} ({race.track_type}{race.distance}m)"
            )


def cmd_race_card(args):
    """Get race card."""
    with _open_service(RaceService, args) as service:
        meeting, venue, date_note = _expect_meeting(args)
        card_kwargs: dict[str, object] = {}
        if meeting is not None:
            card_kwargs["expect_date"] = meeting
        if venue:
            card_kwargs["expect_venue"] = venue
        circuit = getattr(args, "circuit", None)
        if circuit in {"nar", "jra"}:
            card_kwargs["circuit"] = circuit
        race_card = _stamp_date_warning(
            service.get_race_card(args.race_id, **card_kwargs),
            date_note,
        )
        if not race_card:
            print(
                f"レース {args.race_id} が見つかりません",
                file=sys.stderr if args.json else sys.stdout,
            )
            if date_note and args.json:
                print(date_note, file=sys.stderr)
            return
        if args.json:
            print_json(race_card)
            _exit_if_blocked(race_card)
            return

        print(f"\n=== 出馬表: {race_card.race.race_name} ===")
        print(f"開催日: {race_card.race.race_date}")
        print(f"競馬場: {race_card.race.venue}")
        if race_card.race.post_time:
            print(
                f"発走: {race_card.race.post_time} "
                f"({race_card.race.post_time_source}, {race_card.race.post_time_fetched_at})"
            )
        print(f"コース: {race_card.race.track_type} {race_card.race.distance}m")
        print(f"出走頭数: {len(race_card.entries)}")
        if race_card.race.track_bias:
            _print_track_bias(race_card.race.track_bias)
        print()

        for entry in race_card.entries:
            label = f" {entry.status_label}" if entry.status_label else ""
            frame = f"{entry.bracket_number}枠" if entry.bracket_number is not None else "枠未定"
            number = f"{entry.horse_number}番" if entry.horse_number is not None else "馬番未定"
            print(
                f"{frame} {number} "
                f"{entry.horse_name} ({entry.sex}{entry.age}) "
                f"[{entry.jockey_name}]{label}"
            )
        if race_card.warning:
            print(f"警告: {race_card.warning}")
        _exit_if_blocked(race_card)


def _iso_date(value: str) -> date:
    """YYYY-MM-DD。"""
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must be YYYY-MM-DD") from exc


def cmd_horse(args):
    """スナップショットがあれば馬情報を出す。無ければ理由コード付きで終わる。"""
    from backend.services.race_service import HORSE_PAGE_UNSUPPORTED

    as_of = getattr(args, "as_of", None)
    snapshot = getattr(args, "snapshot", None)
    service = RaceService(snapshot_path=snapshot)
    horse = service.get_horse_info(args.horse_id, before=as_of, snapshot_path=snapshot)
    if horse is None:
        reason = service.datalab_unavailable_reason
        print(f"{HORSE_PAGE_UNSUPPORTED} (datalab_unavailable: {reason})")
        return
    if args.json:
        print_json(horse)
        return
    _print_horse_summary(horse)


def cmd_datalab(args):
    """サブコマンドが無いときは使い方を出して終わる。"""
    if getattr(args, "datalab_command", None):
        return
    print(
        "使い方: python -m backend.cli datalab status [--snapshot PATH] [--date YYYY-MM-DD] [--json]\n"
        "        python -m backend.cli datalab backfill --until YYYY-MM-DD [--max-days N] [--snapshot PATH] [--as-of YYYY-MM-DD] [--json]\n"
        "        python -m backend.cli datalab export-annual --year YYYY --out-dir DIR [--db PATH] [--gzip|--no-gzip] [--bom]"
    )
    sys.exit(1)


def cmd_datalab_export_annual(args):
    """年次解析用 CSV 4 種と manifest.json を書く。外部通信はしない。"""
    from backend.datalab.annual_csv import AnnualCsvError, export_annual_csv, resolve_years
    from backend.datalab.connection import FIXED_DB_PATH, DatalabPathRejected

    try:
        years = resolve_years(year=args.year, from_year=args.from_year, to_year=args.to_year)
        db_path = args.db if args.db else FIXED_DB_PATH
        report = export_annual_csv(
            db_path=db_path,
            out_dir=args.out_dir,
            years=years,
            gzip_output=args.gzip,
            bom=args.bom,
            allow_path_override=bool(args.db),
        )
    except (AnnualCsvError, DatalabPathRejected) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    if args.json:
        print_json(
            {
                "db_path": report.db_path,
                "gzip": report.gzip,
                "bom": report.bom,
                "years": [
                    {
                        "year": item.year,
                        "out_dir": str(item.out_dir),
                        "results_as_of": None
                        if item.results_as_of is None
                        else item.results_as_of.isoformat(),
                        "created_at_jst": item.created_at_jst,
                        "warnings": item.warnings,
                        "files": [
                            {
                                "name": recorded.name,
                                "rows": recorded.rows,
                                "bytes": recorded.bytes,
                                "sha256": recorded.sha256,
                                "compressed": recorded.compressed,
                            }
                            for recorded in item.files
                        ],
                    }
                    for item in report.years
                ],
            }
        )
        return
    for item in report.years:
        print(f"year: {item.year}")
        print(f"out_dir: {item.out_dir}")
        print(f"results_as_of: {item.results_as_of}")
        for recorded in item.files:
            print(f"  {recorded.name} rows={recorded.rows} bytes={recorded.bytes}")
        if item.warnings:
            print("warnings: " + "; ".join(item.warnings))


def cmd_datalab_backfill(args):
    """境界日より後の確定結果を、日数上限つきで蓄積する。ゲート例外は止める。"""
    from backend.scrapers.jra_gate import GATE_EXCEPTIONS
    from backend.scrapers.jra_results import JRAResultScraper
    from backend.services.result_backfill import backfill_settled_results
    from backend.utils.host_policy import CapExceeded, HostCooldown, HostStopped

    official = JRAResultScraper()
    try:
        report = backfill_settled_results(
            until=args.until,
            max_days=args.max_days,
            snapshot_path=args.snapshot,
            as_of=args.as_of,
            official=official,
        )
    except GATE_EXCEPTIONS as exc:
        print(str(exc), file=sys.stderr)
        if isinstance(exc, HostCooldown):
            raise SystemExit(3) from exc
        if isinstance(exc, (HostStopped, CapExceeded)):
            raise SystemExit(1) from exc
        raise SystemExit(1) from exc
    finally:
        official.close()
    if args.json:
        print_json(
            {
                "results_as_of": None
                if report.results_as_of is None
                else report.results_as_of.isoformat(),
                "until": report.until.isoformat(),
                "max_days": report.max_days,
                "fetched_days": [day.isoformat() for day in report.fetched_days],
                "skipped_days": [day.isoformat() for day in report.skipped_days],
                "remaining_days": [day.isoformat() for day in report.remaining_days],
                "fetched_races": report.fetched_races,
                "skipped_races": report.skipped_races,
                "http_calls": report.http_calls,
                "warning": report.warning,
                "stopped": report.stopped,
            }
        )
        return
    print(f"results_as_of: {report.results_as_of}")
    print(f"fetched_days: {', '.join(day.isoformat() for day in report.fetched_days) or '-'}")
    print(f"skipped_days: {', '.join(day.isoformat() for day in report.skipped_days) or '-'}")
    print(f"remaining_days: {', '.join(day.isoformat() for day in report.remaining_days) or '-'}")
    if report.warning:
        print(f"warning: {report.warning}")


def cmd_datalab_status(args):
    """スナップショットと蓄積の状態。実 DB は開かない。"""
    from backend.datalab.status import datalab_status

    status = datalab_status(getattr(args, "snapshot", None), on_date=getattr(args, "on_date", None))
    if args.json:
        print_json(status)
        return
    print(f"status: {status.status}")
    if status.reason:
        print(f"reason: {status.reason}")
    if status.db_as_of:
        print(f"確定日: {status.db_as_of.isoformat()}")
    if status.entries_as_of:
        print(f"出馬表の最終日: {status.entries_as_of.isoformat()}")
    if status.snapshot_created_at:
        print(f"作成: {status.snapshot_created_at.isoformat()}")
    if status.accumulated_through:
        print(f"蓄積: {status.accumulated_through.isoformat()}")
    if status.days_behind is not None:
        print(f"差: {status.days_behind}日")
    if status.etl_mode or status.etl_current_dataspec:
        print(
            f"ETL: {status.etl_mode or '-'} {status.etl_current_dataspec or '-'} "
            f"{status.etl_started_at or ''}"
        )
    if status.provisional_unconfirmed:
        print("未確定: " + ", ".join(status.provisional_unconfirmed))
    if status.detail and status.status != "ok":
        print(f"詳細: {status.detail}")


def _print_horse_summary(horse: Horse) -> None:
    """テキスト表示。スナップショットの出所と、足りない理由を出す。"""
    print(f"{horse.horse_name} ({horse.sex}) {horse.horse_id}")
    if horse.data_as_of:
        print(f"確定日: {horse.data_as_of.isoformat()}")
    if horse.runs_source:
        print(f"近走の出所: {horse.runs_source}")
    if horse.gap_codes:
        print(f"不足: {', '.join(horse.gap_codes)}")
    _print_pedigree(horse)
    print(f"近走: {len(horse.performances)}走")
    for perf in horse.performances[:20]:
        origin = perf.source or "-"
        print(f"  [{origin}] {_format_performance(perf)}")
    if horse.warning:
        print(f"警告: {horse.warning}")


def _print_pedigree(horse: Horse) -> None:
    """Text view of sire, dam, and damsire. Missing sides stay 不明."""
    pedigree = horse.pedigree
    if pedigree is None:
        print("血統: 不明")
        return
    print(
        "血統: "
        f"{_format_ancestor('父', pedigree.sire)} / "
        f"{_format_ancestor('母', pedigree.dam)} / "
        f"{_format_ancestor('母父', pedigree.damsire)}"
    )
    if pedigree.source:
        print(f"血統ソース: {pedigree.source}")
    if pedigree.warning:
        print(f"血統警告: {pedigree.warning}")


def _format_ancestor(label: str, member: PedigreeHorse | None) -> str:
    if member is None or (member.name is None and member.horse_id is None):
        return f"{label} 不明"
    name = member.name or "名前不明"
    horse_id = member.horse_id or "id不明"
    return f"{label} {name} ({horse_id})"


def _print_running_style(style: RunningStyle | None) -> None:
    """Text view. A null label is not filled from odds or the race name."""
    if style is None:
        print("脚質: 不明")
        return
    label = style.label or "不明"
    confidence = "-" if style.confidence is None else f"{style.confidence:.2f}"
    print(f"脚質: {label}（{style.data_sufficiency}, 信頼度 {confidence}, {style.sample_size}走）")
    counts = " ".join(
        f"{name}{style.counts.get(name, 0)}" for name in ("逃げ", "先行", "差し", "追込")
    )
    print(f"脚質内訳: {counts}")
    if style.short_distance_front_under_specified:
        print(
            f"短距離の逃げ・先行: {style.short_distance_front_runs}走"
            f"（{style.short_distance_m}m以下、3走未満のため未充足）"
        )
    if style.warning:
        print(f"脚質警告: {style.warning}")


def _print_training(training: Training | None) -> None:
    """Text view. Clocks that were not on the page stay なし."""
    if training is None:
        print("調教: なし")
        return
    source = training.source or "なし"
    print(f"調教: {source}（{training.data_sufficiency}、{len(training.workouts)}本）")
    if training.warning:
        print(f"調教警告: {training.warning}")
    summary = training.summary
    if summary is not None:
        if summary.comment or summary.arrow:
            comment = summary.comment or "なし"
            arrow = summary.arrow or "なし"
            print(f"追い切り短評: {comment} {arrow}")
        if summary.average is not None and summary.average.time:
            print(f"調教平均: {summary.average.label} {summary.average.time}")
        if summary.evaluation:
            print(f"調教評価: {summary.evaluation}")
    if not training.workouts:
        print("調教時計: なし")
        return
    print("--- 調教（ページにある行。オッズからは作らない） ---")
    for workout in training.workouts[:5]:
        when = workout.date.isoformat() if workout.date else (workout.date_label or "日付なし")
        course = workout.course or "コースなし"
        distance = workout.distance or "距離なし"
        clock = workout.time or "時計なし"
        condition = workout.condition or "馬場なし"
        rank = "-" if workout.rank_in_group is None else str(workout.rank_in_group)
        print(f"{when} {course} {distance} {clock} 馬場:{condition} 回り:{rank}")


def _print_track_bias(bias: TrackBias) -> None:
    """Conditions from the race page, and bias labels copied from official pages."""
    bits: list[str] = []
    if bias.venue:
        bits.append(bias.venue)
    if bias.surface and bias.distance:
        bits.append(f"{bias.surface}{bias.distance}m")
    elif bias.surface:
        bits.append(bias.surface)
    elif bias.distance:
        bits.append(f"{bias.distance}m")
    if bias.going:
        bits.append(f"馬場:{bias.going}")
    condition = " ".join(bits) if bits else "開催条件なし"
    inside = bias.inside_outside or "なし"
    pace = bias.pace_bias or "なし"
    source = f" [{bias.source}]" if bias.source else ""
    print(f"トラックバイアス: 内外 {inside} / ペース {pace}（{condition}）{source}")
    print(f"バイアス充足: {bias.data_sufficiency}")
    if bias.warning:
        print(f"バイアス警告: {bias.warning}")


def _format_performance(perf: HorsePerformance) -> str:
    """Format one past performance for the text view."""
    if perf.track_type and perf.distance is not None:
        course = f"{perf.track_type}{perf.distance}m"
    elif perf.distance is not None:
        course = f"{perf.distance}m"
    else:
        course = perf.track_type or ""
    if perf.track_condition:
        course = f"{course} {perf.track_condition}".strip()
    return f"{perf.race_date} {perf.venue} {perf.race_name} ({course})"


def cmd_courses(args):
    """Get course information."""
    with _open_service(RaceService, args) as service:
        if args.venue:
            course = service.get_course_info(args.venue)
            if not course:
                print(
                    f"競馬場 {args.venue} が見つかりません",
                    file=sys.stderr if args.json else sys.stdout,
                )
                return
            if args.json:
                print_json(course)
                return

            print(f"\n=== コース情報: {course.venue_name} ===")
            print(f"競馬場コード: {course.venue_code}")
            if course.turf_circumference:
                print(f"芝コース周回: {course.turf_circumference}m")
            if course.dirt_circumference:
                print(f"ダートコース周回: {course.dirt_circumference}m")
            if course.turf_straight:
                print(f"芝直線: {course.turf_straight}m")
            if course.dirt_straight:
                print(f"ダート直線: {course.dirt_straight}m")
        else:
            courses = service.get_all_course_info()
            if args.json:
                print_json(courses)
                return
            print(f"\n=== 全競馬場コース情報 ({len(courses)}場) ===\n")

            for course in courses:
                print(f"【{course.venue_name}】")
                if course.turf_circumference:
                    print(f"  芝: 周回{course.turf_circumference}m / 直線{course.turf_straight}m")
                if course.dirt_circumference:
                    print(
                        f"  ダート: 周回{course.dirt_circumference}m / 直線{course.dirt_straight}m"
                    )


def _cushion_text(course) -> str:
    """Printed cushion number and grade. A missing number is left off."""
    cushion = course.cushion if course is not None else None
    if cushion is None or cushion.value is None:
        return ""
    grade = f" {cushion.grade}" if cushion.grade else ""
    return f" クッション値: {cushion.value}{grade} ({cushion.source}, {cushion.fetched_at})"


def _moisture_text(moisture) -> str:
    """Printed goal and corner moisture, with the source that supplied them."""
    if moisture is None:
        return ""
    if moisture.goal_front is None and moisture.fourth_corner is None:
        return ""
    goal = "-" if moisture.goal_front is None else moisture.goal_front
    corner = "-" if moisture.fourth_corner is None else moisture.fourth_corner
    return f"ゴール前 {goal} / 4コーナー {corner} ({moisture.source}, {moisture.fetched_at})"


def _track_is_nar(args: Any) -> bool:
    circuit = getattr(args, "circuit", "auto") or "auto"
    if circuit == "jra":
        return False
    if circuit == "nar":
        return True
    race_id = getattr(args, "race_id", None)
    if race_id and parse_race_id(race_id).kind == "nar":
        return True
    return getattr(args, "venue", None) in NAR_VENUE_BY_NAME


def cmd_track(args):
    """Get detailed track (baba) information."""
    race_id = getattr(args, "race_id", None)
    if race_id and parse_race_id(race_id).kind == "nar_unsupported":
        print("unsupported NAR venue", file=sys.stderr)
        sys.exit(1)
    if _track_is_nar(args):
        with _open_service(RaceService, args) as service:
            info = service.nar_scraper.track_for_race(getattr(args, "race_id", None) or "")
        results = {"nar": info}
        if args.json:
            print_json(results)
            _exit_if_blocked(info)
            return
        print("\n=== 馬場情報（南関） ===")
        place = info.racecourse or "不明"
        course = info.dirt or info.turf
        going = course.condition.value if course is not None else "不明"
        print(f"[nar] {place} 天候: {info.weather.value} 馬場: {going}")
        if info.post_time:
            print(
                f"  発走: {info.post_time} ({info.post_time_source}, {info.post_time_fetched_at})"
            )
        if info.warning:
            print(f"  警告: {info.warning}")
        _exit_if_blocked(info)
        return
    with _open_service(TrackInfoService, args) as service:
        kwargs = {}
        if getattr(args, "wait_fresh", False):
            kwargs = {
                "wait_fresh": True,
                "retry_interval": getattr(args, "retry_interval", 60),
                "max_wait": getattr(args, "max_wait", 600),
            }
        results = service.get_track_info(
            racecourse=args.venue,
            date=args.date,
            merge=args.merge,
            **kwargs,
        )

    if args.json:
        print_json(results)
        _track_stopped(results)
        return

    print("\n=== 馬場情報 ===")
    if args.venue:
        print(f"競馬場: {args.venue}")
    print(f"ソース: {', '.join(results.keys()) or 'なし'}\n")

    for source, info in results.items():
        place = info.racecourse or "不明"
        print(f"[{source}] {place} 天候: {info.weather.value}")
        if info.weather_source:
            print(f"  天候ソース: {info.weather_source} {info.weather_fetched_at}")
        if info.post_time:
            print(
                f"  発走: {info.post_time} ({info.post_time_source}, {info.post_time_fetched_at})"
            )
        if info.measured_at is not None:
            print(f"  測定: {info.measured_at.isoformat()}")
        if info.stale is True:
            print("  測定日: レース日と違う")
        elif info.is_today is True:
            print("  測定日: 今日")
        if info.warning:
            print(f"  警告: {info.warning}")
        if info.warning and info.racecourse is None:
            continue
        if info.turf:
            print(f"  芝: {info.turf.condition.value}{_cushion_text(info.turf)}")
            moisture = _moisture_text(info.turf.moisture)
            if moisture:
                print(f"  芝含水率: {moisture}")
        if info.dirt:
            print(f"  ダート: {info.dirt.condition.value}")
            moisture = _moisture_text(info.dirt.moisture)
            if moisture:
                print(f"  ダート含水率: {moisture}")
    _track_stopped(results)


def cmd_final_odds(args):
    """Final wide, umaren, and sanrenpuku odds for a past race."""
    _refuse_jra_only(args.race_id)
    meeting, venue, date_note = _expect_meeting(args)
    final_kwargs: dict[str, object] = {}
    if meeting is not None:
        final_kwargs["expect_date"] = meeting
    if venue:
        final_kwargs["expect_venue"] = venue
    with _open_service(RaceService, args) as service:
        snapshot = _stamp_date_warning(
            service.get_final_combination_odds(
                args.race_id,
                bet_types=args.bet_types,
                **final_kwargs,
            ),
            date_note,
        )

    if args.json:
        print_json(snapshot)
        return

    print(f"\n=== 確定{_odds_title(snapshot.bet_types)}: {snapshot.race_id} ===")
    print(f"状態: {snapshot.status}")
    print(f"局面: {_race_phase_label(snapshot.race_phase)}")
    print(f"オッズ局面: {_odds_phase_label(snapshot.odds_phase)}")
    print(f"公式市場: {_official_market_label(snapshot.is_official_market)}")
    print(f"着順: {_result_phase_label(snapshot)}")
    print(f"確定オッズ: {'あり' if snapshot.odds_final else 'なし'}")
    print(f"文字コード: {snapshot.encoding}")
    if snapshot.reason:
        print(f"理由: {snapshot.reason}")
    if snapshot.warning:
        print(f"警告: {snapshot.warning}")
    print(f"取得時刻: {snapshot.fetched_at}")
    if snapshot.payouts:
        print("\n確定払戻:")
        for payout in snapshot.payouts:
            print(_format_payout(payout))
    if not snapshot.quotes:
        return
    print()
    for quote in snapshot.quotes:
        print(_format_final_quote(quote))


def _result_phase_label(snapshot: FinalRaceOdds) -> str:
    """Text label for the settled phase. complete is part of finality."""
    phase = snapshot.result_phase or "不明"
    if snapshot.complete is True:
        return f"{phase} / complete"
    if snapshot.complete is False:
        return f"{phase} / incomplete"
    return phase


def _format_final_quote(quote: OddsQuote) -> str:
    line = _format_odds_quote(quote)
    if quote.popularity is None:
        return line
    return f"{line} {quote.popularity}人気"


def cmd_odds(args):
    """Get win, wide, umaren, and sanrenpuku odds quotes."""
    _refuse_jra_only(args.race_id)
    with _open_service(RaceService, args) as service:
        meeting, venue, date_note = _expect_meeting(args)
        odds_kwargs: dict[str, object] = {}
        if meeting is not None:
            odds_kwargs["expect_date"] = meeting
        if venue:
            odds_kwargs["expect_venue"] = venue
        snapshot = _stamp_date_warning(
            service.get_race_odds(
                args.race_id,
                bet_types=args.bet_types,
                prefer=args.prefer,
                **odds_kwargs,
            ),
            date_note,
        )

    if args.json:
        print_json(snapshot)
        return

    print(f"\n=== {_odds_title(snapshot.bet_types)}: {snapshot.race_id} ===")
    print(f"状態: {snapshot.status}")
    print(f"局面: {_race_phase_label(snapshot.race_phase)}")
    print(f"オッズ局面: {_odds_phase_label(snapshot.odds_phase)}")
    print(f"公式市場: {_official_market_label(snapshot.is_official_market)}")
    print(f"文字コード: {snapshot.encoding}")
    if snapshot.reason:
        print(f"理由: {snapshot.reason}")
    if snapshot.non_runners:
        marks = "、".join(
            f"{runner.horse_number}番{runner.status_label or runner.status}"
            for runner in snapshot.non_runners
        )
        print(f"取消・除外: {marks}")
    elif snapshot.non_runners is None and snapshot.warning:
        print("取消・除外: 不明")
    if snapshot.warning:
        print(f"警告: {snapshot.warning}")
    print(f"取得時刻: {snapshot.fetched_at}")
    if not snapshot.quotes:
        return

    updated = snapshot.quotes[0].market_updated_at
    if updated:
        print(f"オッズ更新: {updated}")
    print()
    for quote in snapshot.quotes:
        print(_format_odds_quote(quote))


def _expect_meeting(args: Any) -> tuple[date | None, str | None, str | None]:
    """Optional --date and --venue used to check a race id.

    An unreadable ``--date`` does not run the check. The warning is returned
    so the command can put it on the response.
    """
    raw = getattr(args, "expect_date", None)
    venue = getattr(args, "expect_venue", None) or None
    if not raw:
        return None, venue, None
    meeting, warning = parse_race_day(raw)
    if meeting is None:
        return None, venue, warning or "track race date was not a date"
    return meeting, venue, None


def _stamp_date_warning(model: Any, note: str | None) -> Any:
    """Keep an unreadable --date on the response. A missing model stays missing."""
    if model is None or not note or not hasattr(model, "model_copy"):
        return model
    return model.model_copy(
        update={"warning": join_warnings(getattr(model, "warning", None), note)}
    )


def _odds_phase_label(phase: str | None) -> str:
    """Sale phase. Distinct from race_phase (pre/post) and from result_phase."""
    labels = {
        "forecast": "forecast（予想オッズ）",
        "provisional": "provisional（前日暫定）",
        "live": "live（発売中）",
        "final": "final（確定）",
    }
    return labels.get(phase or "", "不明")


def _official_market_label(official: bool | None) -> str:
    if official is True:
        return "true"
    if official is False:
        return "false"
    return "不明"


def _race_phase_label(race_phase: str | None) -> str:
    """Text label. The token matches RaceOdds.race_phase."""
    if race_phase == "pre":
        return "pre（レース前）"
    if race_phase == "post":
        return "post（レース後）"
    return "不明"


def _odds_title(bet_types: Sequence[str]) -> str:
    if bet_types == ["wide"]:
        return "ワイドオッズ"
    if bet_types == ["umaren"]:
        return "馬連オッズ"
    if bet_types == ["sanrenpuku"]:
        return "三連複オッズ"
    if bet_types == ["win"]:
        return "単勝オッズ"
    return "オッズ"


def _format_odds_quote(quote: OddsQuote) -> str:
    tag = f"[{quote.source} / {quote.kind}]"
    mark = ""
    if quote.non_runner:
        mark = " 取消・除外"
    elif quote.withheld:
        mark = " ----"
    if quote.bet_type == "wide":
        price = "----" if quote.withheld else f"{quote.odds_min}-{quote.odds_max}"
        return f"ワイド {quote.combination} {price} {tag}{mark}"
    if quote.bet_type == "umaren":
        price = "----" if quote.withheld else str(quote.odds)
        return f"馬連 {quote.combination} {price} {tag}{mark}"
    if quote.bet_type == "sanrenpuku":
        price = "----" if quote.withheld else str(quote.odds)
        return f"三連複 {quote.combination} {price} {tag}{mark}"
    price = "----" if quote.withheld else str(quote.odds)
    return f"{quote.combination}番 {price} {tag}{mark}"


def cmd_result(args):
    """Get the settled result of one race.

    This is post-race settlement for mark × finish logs.
    ``cli horse`` is that horse's past runs and is not this command.
    """
    kwargs = {}
    if getattr(args, "wait_complete", False):
        kwargs = {
            "wait_complete": True,
            "retry_interval": getattr(args, "retry_interval", 60),
            "max_wait": getattr(args, "max_wait", 600),
        }
    meeting, venue, date_note = _expect_meeting(args)
    if meeting is not None:
        kwargs["expect_date"] = meeting
    if venue:
        kwargs["expect_venue"] = venue
    with _open_service(lambda: RaceService(snapshot_path=getattr(args, "snapshot", None)), args) as service:
        circuit = getattr(args, "circuit", None)
        if circuit in {"nar", "jra"}:
            kwargs["circuit"] = circuit
        as_of = getattr(args, "as_of", None)
        if as_of is not None:
            from backend.services.settled_lookup import lookup_settled_race

            local = lookup_settled_race(
                args.race_id,
                snapshot_path=getattr(args, "snapshot", None),
                as_of=as_of,
                official=None,
                fetch_missing=False,
            )
            if local.reason == "as_of lookahead blocked":
                from backend.models.race import SettledRaceResult
                from backend.utils.date_utils import tokyo_now

                settled = SettledRaceResult(
                    race_id=args.race_id,
                    fetched_at=tokyo_now(),
                    warning=local.reason,
                )
                if args.json:
                    print_json(settled)
                    return
                _print_settled_result(settled)
                return
        if getattr(args, "as_of", None) is not None:
            kwargs["as_of"] = args.as_of
        settled = _stamp_date_warning(
            service.get_settled_race_result(args.race_id, **kwargs), date_note
        )

    if args.json:
        print_json(settled)
        _exit_if_blocked(settled)
        return

    _print_settled_result(settled)
    _exit_if_blocked(settled)


def _print_settled_result(settled: SettledRaceResult) -> None:
    """Text view. Says this is settlement, not near-run history."""
    name = settled.race_name or settled.race_id
    print(f"\n=== 確定結果（このレースの精算。馬の近走ではない）: {name} ===")
    print(f"レースID: {settled.race_id}")
    print(f"開催日: {settled.race_date or '不明'}")
    course = _settled_course(settled)
    print(f"条件: {settled.venue or '不明'} {course}".rstrip())
    print(f"取得時刻: {settled.fetched_at}")
    phase = {"confirmed": "確定", "provisional": "確定前"}.get(settled.result_phase or "", "不明")
    print(f"結果区分: {phase}")
    print(f"出走と一致: {'はい' if settled.complete else 'いいえ'}")
    if settled.source:
        print(f"取得元: {settled.source}")
    if settled.warning:
        print(f"警告: {settled.warning}")
    print("\n--- 着順 ---")
    if not settled.results:
        print("なし")
    for finisher in settled.results:
        print(_format_finisher(finisher))
    print("\n--- 払戻 ---")
    if not settled.payouts:
        print("なし")
    for payout in settled.payouts:
        print(_format_payout(payout))
    if settled.payout_note:
        print(f"注記: {settled.payout_note}")
    if settled.refunds:
        print("\n--- 返還 ---")
        for refund in settled.refunds:
            horses = "、".join(f"{number}番" for number in refund.horse_numbers) or "馬番の印字なし"
            bets = "" if not refund.bet_types else " " + " ".join(refund.bet_types)
            brackets = ""
            if refund.bracket_numbers:
                brackets = " 同枠" + "、".join(f"{number}枠" for number in refund.bracket_numbers)
            origin = f" [{refund.source}]" if refund.source else ""
            print(f"{horses}{brackets}{bets}{origin}")


def _settled_course(settled: SettledRaceResult) -> str:
    if settled.track_type and settled.distance is not None:
        course = f"{settled.track_type}{settled.distance}m"
    elif settled.distance is not None:
        course = f"{settled.distance}m"
    else:
        course = settled.track_type or ""
    if settled.track_condition:
        course = f"{course} 馬場:{settled.track_condition}".strip()
    if settled.weather:
        course = f"{course} 天候:{settled.weather}".strip()
    return course


def _format_finisher(finisher: SettledFinisher) -> str:
    if finisher.rank is not None:
        rank = f"{finisher.rank}着"
    elif finisher.status_label:
        rank = finisher.status_label
    else:
        rank = "---"
    if finisher.demoted:
        rank = f"{rank}降着"
    number = f"{finisher.horse_number}番" if finisher.horse_number is not None else "?番"
    name = finisher.horse_name or ""
    jockey = finisher.jockey_name or ""
    time = finisher.finish_time or ""
    margin = finisher.margin or ""
    odds = "" if finisher.odds is None else str(finisher.odds)
    return f"{rank} {number} {name} [{jockey}] {time} {margin} {odds}".rstrip()


def _format_payout(payout: RacePayout) -> str:
    popularity = "" if payout.popularity is None else f" {payout.popularity}人気"
    return f"{payout.bet_type} {payout.combination} {payout.payout}円{popularity}"


def cmd_history(args):
    """Past flat races: final odds, payouts, and the full finish order."""
    _refuse_jra_only(args.race_id)
    if not args.race_id and not args.date and not args.date_from:
        print("race_id か --date か --from を指定してください")
        sys.exit(1)
    with _open_service(
        lambda: RaceService(snapshot_path=getattr(args, "snapshot", None)), args
    ) as service:
        batch = service.get_historical_races(
            race_id=args.race_id,
            on_date=_cli_date(args.date),
            date_from=_cli_date(args.date_from),
            date_to=_cli_date(args.date_to),
            venues=args.venue,
            flat_only=args.flat_only,
            priority_venues=args.priority_venues,
            delay_seconds=args.delay,
            resume_from=args.resume_from,
            as_of=getattr(args, "as_of", None),
        )
        if args.export:
            output = Path(args.output) if args.output else _default_history_dir()
            written = service.export_historical_races(batch, str(output), args.export)
            logger.info("historical export: %s", ", ".join(written.paths))

    if args.json:
        print_json(batch)
        return
    _print_history(batch)


def _cli_date(value: str | None) -> date | None:
    if not value:
        return None
    day, warning = parse_race_day(value.strip())
    if day is None or warning:
        print("日付は YYYYMMDD または YYYY-MM-DD で指定してください")
        sys.exit(1)
    return day


def _default_history_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "csv_output" / "historical"


def _print_history(batch: HistoricalBatch) -> None:
    print("\n=== 過去レース（バックテスト。予想の入力ではない） ===")
    span = ""
    if batch.date_from:
        span = f"{batch.date_from} から {batch.date_to}"
    print(f"範囲: {span or 'レースID'}")
    print(f"件数: {len(batch.races)}（範囲外 {batch.skipped}）")
    if batch.venues:
        print(f"競馬場: {'、'.join(batch.venues)}")
    print(f"平地のみ: {'はい' if batch.flat_only else 'いいえ'}")
    if batch.warning:
        print(f"警告: {batch.warning}")
    if batch.stopped_at_race_id or batch.remaining_race_ids:
        print(f"停止: {batch.stopped_at_race_id or 'レースIDなし'}")
        print(f"完了: {', '.join(batch.completed_race_ids) or 'なし'}")
        print(f"残り: {', '.join(batch.remaining_race_ids) or 'なし'}")
    for race in batch.races:
        _print_historical_race(race)


def _print_historical_race(race: HistoricalRace) -> None:
    settled = race.result
    name = settled.race_name or race.race_id
    surface = race.surface or "面不明"
    distance = f"{race.distance}m" if race.distance is not None else "距離不明"
    going = race.going or "馬場不明"
    race_class = race.race_class or "クラス不明"
    field = f"{race.field_size}頭" if race.field_size is not None else "頭数不明"
    print(
        f"\n--- {settled.race_date or '日付不明'} {settled.venue or '場不明'} "
        f"{name} ({surface}{distance} {race_class} {going} {field}) ---"
    )
    print(f"範囲内: {'はい' if race.in_scope else 'いいえ'}")
    print(f"確定オッズ: {'あり' if race.odds_final else 'なし'}")
    if race.warning:
        print(f"警告: {race.warning}")
    if not settled.results:
        print("着順: なし")
    for finisher in settled.results:
        print(_format_finisher(finisher))
    if settled.payouts:
        print("払戻: " + " / ".join(_format_payout(payout) for payout in settled.payouts))
    if settled.refunds:
        horses = "、".join(
            f"{number}番" for refund in settled.refunds for number in refund.horse_numbers
        )
        print(f"返還: {horses or '印字なし'}")


def cmd_trends(args):
    """Win rate, top-2, top-3, and ROI over settled history."""
    if args.today and (
        args.date
        or getattr(args, "meeting_date", None)
        or args.date_from
        or args.date_to
        or args.recent_meeting
        or args.as_of
    ):
        print("--today は Asia/Tokyo のその日だけです。ほかの日付と一緒には使えません")
        sys.exit(1)
    if (
        not args.today
        and not args.recent_meeting
        and not args.date
        and not getattr(args, "meeting_date", None)
        and not args.date_from
    ):
        print("--today か --date か --from か --recent-meeting を指定してください")
        sys.exit(1)
    if args.retries < 0:
        print("--retries は 0 以上の整数です")
        sys.exit(1)
    meeting_date = args.date or getattr(args, "meeting_date", None)
    if args.date and getattr(args, "meeting_date", None) and args.date != args.meeting_date:
        print("--date と開催日の引数が違います")
        sys.exit(1)
    venues = list(args.venue or [])
    if getattr(args, "meeting_venue", None):
        if args.meeting_venue not in venues:
            venues.append(args.meeting_venue)
    with _open_service(RaceService, args) as service:
        report = service.get_race_trends(
            venues=venues or None,
            surface=args.surface,
            distance=args.distance,
            race_class=args.race_class,
            going=args.going,
            on_date=None if args.today else _cli_date(meeting_date),
            date_from=_cli_date(args.date_from),
            date_to=_cli_date(args.date_to),
            recent_meeting=args.recent_meeting,
            as_of=_cli_date(args.as_of),
            today=args.today,
            request_timeout=args.timeout,
            retries=args.retries,
            concurrency=args.concurrency,
            time_budget=args.time_budget,
        )
    if args.json:
        print_json(report)
        return
    _print_trends(report)


def _print_trends(report: RaceTrendReport) -> None:
    print("\n=== レース傾向（確定結果の集計。予想の入力ではない） ===")
    print(f"モード: {report.mode}")
    print(f"レース数: {report.sample_size}  出走: {report.runner_sample_size}")
    if report.races_pending:
        print(f"未確定: {report.races_pending}")
    if report.included_races:
        print("集計に入れたレース:")
        for row in report.included_races:
            fetched = row.fetched_at.isoformat(timespec="seconds")
            print(f"  {row.race_id}  {row.source or 'ソースなし'}  {fetched}")
    if report.recent_meeting and report.recent_meeting.previous_meeting_date:
        print(
            f"当日: {report.recent_meeting.as_of}  "
            f"前開催日: {report.recent_meeting.previous_meeting_date}"
        )
    if report.source:
        print(f"ソース: {report.source}")
    print(f"計算時刻: {report.computed_at}")
    if report.fetched_at:
        print(f"取得時刻: {report.fetched_at}")
    elif report.fetched_at_min:
        print(f"取得時刻: {report.fetched_at_min} から {report.fetched_at_max}")
    if report.warning:
        print(f"警告: {report.warning}")
    if report.excluded:
        print("除外:")
        for item in report.excluded:
            print(f"  {item.race_id}: {item.reason}")
    combined = "（芝とダート）" if len(report.by_surface) > 1 else ""
    _print_trend_rows(f"人気{combined}", report.by_popularity, lambda row: row.band)
    _print_trend_rows(f"馬番{combined}", report.by_gate, lambda row: f"{row.horse_number}番")
    _print_trend_rows(f"枠{combined}", report.by_frame, lambda row: f"{row.bracket_number}枠")
    print(f"脚質の定義: {report.running_style_definition.position}")
    print(f"  逃げ: {report.running_style_definition.escape}")
    print(f"  先行: {report.running_style_definition.front_end}")
    print(f"  差し: {report.running_style_definition.mid_end}")
    print(f"  追込: {report.running_style_definition.closer}")
    _print_trend_rows(f"脚質{combined}", report.by_running_style, lambda row: row.label)
    if len(report.by_surface) > 1:
        for table in report.by_surface:
            _print_trend_rows(f"人気 {table.surface}", table.by_popularity, lambda row: row.band)
            _print_trend_rows(
                f"馬番 {table.surface}", table.by_gate, lambda row: f"{row.horse_number}番"
            )
            _print_trend_rows(
                f"枠 {table.surface}", table.by_frame, lambda row: f"{row.bracket_number}枠"
            )
            _print_trend_rows(
                f"脚質 {table.surface}", table.by_running_style, lambda row: row.label
            )
    _print_trend_rows(
        "騎手",
        report.by_jockey,
        lambda row: f"{row.jockey_name} {row.surface}",
    )
    _print_trend_rows(
        "父",
        report.by_sire,
        lambda row: f"{row.sire_name or row.sire_id or '父不明'} {row.surface}",
    )


def _print_trend_rows(title: str, rows: Sequence[Any], label: Callable[[Any], str]) -> None:
    print(f"\n--- {title} ---")
    if not rows:
        print("なし")
        return
    for row in rows:
        rates = _rate_text(row)
        warning = f" 警告: {row.warning}" if row.warning else ""
        print(f"{label(row)}  n={row.sample_size}  {rates}{warning}")


def _rate_text(row: TrendBucket) -> str:
    def _num(value: float | None) -> str:
        return "-" if value is None else f"{value:.4f}"

    return (
        f"勝 {_num(row.win_rate)} 連対 {_num(row.top2_rate)} "
        f"複勝率 {_num(row.top3_rate)} 単勝ROI {_num(row.win_roi)} "
        f"複勝ROI {_num(row.place_roi)}"
    )


def _prediction_store(args) -> PredictionStore:
    return PredictionStore(resolve_predictions_dir(getattr(args, "dir", None)))


def _read_prediction_text(file_name: str) -> str:
    if file_name == "-":
        return sys.stdin.read()
    path = Path(file_name)
    if not path.is_file():
        raise PredictionValidationError(f"prediction file not found: {file_name}")
    return path.read_text(encoding="utf-8")


def cmd_predictions_add(args):
    """Validate prediction records and append them. Duplicates are rejected."""
    store = _prediction_store(args)
    stored = store.add_text(_read_prediction_text(args.file))
    if args.json:
        print_json(stored)
        return
    for record in stored:
        day = date.fromisoformat(record["race"]["date"])
        print(f"追記 {record['record_id']} -> {store.path_for(day)}")


def cmd_predictions_show(args):
    """Print one meeting day's prediction records."""
    store = _prediction_store(args)
    shown = store.show(parse_meeting_date(args.date))
    if args.json:
        print_json(shown)
        return
    print(f"\n=== 予想記録 {shown['date']} ({len(shown['records'])}件) ===")
    if not shown["records"]:
        print("なし")
        return
    for record in shown["records"]:
        race = record["race"]
        result = record.get("result") or {}
        print(
            f"{record['record_id']} {race.get('venue') or ''} "
            f"{race.get('race_number')}R {record['run']['edition']} "
            f"result={result.get('status')}"
        )


def cmd_predictions_settle(args):
    """Fill pending results from the existing settled-race fetch. One fetch per race."""
    store = _prediction_store(args)
    day = parse_meeting_date(args.date)
    with _open_service(RaceService, args) as service:
        report = store.settle(day, lambda race_id: service.get_settled_race_result(race_id))
    if args.json:
        print_json(report)
        return
    print(f"\n=== 予想の精算 {report['date']} ===")
    print(f"確定にした記録: {len(report['settled'])}")
    for item in report["settled"]:
        print(f"  {item['record_id']}")
    print(f"未確定のまま: {len(report['pending'])}")
    for item in report["pending"]:
        phase = item["result_phase"] or "不明"
        warning = item["warning"] or ""
        print(f"  {item['record_id']} {phase} complete={item['complete']} {warning}".rstrip())


def _meeting_span(args) -> tuple[date, date]:
    start = parse_meeting_date(args.date_from)
    end = parse_meeting_date(args.date_to) if args.date_to else start
    if end < start:
        raise PredictionValidationError("date range ends before it starts")
    return start, end


def _odds_fetch_blocked(settled: SettledRaceResult) -> bool:
    """A refused result page stops the rest of the export. A 403 in the body does not."""
    if settled.http_status in {401, 403, 429}:
        return True
    if settled.login_required:
        return True
    return settled.blocked_reason in {"captcha", "challenge", "login", "http_403", "http_429"}


def _fetch_final_win_odds(args, race_ids: list[str]) -> FinalWinOdds:
    """Printed win odds from the result command. One fetch per race.

    Only a confirmed and complete result contributes a price. A payout is not
    a price. A transient failure leaves that race null and continues.
    401 / 403, login, captcha, and a challenge stop the remaining races.
    """
    bundle = FinalWinOdds()
    if not race_ids:
        return bundle
    with _open_service(RaceService, args) as service:
        for index, race_id in enumerate(race_ids):
            try:
                settled = service.get_settled_race_result(race_id)
            except Exception as exc:
                from backend.scrapers.jra_gate import raise_if_gate

                raise_if_gate(exc)
                logger.exception("final win odds fetch failed for %s", race_id)
                bundle.race_warning[race_id] = f"final win odds fetch failed for {race_id}"
                continue
            if _odds_fetch_blocked(settled):
                reason = (
                    f"stopped at {race_id}: {settled.warning or 'final win odds fetch was refused'}"
                )
                for rest in race_ids[index:]:
                    bundle.race_warning[rest] = reason
                return bundle
            if settled.result_phase != "confirmed" or not settled.complete:
                bundle.race_warning[race_id] = "final win odds require a confirmed complete race"
                continue
            prices: dict[int, float | None] = {}
            for row in settled.results:
                if row.horse_number is None:
                    continue
                prices[row.horse_number] = row.odds
            bundle.by_race[race_id] = prices
    return bundle


def cmd_predictions_export(args):
    """Export one row per horse per prediction run, plus calibration."""
    store = _prediction_store(args)
    start, end = _meeting_span(args)
    final_odds = None
    if args.fetch_final_odds:
        selected, _notes = select_for_edition(
            iter_meeting_records(store, start, end),
            args.edition,
        )
        final_odds = _fetch_final_win_odds(args, unique_race_ids(selected))
    report = export_backtest(
        store,
        start,
        end,
        bins=args.bins,
        edition=args.edition,
        final_win_odds=final_odds,
    )
    if args.format in {"csv", "jsonl"}:
        body = (
            rows_as_csv(report["rows"]) if args.format == "csv" else rows_as_jsonl(report["rows"])
        )
        if args.output:
            path = Path(args.output)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8", newline="\n")
            print(format_calibration(report))
            return
        sys.stdout.write(body)
        sys.stderr.write(format_calibration(report))
        return
    print_json(report)


def cmd_predictions_diff(args):
    """Compare the day-before and same-day editions of one meeting."""
    store = _prediction_store(args)
    report = diff_editions(store, parse_meeting_date(args.date), race_id=args.race)
    if args.json:
        print_json(report)
        return
    sys.stdout.write(format_diff(report))


def cmd_predictions_roi(args):
    """ROI and hit rate for settled bought bets."""
    store = _prediction_store(args)
    start, end = _meeting_span(args)
    report = roi_summary(
        store,
        start,
        end,
        by=args.by,
        odds_bands=args.odds_bands,
        edition=args.edition,
    )
    if args.format == "csv":
        sys.stdout.write(roi_as_csv(report))
        return
    if args.json or args.format == "json":
        print_json(report)
        return
    sys.stdout.write(format_roi(report))


def _apply_wait_policy(args: Any) -> None:
    """Waiting is off unless the command was given ``--wait-cooldown``."""
    if not getattr(args, "wait_cooldown", False):
        return
    minutes = getattr(args, "cooldown_max_wait", None)
    set_wait_policy(True, None if minutes is None else float(minutes) * 60.0)


def cmd_collect(args: Any) -> None:
    """開催の出馬表・馬・産駒道悪・オッズ・馬場・調教・確定結果を、ローカルの JSON に出す。"""
    from backend.scrapers.jra_results import JRAResultScraper
    from backend.services.collection_service import collect_meeting
    from backend.services.track_info_service import TrackInfoService
    from backend.utils.http_client import HTTPClient

    class _Live:
        def __init__(self) -> None:
            self.races = RaceService(snapshot_path=args.snapshot)
            self.tracks = TrackInfoService()

        def list_races(self, on: date, venue: str) -> list[str]:
            return [
                race.race_id for race in self.races.get_races_for_date(on) if race.venue == venue
            ]

        def card(self, race_id: str):
            return self.races.get_race_card(race_id, expect_date=args.on, expect_venue=args.venue)

        def odds(self, race_id: str):
            return self.races.get_race_odds(race_id)

        def track(self, on: date, venue: str):
            return self.tracks.get_track_info_from_jra(venue, race_date=on)

    now = datetime.now(TOKYO)
    results = JRAResultScraper()
    try:
        report, code = collect_meeting(
            args.on,
            args.venue,
            race_ids=[args.race_id] if args.race_id else None,
            snapshot_path=args.snapshot,
            source=_Live(),
            proof=None,
            fetch=HTTPClient(),
            now=now,
            as_of=args.as_of,
            results_source=results,
        )
    finally:
        results.close()
    if getattr(args, "proof", None):
        report.warnings.append("egress-proof は取得を許可しません")
    text = report.model_dump_json(indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    raise SystemExit(code)


def cmd_training(args: Any) -> None:
    """サブコマンドが無いときは使い方を出して終わる。"""
    if getattr(args, "training_command", None):
        return
    print(
        "使い方: python -m backend.cli training fetch RACE_ID、"
        "または training import --race-id RACE_ID --page FILE。"
        "取得の直前に、その回線で ASN を確かめる。保存した proof では送らない"
    )
    sys.exit(1)


def cmd_training_fetch(args: Any) -> None:
    """中間の調教を 1 回開く。送る直前に、このプロセスの回線で ASN を確かめる。"""
    from backend.scrapers.netkeiba_training import fetch_oikiri
    from backend.utils.http_client import HTTPClient

    now = datetime.now(TOKYO)
    result = fetch_oikiri(
        args.race_id,
        kai=args.kai,
        day_number=args.day,
        race_date=args.race_date,
        proof=None,
        fetch=HTTPClient(),
        now=now,
    )
    print_json({"status": result.status, "reason": result.reason, "horses": list(result.by_horse)})


def cmd_training_import(args: Any) -> None:
    """保存した HTML を解析する。ネットワークには出ない。"""
    from backend.scrapers.netkeiba_training import import_oikiri

    now = datetime.now(TOKYO)
    result = import_oikiri(
        args.race_id,
        Path(args.page),
        kai=args.kai,
        day_number=args.day,
        race_date=args.race_date,
        proof=None,
        now=now,
    )
    print_json(
        {
            "status": result.status,
            "reason": result.reason,
            "horses": {
                name: [row.model_dump(mode="json") for row in rows]
                for name, rows in result.by_horse.items()
            },
        }
    )


def cmd_egress(args: Any) -> None:
    """接続元の診断。ここで作った proof では netkeiba を送らない。"""
    from backend.utils.egress import check_self, check_trace_file
    from backend.utils.http_client import HTTPClient

    now = datetime.now(TOKYO)
    client = HTTPClient()
    trace_file = getattr(args, "trace_file", None)
    if trace_file:
        proof = check_trace_file(Path(trace_file), client, now=now)
    else:
        proof = check_self(client, now=now)
    if proof is None:
        print("egress: not_allowed")
        return
    org = proof.org or ""
    asn = "" if proof.asn is None else str(proof.asn)
    print(
        "egress: allowed "
        f"id={proof.id} asn={asn} org={org} country={proof.country} "
        f"matched_by={proof.matched_by} expires_at={proof.expires_at.isoformat()}"
    )


def cmd_host_state(args: Any) -> None:
    """Print the shared gate. A corrupt file is an error and is not rewritten."""
    gate = active_gate()
    try:
        view = describe_state(gate.snapshot())
    except GateStateError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    view["state_dir"] = str(gate.directory)
    if args.json:
        print_json(view)
        return
    print(f"state_dir: {view['state_dir']}")
    print(f"global_daily: {view['global_daily']} / {view['global_daily_cap']}")
    hosts = view["hosts"]
    if not hosts:
        print("hosts: none")
        return
    for name, host in hosts.items():
        print(
            f"{name}: status={host['status']} refusals={host['refusals']} "
            f"daily={host['daily']} hourly={host['hourly']} "
            f"next_attempt_at={host['next_attempt_at']}"
        )


def cmd_host_state_resume(args: Any) -> None:
    """Clear a stop only when ``--confirm`` was passed."""
    gate = active_gate()
    try:
        host = gate.resume(args.host, confirm=bool(args.confirm))
    except ResumeNotConfirmed:
        print("resume には --confirm が必要です。状態は変えていません。", file=sys.stderr)
        sys.exit(2)
    except UnknownHost:
        print(f"unknown host: {args.host}", file=sys.stderr)
        sys.exit(2)
    except GateStateError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    if args.json:
        print_json({"host": args.host, "status": host.get("status")})
        return
    print(f"{args.host}: {host.get('status')}")


def cmd_host_state_history(args: Any) -> None:
    """Print refusal, stop, and resume events."""
    gate = active_gate()
    try:
        rows = format_history(gate.history())
    except GateStateError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    if args.json:
        print_json(rows)
        return
    if not rows:
        print("記録はありません")
        return
    for row in rows:
        print(" ".join(f"{key}={value}" for key, value in row.items() if value is not None))


def cmd_venues(args):
    """Get venue schedules."""
    with _open_service(RaceService, args) as service:
        schedules = service.get_venue_schedules()
        if args.json:
            print_json(schedules)
            return

        print(f"\n=== 今週の開催競馬場 ({len(schedules)}場) ===\n")

        for schedule in schedules:
            dates_str = ", ".join(str(d) for d in schedule.dates)
            print(f"【{schedule.venue}】 {dates_str}")


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="競馬スクレイピングCLIツール",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="詳細ログを出力")
    parser.add_argument("--json", action="store_true", help="JSON形式で出力")

    subparsers = parser.add_subparsers(dest="command", help="コマンド")
    jra_flags = _jra_fetch_flags()

    race_id_parser = subparsers.add_parser(
        "race-id",
        help="日付と競馬場から JRA のレースIDを出す",
        description=(
            "その日の開催一覧（回・日）から race id を読む。日付の桁から回・日は作らない。"
            "例: race-id 2026-11-01 東京 11。"
            "競馬場とレース番号を省くとその日のレースを全部出す。"
            "JRA公式の 403・429・captcha・チャレンジは最大5回開き直す。401（ログイン画面）は再試行しない。"
            "無い id は null と warning。"
        ),
    )
    race_id_parser.add_argument("date", help="開催日。YYYY-MM-DD または YYYYMMDD")
    race_id_parser.add_argument(
        "venue", nargs="?", default=None, help="競馬場。省略するとその日の全場"
    )
    race_id_parser.add_argument(
        "race_number",
        nargs="?",
        type=int,
        default=None,
        help="レース番号。省略するとその場の全レース",
    )
    race_id_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    race_id_parser.set_defaults(func=cmd_race_id)

    races_parser = subparsers.add_parser(
        "races", help="今週のレース一覧を取得", parents=[jra_flags]
    )
    races_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    races_parser.set_defaults(func=cmd_races)

    card_parser = subparsers.add_parser(
        "card",
        parents=[jra_flags],
        help="出馬表を取得",
        description=(
            "出馬表。race.track_bias はページにある競馬場・芝/ダート・距離・馬場状態を写す。"
            "内外とペースは accessD/JRADB と JRA 馬場情報にそのラベルがあるときだけ。"
            "外回り・使用コース・芝の傷み・オッズからは作らず、無いときは null。"
            "各馬の status は entered / scratched（取消）/ excluded（除外）/ unknown。"
            "status_label はページの文字のまま。取得元は JRA の accessD。"
            "南関の race id は未対応で、ネットには出ない。"
            "馬場の不 は 不良、印字は track_condition_raw。"
        ),
    )
    card_parser.add_argument("race_id", help="レースID。南関は年+場コード+月日+R")
    _add_circuit(card_parser)
    card_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    _add_id_check(card_parser)
    card_parser.set_defaults(func=cmd_race_card)

    horse_parser = subparsers.add_parser(
        "horse",
        help="競走馬の近走・血統・馬別成績（スナップショット。確定した今走ではない）",
        description=(
            "10桁の登録番号で、収集用スナップショットの近走・血統・馬別成績を出す。"
            "脚質は近走の通過順から集計する。調教は競馬ブックと speedkeiba からは取らない。"
            "当日のトラックバイアスは出さない（開催日が無いので accessD/JRADB を開かず、warning 付きの null）。"
            "最終確定日より後は蓄積した確定結果と、渡した出馬表が無いので馬柱は付かない。"
            "スナップショットが無いときは "
            "horse page is not supported until the JRA horse page is added "
            "に datalab_unavailable の理由を足して終わる。ネットには出ない。"
            "パスは --snapshot、環境変数 HRP_DATALAB_SNAPSHOT、"
            "state_dir/datalab/snapshot.sqlite の順。"
        ),
    )
    horse_parser.add_argument("horse_id", help="10桁の登録番号")
    horse_parser.add_argument(
        "--as-of",
        dest="as_of",
        type=_iso_date,
        default=None,
        help="この日より前の走だけ（YYYY-MM-DD）",
    )
    horse_parser.add_argument("--snapshot", default=None, help="スナップショットのパス")
    horse_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    horse_parser.set_defaults(func=cmd_horse)

    datalab_parser = subparsers.add_parser(
        "datalab",
        help="スナップショットと蓄積の状態",
    )
    datalab_sub = datalab_parser.add_subparsers(dest="datalab_command")
    datalab_status = datalab_sub.add_parser(
        "status",
        help="スナップショットの確定日、蓄積、仮置きの未確定 ID。実 DB は開かない",
    )
    datalab_status.add_argument("--snapshot", default=None, help="スナップショットのパス")
    datalab_status.add_argument(
        "--date", dest="on_date", type=_iso_date, default=None, help="days_behind の対象日"
    )
    datalab_status.add_argument("--json", action="store_true", help="JSON形式で出力")
    datalab_status.set_defaults(func=cmd_datalab_status)
    datalab_backfill = datalab_sub.add_parser(
        "backfill",
        help="results_as_of より後の確定結果を日単位で蓄積する。上限内で分割する",
    )
    datalab_backfill.add_argument("--until", type=_iso_date, required=True, help="この日まで。含む")
    datalab_backfill.add_argument(
        "--max-days",
        type=int,
        default=1,
        help="1回に取りに行く開催日数。既定 1。蓄積済みの日は飛ばす",
    )
    datalab_backfill.add_argument("--snapshot", default=None, help="スナップショットのパス")
    datalab_backfill.add_argument("--as-of", type=_iso_date, default=None, help="この日以降は取らない")
    datalab_backfill.add_argument("--json", action="store_true", help="JSON形式で出力")
    datalab_backfill.set_defaults(func=cmd_datalab_backfill)
    datalab_export = datalab_sub.add_parser(
        "export-annual",
        help="確定レースの年次解析 CSV 4 種と manifest.json を書く。外部通信はしない",
    )
    datalab_export.add_argument("--year", type=int, default=None, help="対象年。YYYY")
    datalab_export.add_argument(
        "--from-year", dest="from_year", type=int, default=None, help="開始年。含む"
    )
    datalab_export.add_argument(
        "--to-year", dest="to_year", type=int, default=None, help="終了年。含む"
    )
    datalab_export.add_argument(
        "--out-dir", required=True, help="出力先。年ごとのサブフォルダを作る"
    )
    datalab_export.add_argument(
        "--db",
        default=None,
        help="読み取り専用で開く jvdata.db。省略時は固定パス。immutable=1 は使わない",
    )
    datalab_export.add_argument(
        "--gzip",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="CSV を .csv.gz にする。既定はオン。Drive の 100 MB 上限向け",
    )
    datalab_export.add_argument("--bom", action="store_true", help="UTF-8 BOM を付ける")
    datalab_export.add_argument("--json", action="store_true", help="JSON形式で出力")
    datalab_export.set_defaults(func=cmd_datalab_export_annual)
    datalab_parser.set_defaults(func=cmd_datalab)

    courses_parser = subparsers.add_parser("courses", help="コース情報を取得")
    courses_parser.add_argument("--venue", "-V", help="競馬場名")
    courses_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    courses_parser.set_defaults(func=cmd_courses)

    venues_parser = subparsers.add_parser("venues", help="開催競馬場を取得")
    venues_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    venues_parser.set_defaults(func=cmd_venues)

    track_parser = subparsers.add_parser("track", help="馬場情報を取得", parents=[jra_flags])
    track_parser.add_argument("--venue", "-V", help="競馬場名 (例: 中山)。南関は --race-id")
    track_parser.add_argument(
        "--race-id",
        dest="race_id",
        default=None,
        help="南関の race_id。馬場はレース見出し（馬場:不 など）から読む",
    )
    _add_circuit(track_parser)
    track_parser.add_argument("--date", help="日付 YYYYMMDD (netkeiba)")
    track_parser.add_argument(
        "--merge", action="store_true", help="JRAとnetkeibaのデータを統合する"
    )
    track_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    track_parser.add_argument(
        "--wait-fresh",
        action="store_true",
        help="今日の開催で測定日がそれより前のときだけ取り直す。401（ログイン画面）は再試行しない",
    )
    track_parser.add_argument(
        "--retry-interval",
        type=_finite_arg("retry_interval"),
        default=60,
        help="再取得の間隔（秒）。0以上の有限値。60秒未満は60秒にする",
    )
    track_parser.add_argument(
        "--max-wait",
        type=_finite_arg("max_wait"),
        default=600,
        help="待ちの上限（秒）。0以上の有限値",
    )
    track_parser.set_defaults(func=cmd_track)

    result_parser = subparsers.add_parser(
        "result",
        parents=[jra_flags],
        help="確定した1レースの着順と払戻を取得（馬の近走成績ではない）",
        description=(
            "確定した1レースの全頭の着順と払戻。マーク×着順の事後ログ用。"
            "取消・除外・中止・失格は rank を null のまま status で区別する。"
            "cli horse の近走成績ではなく、レース前の期待値の入力に混ぜない。"
            "results_as_of 以前はスナップショット、以後は蓄積と、無いときだけ JRA の accessS。"
            "払戻も同じ取得元。南関の race id は未対応。"
            "枠連・枠単・馬単・3連単は表が同じ形ならそのまま載せる。"
        ),
    )
    result_parser.add_argument("race_id", help="レースID。南関は年+場コード+月日+R")
    _add_circuit(result_parser)
    result_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    result_parser.add_argument(
        "--wait-complete",
        action="store_true",
        help="着順が出走頭数に揃うまで取り直す。401（ログイン画面）は再試行しない",
    )
    result_parser.add_argument(
        "--retry-interval",
        type=_finite_arg("retry_interval"),
        default=60,
        help="再取得の間隔（秒）。0以上の有限値。60秒未満は60秒にする",
    )
    result_parser.add_argument(
        "--max-wait",
        type=_finite_arg("max_wait"),
        default=600,
        help="待ちの上限（秒）。0以上の有限値",
    )
    _add_id_check(result_parser)
    result_parser.add_argument("--snapshot", default=None, help="スナップショットのパス")
    result_parser.add_argument("--as-of", type=_iso_date, default=None, help="この日以降の確定結果は見ない")
    result_parser.set_defaults(func=cmd_result)

    odds_parser = subparsers.add_parser(
        "odds",
        parents=[jra_flags],
        help="単勝・ワイド・馬連・三連複のオッズを取得",
        description=(
            "単勝・複勝・ワイド・馬連・三連複のオッズ引用。取得元は JRA公式の accessO。"
            "encoding は utf-8。combination は ASCII の馬番（1、3-7、1-2-5）。"
            "取れないレースは status=unavailable、reason は odds_unavailable、"
            "warning は予想を見送り。"
            "直近開催より前の最終オッズは final_odds_unavailable。"
            "JRA公式の 403・429・captcha・チャレンジは 5・10・20・40・60 分で最大5回開き直す。"
            "401（ログイン画面）は再試行しない。User-Agent の差し替えや captcha の解決はしない。"
            "odds_phase は forecast（予想オッズ）、provisional（前日暫定）、"
            "live（発売中）、final（確定）。is_official_market は live と final だけ true。"
            "価格は作らない。ページが ---- または 取消 の行は odds を null のまま残す。"
            "取消・除外の馬番は non_runners。prefer は kind を書き換えない。"
            "prefer=live で市場が無いとき yoso へは自動で切り替えない。"
        ),
    )
    odds_parser.add_argument("race_id", help="レースID")
    odds_parser.add_argument(
        "--bet-types",
        default="win",
        help=(
            "馬券種（カンマ区切り。win、wide、umaren、sanrenpuku）。"
            "応答の encoding は utf-8、race_phase は pre か post。"
            "prefer=live で取れないとき yoso へは切り替えない"
        ),
    )
    odds_parser.add_argument(
        "--prefer",
        default="live",
        choices=["live", "yoso"],
        help="優先する種別。kind は書き換えない。live が無いとき yoso は明示して取る",
    )
    odds_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    _add_id_check(odds_parser)
    odds_parser.set_defaults(func=cmd_odds)

    final_odds_parser = subparsers.add_parser(
        "final-odds",
        parents=[jra_flags],
        help="過去レースのワイド・馬連・三連複の確定オッズを取得",
        description=(
            "過去レースの確定したワイド・馬連・三連複。"
            "encoding は utf-8。combination は ASCII の馬番（3-7、1-2-5）。"
            "ワイドは odds_min と odds_max。馬連と三連複は単一の odds。"
            "人気がページにあれば popularity。source と fetched_at（+09:00）。"
            "race_phase は確定オッズを載せたとき post。result_phase は着順の局面。"
            "確定かつ complete のときだけ odds_final。それ以外は quotes が空で warning。"
            "同じ条件のとき、依頼した馬券種の確定払戻を payouts に載せる。"
            "ページに無い馬券種は入れず warning。価格も払戻も作らない。"
            "403・ログイン・captcha で取得を止める。"
        ),
    )
    final_odds_parser.add_argument("race_id", help="レースID")
    final_odds_parser.add_argument(
        "--bet-types",
        default="wide,umaren,sanrenpuku",
        help="馬券種（カンマ区切り。wide、umaren、sanrenpuku）",
    )
    final_odds_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    _add_id_check(final_odds_parser)
    final_odds_parser.set_defaults(func=cmd_final_odds)

    history_parser = subparsers.add_parser(
        "history",
        parents=[jra_flags],
        help="過去の平地レースの確定オッズ・払戻・全着順を取得する",
        description=(
            "EV のバックテスト用。2025年以降の JRA 平地が対象。"
            "race_id、または --date / --from と --to。"
            "確定オッズはページが確定オッズと出すか、レース後のページのときだけ。"
            "発売中のオッズは確定にしない。欠測は null と警告。"
            "日付の範囲は1レースずつ、間隔を空け、ページはローカルにキャッシュする。"
            "結果ページか開催一覧の 403 とログイン画面で止める。同じ実行では再試行しない。"
            "再実行はキャッシュ済みのレースを取り直さず、止めたレースから続ける。"
            "--resume-from はそれより前をキャッシュだけにする。"
            "--venue で競馬場を絞る。--priority-venues は東京・京都・中山・阪神。"
            "--flat-only が既定。障害は --no-flat-only。"
            "--export jsonl か csv は芝・ダートで校正できる形。"
        ),
    )
    history_parser.add_argument("race_id", nargs="?", help="レースID")
    history_parser.add_argument("--date", help="その日だけ。YYYYMMDD または YYYY-MM-DD")
    history_parser.add_argument(
        "--from", dest="date_from", help="開始日。YYYYMMDD または YYYY-MM-DD"
    )
    history_parser.add_argument(
        "--to", dest="date_to", help="終了日。含む。YYYYMMDD または YYYY-MM-DD"
    )
    history_parser.add_argument(
        "--venue",
        action="append",
        help="競馬場。繰り返す。優先は東京、京都、中山、阪神",
    )
    history_parser.add_argument(
        "--priority-venues",
        action="store_true",
        help="東京・京都・中山・阪神だけ",
    )
    history_parser.add_argument(
        "--flat-only",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="障害を除く（既定）。--no-flat-only で障害も残す",
    )
    history_parser.add_argument(
        "--resume-from",
        help="このレースIDからネットワークを開く。それより前はキャッシュだけ",
    )
    history_parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="日付範囲でレースとレースのあいだに待つ秒数",
    )
    history_parser.add_argument(
        "--export",
        choices=["jsonl", "csv"],
        help="jsonl は1レース1行。csv は馬ごとの行と、芝・ダート別のファイル",
    )
    history_parser.add_argument(
        "--output",
        help="書き出し先。既定は backend/csv_output/historical",
    )
    history_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    history_parser.add_argument("--snapshot", default=None, help="スナップショットのパス")
    history_parser.add_argument("--as-of", type=_iso_date, default=None, help="この日以降の確定結果は見ない")
    history_parser.set_defaults(func=cmd_history)

    trends_parser = subparsers.add_parser(
        "trends",
        parents=[jra_flags],
        help="確定レースの人気・枠・脚質・騎手・父の勝率と回収を集計する",
        description=(
            "history の確定着順・確定オッズ・払戻と、ローカルキャッシュから集計する。"
            "人気帯、馬番、枠、脚質、騎手、父。surface を付けないときは人気・馬番・枠・脚質を"
            "芝とダートに分け、合わせた表も出す。騎手と父も面を分けて出す。"
            "脚質は通過順の最初の数字と頭数の三等分。4コーナーは使わない。"
            "少ない標本も sample_size 付きで残す。計算できない値は null と warning。"
            "入れるのは result_phase が confirmed かつ complete が true のレースだけ。"
            "未確定は races_pending に数え、着順は作らない。"
            "JRA公式の 403・429・captcha・チャレンジは 5・10・20・40・60 分の間隔で最大5回、"
            "同じリクエストを開き直す。5回失敗したらサイト全体を停止し、"
            "host-state resume <host> --confirm まで再開しない。"
            "JRA以外（netkeiba を含む）は初回で停止。401（ログイン画面）は再試行しない。"
            "User-Agent の差し替えや captcha の解決はしない。"
            "--today は今日（Asia/Tokyo）の1日。--date もその開催日だけ。"
            "未確定の accessS はキャッシュから返さない。"
            "--recent-meeting は当日の確定と、同じ競馬場の前開催日だけ。"
        ),
    )
    trends_parser.add_argument(
        "--today",
        action="store_true",
        help="開催日は今日（Asia/Tokyo）だけ。ほかの日付と一緒には使えない",
    )
    trends_parser.add_argument("--date", help="その日だけ。YYYYMMDD または YYYY-MM-DD")
    trends_parser.add_argument(
        "--from", dest="date_from", help="開始日。YYYYMMDD または YYYY-MM-DD"
    )
    trends_parser.add_argument(
        "--to", dest="date_to", help="終了日。含む。YYYYMMDD または YYYY-MM-DD"
    )
    trends_parser.add_argument("--venue", action="append", help="競馬場。繰り返す")
    trends_parser.add_argument("--surface", choices=["芝", "ダート"], help="芝またはダート")
    trends_parser.add_argument("--distance", type=int, help="距離 (m)")
    trends_parser.add_argument("--class", dest="race_class", help="クラス。印字との一致")
    trends_parser.add_argument("--going", choices=["良", "稍重", "重", "不良"], help="馬場状態")
    trends_parser.add_argument(
        "--recent-meeting",
        action="store_true",
        help="当日の確定レースと、同じ競馬場の前開催日だけ",
    )
    trends_parser.add_argument(
        "--as-of",
        help="recent meeting の当日。YYYYMMDD または YYYY-MM-DD。無ければ今日（Asia/Tokyo）",
    )
    trends_parser.add_argument(
        "meeting_date",
        nargs="?",
        help="開催日。YYYYMMDD または YYYY-MM-DD。--date と同じ",
    )
    trends_parser.add_argument(
        "meeting_venue",
        nargs="?",
        help="競馬場。--venue と同じ。例: trends 20261018 東京",
    )
    trends_parser.add_argument(
        "--timeout",
        type=_finite_arg("timeout"),
        default=20,
        help="1リクエストの待ち秒数。既定 20。403 の回避には使わない",
    )
    trends_parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help=(
            "タイムアウト・5xx・接続断だけ再試行する回数。"
            "JRA公式の 403・429・captcha・チャレンジは 5・10・20・40・60 分の間隔で最大5回開き直す。"
            "5回失敗したらサイト全体を停止し、host-state resume <host> --confirm まで再開しない。"
            "JRA以外（netkeiba を含む）は初回で停止。401（ログイン画面）は再試行しない。"
            "User-Agent の差し替えや captcha の解決はしない"
        ),
    )
    trends_parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="同時に進めるレース数の上限（1から4）。共有セッションなので取得は1本ずつ",
    )
    trends_parser.add_argument(
        "--time-budget",
        type=_finite_arg("time_budget"),
        default=None,
        help="全体の秒数。超えたら取得済みの集計を返し、残りは warning。省略すると上限なし",
    )
    trends_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    trends_parser.set_defaults(func=cmd_trends)

    predictions_parser = subparsers.add_parser(
        "predictions",
        help="予想記録の保存と、確定結果への精算",
        description=(
            "EV が書いた予想を開催日ごとの JSONL に残す。"
            "確率、期待値、買うかどうか、金額、rules の中身はこのコマンドでは計算しない。"
            "settle は既存の確定結果の取得が confirmed かつ complete のときだけ result を埋める。"
            "それ以外は行を変えず、報告する。401（ログイン画面）は再試行しない。"
            "export は馬ごとの確率・予想時オッズ・着順・勝敗。確定オッズは --fetch-final-odds のときだけ。"
            "diff は前日と当日。roi は的中率と回収。欠測は null と warning。金額は作らない。"
        ),
    )
    pred_sub = predictions_parser.add_subparsers(dest="predictions_command", required=True)

    def _prediction_flags(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--dir",
            help="JSONL のディレクトリ。無ければ HRP_PREDICTIONS_DIR、それも無ければ ./predictions",
        )
        target.add_argument("--json", action="store_true", help="JSON形式で出力")

    add_parser = pred_sub.add_parser(
        "add",
        help="検証して追記する。同じ record_id は拒否する",
    )
    add_parser.add_argument("file", help="JSON、JSON配列、または JSONL。- は標準入力")
    _prediction_flags(add_parser)
    add_parser.set_defaults(func=cmd_predictions_add)

    show_parser = pred_sub.add_parser("show", help="開催日の予想記録を表示する")
    show_parser.add_argument("--date", required=True, help="YYYYMMDD または YYYY-MM-DD")
    _prediction_flags(show_parser)
    show_parser.set_defaults(func=cmd_predictions_show)

    settle_parser = pred_sub.add_parser(
        "settle",
        parents=[jra_flags],
        help="確定かつ complete のレースだけ result を埋める",
    )
    settle_parser.add_argument("--date", required=True, help="YYYYMMDD または YYYY-MM-DD")
    _prediction_flags(settle_parser)
    settle_parser.set_defaults(func=cmd_predictions_settle)

    export_parser = pred_sub.add_parser(
        "export",
        parents=[jra_flags],
        help="馬ごとの予想と着順を CSV または JSONL で出す。校正表も付ける",
        description=(
            "1予想・1頭が1行。推定勝率、予想時の単勝オッズ、確定単勝オッズ、着順、勝敗、"
            "開催日・競馬場・芝/ダート・距離・馬場・頭数。"
            "着順と勝敗は settle 済みの result だけ。未精算は null。"
            "確定単勝オッズは --fetch-final-odds のとき、result と同じ確定結果の印字だけ。"
            "confirmed かつ complete でないとき、払戻からは作らない。"
            "取得の例外はそのレースだけ null。401 / 403・ログイン・captcha・チャレンジは残りを止める。"
            "--edition の既定 final は、レースごとに当日があればその最新、無ければ前日の最新。"
            "同じ edition が複数あるときは最新の run_at だけ。"
            "--format csv または jsonl の標準出力はその本文。--json は無視する。"
            "校正表は確率帯の件数・平均予測・実勝率、Brier、対数損失。"
            "勝敗か勝率が null の行は校正に入れない。"
        ),
    )
    export_parser.add_argument(
        "--from", dest="date_from", required=True, help="開始日。YYYYMMDD または YYYY-MM-DD"
    )
    export_parser.add_argument("--to", dest="date_to", help="終了日。含む。省略すると開始日だけ")
    export_parser.add_argument(
        "--edition",
        choices=["day_before", "pre_post_30m", "pre_post_45m", "final"],
        default="final",
        help=(
            "使う予想。既定 final は当日（pre_post_30m か pre_post_45m）の最新、"
            "無ければ前日の最新。同じ edition は最新の run_at だけ"
        ),
    )
    export_parser.add_argument(
        "--format",
        choices=["csv", "jsonl"],
        help="馬の行を標準出力にする。csv の空欄は null。jsonl は null。このとき --json は無視する",
    )
    export_parser.add_argument("--output", help="--format の書き出し先。省略すると標準出力")
    export_parser.add_argument(
        "--bins",
        type=int,
        default=10,
        help="校正の等幅の確率帯。1 から 100。既定は 10",
    )
    export_parser.add_argument(
        "--fetch-final-odds",
        action="store_true",
        help="確定かつ complete の結果ページに印字された単勝オッズを付ける。払戻からは作らない",
    )
    _prediction_flags(export_parser)
    export_parser.set_defaults(func=cmd_predictions_export)

    diff_parser = pred_sub.add_parser(
        "diff",
        help="同じレースの前日と当日の予想を比べる",
        description=(
            "record_id は race_id、edition、run_at。"
            "前日は day_before の最新。当日は pre_post_30m か pre_post_45m のうち run_at が新しい方。"
            "確率、能力印、買い目印、馬券の差。"
            "精算済みなら二つの収支の差。未精算の収支は null。"
            "片方しか無いレースは unpaired。"
        ),
    )
    diff_parser.add_argument("date", help="開催日。YYYYMMDD または YYYY-MM-DD")
    diff_parser.add_argument("--race", help="12桁の race_id。省略するとその日の全レース")
    _prediction_flags(diff_parser)
    diff_parser.set_defaults(func=cmd_predictions_diff)

    roi_parser = pred_sub.add_parser(
        "roi",
        help="的中率と回収を日・馬券種・芝ダート・オッズ帯で集計する",
        description=(
            "bought だけ。reference は入れない。"
            "返還は賭け金と払戻の両方に入り、的中率の分母からは外す。"
            "ワイドは単一オッズが無いのでオッズ帯は null。"
            "未精算、賭け金、払戻が無い行は集計せず warning。"
            "ROI は払戻 / 賭け金 - 1。小数4桁。0 が元返し。"
            "--edition の既定 final はレースごとに当日の最新、無ければ前日の最新。"
            "前日と当日を足さない。--format csv のとき --json は無視する。"
        ),
    )
    roi_parser.add_argument(
        "--from", dest="date_from", required=True, help="開始日。YYYYMMDD または YYYY-MM-DD"
    )
    roi_parser.add_argument("--to", dest="date_to", help="終了日。含む。省略すると開始日だけ")
    roi_parser.add_argument(
        "--edition",
        choices=["day_before", "pre_post_30m", "pre_post_45m", "final"],
        default="final",
        help="使う予想。既定 final は当日の最新、無ければ前日の最新。同じ edition は最新だけ",
    )
    roi_parser.add_argument(
        "--by",
        default="day,bet_type,surface,odds_band",
        help="集計キー。カンマ区切り。day、bet_type、surface、odds_band",
    )
    roi_parser.add_argument(
        "--odds-bands",
        help="オッズ帯の境界。カンマ区切りの増加する正の数。既定は 1,3,5,10,20,50,100",
    )
    roi_parser.add_argument(
        "--format",
        choices=["table", "csv", "json"],
        default="table",
        help="table は見出し。csv は標準出力がその本文で --json は無視する。json は --json と同じ",
    )
    _prediction_flags(roi_parser)
    roi_parser.set_defaults(func=cmd_predictions_roi)

    egress_parser = subparsers.add_parser(
        "egress-check",
        help="接続元の診断。取得は許可しない。出口は変えず、IP は残さない",
    )
    egress_mode = egress_parser.add_mutually_exclusive_group(required=True)
    egress_mode.add_argument("--self", action="store_true", help="この環境の出口を見る")
    egress_mode.add_argument(
        "--from-browser-trace",
        dest="trace_file",
        help="保存した trace の診断だけ。取得には使えない",
    )
    egress_parser.set_defaults(func=cmd_egress)

    collect_parser = subparsers.add_parser(
        "collect",
        help="開催の出馬表・馬・産駒道悪・オッズ・馬場・調教を集める。Drive には書かない",
    )
    collect_parser.add_argument("--date", dest="on", type=date.fromisoformat, required=True)
    collect_parser.add_argument("--venue", required=True)
    collect_parser.add_argument("--race-id", default=None)
    collect_parser.add_argument("--snapshot", default=None)
    collect_parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    collect_parser.add_argument("--out", default=None, help="ローカルの JSON。Drive には書かない")
    collect_parser.add_argument("--egress-proof", dest="proof", default=None)
    collect_parser.set_defaults(func=cmd_collect)

    training_parser = subparsers.add_parser(
        "training",
        help="調教。netkeiba は接続元が許可されたときだけ",
    )
    training_sub = training_parser.add_subparsers(dest="training_command")
    training_fetch = training_sub.add_parser("fetch", help="中間の調教を 1 回開く")
    training_fetch.add_argument("race_id")
    training_fetch.add_argument("--kai", type=int, default=None)
    training_fetch.add_argument("--day", type=int, default=None)
    training_fetch.add_argument("--date", dest="race_date", type=date.fromisoformat, default=None)
    training_fetch.add_argument("--egress-proof", dest="proof", default=None)
    training_fetch.set_defaults(func=cmd_training_fetch)
    training_import = training_sub.add_parser("import", help="保存した HTML を解析する")
    training_import.add_argument("--race-id", required=True)
    training_import.add_argument("--page", required=True)
    training_import.add_argument("--kai", type=int, default=None)
    training_import.add_argument("--day", type=int, default=None)
    training_import.add_argument("--date", dest="race_date", type=date.fromisoformat, default=None)
    training_import.add_argument("--egress-proof", dest="proof", default=None)
    training_import.set_defaults(func=cmd_training_import)
    training_parser.set_defaults(func=cmd_training)

    host_parser = subparsers.add_parser(
        "host-state",
        help="共有ゲートの状態を表示し、止めたホストを手動で再開する",
        description=(
            "状態は $HRP_STATE_DIR（既定 ~/.local/state/horse_racing_prediction）の gate.json。"
            "host-state は表示。host-state history は拒否と再開の記録。"
            "host-state resume <host> --confirm だけが stopped を解除する。"
            "host は jra、netkeiba、egress-check。"
        ),
    )
    host_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    host_sub = host_parser.add_subparsers(dest="host_state_command")
    host_parser.set_defaults(func=cmd_host_state)
    resume_parser = host_sub.add_parser(
        "resume",
        help="止めたホストを手動で再開する",
    )
    resume_parser.add_argument("host", help="jra、netkeiba、egress-check")
    resume_parser.add_argument(
        "--confirm",
        action="store_true",
        help="この指定が無いと状態は変えない",
    )
    resume_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    resume_parser.set_defaults(func=cmd_host_state_resume)
    history_parser = host_sub.add_parser("history", help="拒否・停止・再開の記録を表示する")
    history_parser.add_argument("--json", action="store_true", help="JSON形式で出力")
    history_parser.set_defaults(func=cmd_host_state_history)

    args = parser.parse_args()

    setup_logging(args.verbose)
    _apply_wait_policy(args)

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\n中断しました")
        sys.exit(1)
    except HostCooldown as cooldown:
        when = datetime.fromtimestamp(cooldown.next_attempt_at, TOKYO).isoformat()
        print(
            f"jra_cooldown: host={cooldown.host} next_attempt_at={when}",
            file=sys.stderr,
        )
        sys.exit(3)
    except HostStopped as stopped:
        print(f"stopped: host={stopped.host} {stopped.stop_reason}", file=sys.stderr)
        sys.exit(1)
    except (PolicyViolation, CapExceeded, GateStateError) as blocked:
        print(str(blocked), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        logger.error(f"エラーが発生しました: {e}")
        if args.verbose:
            raise
        sys.exit(1)


if __name__ == "__main__":
    main()
