"""S0 で確定するまで仮置きする値。ここ以外にコード表や小数桁を書かない。

``python -m backend.datalab.provisional`` は Markdown の一覧を出す。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

# テストが値を差し替える。本番の確定フラグは ITEMS のまま。
_OVERRIDES: dict[str, Any] = {}


@dataclass(frozen=True)
class ProvisionalItem:
    """仮置き 1 件。``confirmed`` が False の間は S0 の未確定として扱う。"""

    id: str
    content: str
    s0_check: str
    value: Any
    confirmed: bool
    affects: str


def _track(surface: str, direction: str | None) -> dict[str, str | None]:
    return {"surface": surface, "direction": direction}


# トラックコード → 芝/ダート/障害と回り。S0 の出現と中京11R（コード 23・ダート）は
# 帯の分け方と矛盾しないが、回り（左/右/直線）はレース名と照合していない。
_TRACK: dict[str, dict[str, str | None]] = {}
_TRACK["10"] = _track("芝", "直線")
for _code in ("11", "12", "13", "14", "15", "16"):
    _TRACK[_code] = _track("芝", "左")
for _code in ("17", "18", "19", "20", "21", "22"):
    _TRACK[_code] = _track("芝", "右")
for _code in ("23", "25", "27"):
    _TRACK[_code] = _track("ダート", "左")
for _code in ("24", "26", "28"):
    _TRACK[_code] = _track("ダート", "右")
_TRACK["29"] = _track("ダート", "直線")
for _code in ("51", "52", "53", "54", "55", "56", "57", "58", "59"):
    _TRACK[_code] = _track("障害", None)


ITEMS: tuple[ProvisionalItem, ...] = (
    ProvisionalItem(
        id="P1",
        content="確定結果として読む data_kubun",
        s0_check="data_kubun 分布（直近28日）と 12/5・12/6 の未確定",
        value=["7"],
        confirmed=True,
        affects="is_confirmed_data_kubun, result_boundaries",
    ),
    ProvisionalItem(
        id="P2",
        content="単勝オッズは整数を10で割る。0011〜9999（1.1〜999.9）。全0は未設定",
        s0_check="1着の SE 単勝オッズが払戻÷100および odds1_tansho と一致（2024〜11/30、全0は514/139134）",
        value={"divisor": 10, "max_raw": 9999, "min_raw": 11, "unset_if_all_zero": True},
        confirmed=True,
        affects="parse_win_odds",
    ),
    ProvisionalItem(
        id="P3",
        content="走破タイムは MSST。後3F は3桁÷10。レースの後4F は RA の kohan_4f÷10（SE の後4F は使わない）。タイム差は符号付き3桁÷10",
        s0_check="RA のラップ合計が1着の走破タイムと一致。SE の後4F は確定行がすべて 000",
        value={
            "kohan_3f_digits": 3,
            "kohan_3f_divisor": 10,
            "kohan_4f_digits": 3,
            "kohan_4f_divisor": 10,
            "soha_indexes": {
                "minutes": [0, 1],
                "seconds": [1, 3],
                "tenths": [3, 4],
                "width": 4,
            },
            "race_kohan_4f_source": "ra",
            "se_kohan_4f": "unused",
            "soha_time": "MSST",
            "time_sa_digits": 3,
            "time_sa_divisor": 10,
        },
        confirmed=True,
        affects="parse_time, parse_last_3f, parse_last_4f, parse_time_sa",
    ),
    ProvisionalItem(
        id="P4",
        content="斤量は10で割ったkg（490〜650）。馬体重はkg（342以上999未満。999以上は異常）。増減は符号と差",
        s0_check="確定行の斤量 490〜650、馬体重 342〜999。999 は異常値",
        value={
            "body_weight_max_exclusive": 999,
            "body_weight_min": 342,
            "futan_divisor": 10,
            "futan_max": 650,
            "futan_min": 490,
            "zogen_sign": {"+": 1, "-": -1, "＋": 1, "－": -1},
        },
        confirmed=True,
        affects="parse_weight_carried, parse_body_weight, parse_body_weight_diff",
    ),
    ProvisionalItem(
        id="P5",
        content="未抹消は massho_kubun が 0。未抹消、または最終確定日からこの年数以内に出走した馬を現役として出す",
        s0_check="massho_kubun の分布（0 が少数、1 が大多数）",
        value={"active_code": "0", "include_if_ran_within_years": 2, "retired_code": "1"},
        confirmed=True,
        affects="is_active_horse",
    ),
    ProvisionalItem(
        id="P6",
        content="トラックコードから芝/ダート/障害と回り。芝10〜22、ダ23〜29、障51〜59。表に無いコードは使わない",
        s0_check="確定レースに出たのは 10,11,12,17,18,20,21,23,24,51〜57,59。帯の分け方と矛盾しない",
        value=_TRACK,
        confirmed=True,
        affects="track_parts",
    ),
    ProvisionalItem(
        id="P7",
        content="馬場は1良・2稍重・3重・4不良。芝は芝列、ダートはダ列、障害は芝列。0は未設定。天候は1〜6",
        s0_check="確定レース140529件。芝は芝列だけ、ダートはダ列だけ。障害は芝列で判定",
        value={
            "going": {"1": "良", "2": "稍重", "3": "重", "4": "不良"},
            "jump_uses": "shiba",
            "sex": {"1": "牡", "2": "牝", "3": "セ"},
            "weather": {"1": "晴", "2": "曇", "3": "雨", "4": "小雨", "5": "雪", "6": "小雪"},
        },
        confirmed=True,
        affects="going_name, going_for_surface, weather_name, sex_name",
    ),
    ProvisionalItem(
        id="P8",
        content="異常区分。count は着順で数える、skip は出走に数えない、unplaced は着外",
        s0_check="kyosoba_master2 の通算との照合",
        value={
            "aliases": {"出走取消": "1", "競走中止": "3", "競走除外": "2"},
            "disposition": {
                "0": "count",
                "1": "skip",
                "2": "skip",
                "3": "unplaced",
                "4": "unplaced",
            },
            "labels": {"0": "正常", "1": "取消", "2": "除外", "3": "中止", "4": "失格"},
        },
        confirmed=False,
        affects="ijo_disposition, ijo_label",
    ),
    ProvisionalItem(
        id="P9",
        content="血統スロット。1 が父、2 が母、5 が母父",
        s0_check="既知馬5頭と公式（S0 は確認用の抽出まで）",
        value={
            "slots": {
                "1": "sire",
                "2": "dam",
                "3": "sire_sire",
                "4": "sire_dam",
                "5": "dam_sire",
                "6": "dam_dam",
            }
        },
        confirmed=False,
        affects="pedigree_roles",
    ),
    ProvisionalItem(
        id="P10",
        content="タイムゾーン表記の無い last_heartbeat / last_updated を読むときの時計",
        s0_check="last_heartbeat のタイムゾーン（fromtime との9時間差、DB 更新時刻）",
        value="UTC",
        confirmed=True,
        affects="parse_heartbeat",
    ),
    ProvisionalItem(
        id="P11",
        content="last_heartbeat がこの分数より新しければ取り込み中",
        s0_check="取り込み中とみなす新しさ",
        value={"minutes": 10},
        confirmed=False,
        affects="heartbeat_is_fresh",
    ),
    ProvisionalItem(
        id="P12",
        content="脚質コード",
        s0_check="kyakushitsu_hantei と公式の脚質",
        value={"1": "逃げ", "2": "先行", "3": "差し", "4": "追込"},
        confirmed=False,
        affects="running_style_name",
    ),
    ProvisionalItem(
        id="P13",
        content="グレードコードの名称。表に無いコードは空",
        s0_check="既知重賞の grade_code",
        value={
            "A": "G1",
            "B": "G2",
            "C": "G3",
            "D": "重賞",
            "F": "Jpn1",
            "G": "Jpn2",
            "H": "Jpn3",
        },
        confirmed=False,
        affects="grade_name",
    ),
    ProvisionalItem(
        id="P14",
        content="坂路・ウッドの時計。合計は4桁を10で割った秒、ラップは3桁を10で割った秒。0と空はnull。時計がすべて0の行は書かない",
        s0_check="合計が後ろからのラップの和と一致しない行の数、時計がすべて0の行の割合",
        value={
            "lap_digits": 3,
            "lap_divisor": 10,
            "total_digits": 4,
            "total_divisor": 10,
            "mismatch_is_missing": True,
            "mismatch_seconds": 0.2,
            "unset_if_all_zero": True,
        },
        confirmed=True,
        affects="parse_workout_total, parse_workout_lap, raw_clocks_all_zero, workout_sum_is_missing",
    ),
    ProvisionalItem(
        id="P15",
        content="tracen_kubun。0 が美浦、1 が栗東。表に無い値は null",
        s0_check="坂路・ウッドとも 0 と 1 だけ（2026-12-14 の追補）",
        value={"0": "美浦", "1": "栗東"},
        confirmed=True,
        affects="tracen_name",
    ),
    ProvisionalItem(
        id="P16",
        content="ウッドの course と babamawari。表に無い値は null。馬場状態コード（P6・P7）とは別",
        s0_check="出現は tracen 0 の course が常に 3、tracen 1 の course が常に 2。babamawari は 0 と 1。名称は未照合",
        value={
            "babamawari": {"0": "右", "1": "左"},
            "course": {
                "0": "Aコース",
                "1": "Bコース",
                "2": "Cコース",
                "3": "Dコース",
                "4": "Eコース",
            },
        },
        confirmed=False,
        affects="wood_course_name, wood_direction_name",
    ),
    ProvisionalItem(
        id="P17",
        content="調教の data_kubun。1 が有効。0 は書かない",
        s0_check="坂路・ウッドとも data_kubun は 1 だけ。0 は 0 件（2026-12-14）",
        value={"deleted": ["0"], "valid": ["1"]},
        confirmed=True,
        affects="is_valid_workout_kubun, is_deleted_workout_kubun",
    ),
    ProvisionalItem(
        id="P18",
        content="スナップショットに書く調教の日数。各表の最終日からこの日数以内。馬ごとの上限は無い",
        s0_check="現役馬の直近120日の行数と容量",
        value={"per_horse_cap": None, "workouts_window_days": 120},
        confirmed=False,
        affects="snapshot_workout_window_days",
    ),
    ProvisionalItem(
        id="P19",
        content="調教の取り込み最終日は、有効な data_kubun の行の MAX(chokyo_nengappi)。fromtime は使わない。日付はスナップショットの as_of",
        s0_check="2026-12-14 追補の最終調教日は坂路・ウッドとも 2026-12-13。コードには日付を書かない",
        value={"as_of": "max_valid_chokyo_nengappi", "use_fromtime": False},
        confirmed=True,
        affects="workout_as_of_uses_fromtime",
    ),
    ProvisionalItem(
        id="P20",
        content="坂路とウッドで同じ馬・同じ日の行があるときは両方残す。重複とみなさない",
        s0_check="同じ馬・同じ日が両方の表にある件数",
        value={"same_horse_same_day": "keep_both"},
        confirmed=False,
        affects="same_day_workouts_kept_together",
    ),
    ProvisionalItem(
        id="P21",
        content="調教を組むときに見る日数は対象日の前この日数。gap はこの日数を超えたら gap",
        s0_check="予想側の運用との確認（高田さん）。35日は netkeiba の中間の調教全ての参考値で、根拠は無い",
        value={"gap_if_more_than_days": 0, "lookback_days": 35},
        confirmed=False,
        affects="workout_lookback_days, gap_threshold_days",
    ),
    ProvisionalItem(
        id="P22",
        content="調教を取るときの接続元。ASN と国。高田さんの回線で確認した値ではない",
        s0_check="高田さんの回線で保存した trace。RDAP で ASN が引けるか",
        value={"asns": [4713], "country": "JP"},
        confirmed=False,
        affects="egress_asns, egress_country",
    ),
)

_BY_ID: dict[str, ProvisionalItem] = {item.id: item for item in ITEMS}


def items() -> tuple[ProvisionalItem, ...]:
    """定義順の仮置き。"""
    return ITEMS


def item_value(item_id: str) -> Any:
    """現在の値。テストの差し替えがあればそれを返す。"""
    if item_id in _OVERRIDES:
        return _OVERRIDES[item_id]
    return _BY_ID[item_id].value


def unconfirmed_ids() -> list[str]:
    """``confirmed`` が False の ID。状態表示が使う。"""
    return [item.id for item in ITEMS if not item.confirmed]


def provisional_digest() -> str:
    """書き出しが meta に残すハッシュ。差し替え前の定義から計算する。"""
    payload = [{"confirmed": item.confirmed, "id": item.id, "value": item.value} for item in ITEMS]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def render_markdown() -> str:
    """一覧の Markdown 表。"""
    header = "| ID | 内容 | 仮値 | S0の確認項目 | 影響する関数 | 確定 |"
    rule = "| --- | --- | --- | --- | --- | --- |"
    lines = [header, rule]
    for item in ITEMS:
        value = json.dumps(item.value, ensure_ascii=False, sort_keys=True).replace("|", "\\|")
        flag = "yes" if item.confirmed else "no"
        lines.append(
            f"| {item.id} | {item.content} | `{value}` | {item.s0_check} | {item.affects} | {flag} |"
        )
    return "\n".join(lines)


def main() -> None:
    """一覧を標準出力へ出す。"""
    print(render_markdown())


if __name__ == "__main__":
    main()
