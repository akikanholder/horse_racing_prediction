"""固定長の文字列を、スナップショットに書く正規の値にする。

桁と除数は ``provisional`` から取る。空と、時計・オッズ・斤量の全 0 は未設定（``None``）。
"""

from __future__ import annotations

from datetime import date

from backend.datalab.provisional import item_value


def strip_fullwidth(value: object) -> str:
    """全角スペースを除いて両端を整える。``None`` は空文字。"""
    if value is None:
        return ""
    return str(value).replace("\u3000", "").strip()


def _digits(raw: object) -> str | None:
    text = strip_fullwidth(raw)
    if not text or not text.isdigit():
        return None
    return text


def parse_win_odds(raw: object) -> float | None:
    """単勝オッズ。全 0 は未設定。"""
    text = _digits(raw)
    if text is None:
        return None
    rule = item_value("P2")
    if rule.get("unset_if_all_zero") and set(text) == {"0"}:
        return None
    raw_int = int(text)
    if "min_raw" in rule and raw_int < int(rule["min_raw"]):
        return None
    if "max_raw" in rule and raw_int > int(rule["max_raw"]):
        return None
    divisor = int(rule["divisor"])
    if divisor <= 0:
        return None
    return int(text) / divisor


def parse_time(raw: object) -> tuple[str, float] | None:
    """走破タイム。桁の位置は仮置き。全 0 と、秒が 60 以上は未設定。"""
    indexes = item_value("P3")["soha_indexes"]
    text = _digits(raw)
    width = int(indexes["width"])
    if text is None or len(text) != width or set(text) == {"0"}:
        return None
    minutes = int(text[indexes["minutes"][0] : indexes["minutes"][1]])
    seconds = int(text[indexes["seconds"][0] : indexes["seconds"][1]])
    tenths = int(text[indexes["tenths"][0] : indexes["tenths"][1]])
    if seconds >= 60:
        return None
    total = minutes * 60 + seconds + tenths / 10
    return f"{minutes}:{seconds:02d}.{tenths}", total


def _parse_furlong(raw: object, digits_key: str, divisor_key: str) -> float | None:
    text = _digits(raw)
    rule = item_value("P3")
    digits = int(rule[digits_key])
    if text is None or len(text) != digits or set(text) == {"0"}:
        return None
    divisor = int(rule[divisor_key])
    if divisor <= 0:
        return None
    return int(text) / divisor


def parse_last_3f(raw: object) -> float | None:
    """後3F（秒）。"""
    return _parse_furlong(raw, "kohan_3f_digits", "kohan_3f_divisor")


def parse_last_4f(raw: object) -> float | None:
    """レース単位の後4F（秒）。RA の ``kohan_4f`` を渡す。

    SE の後4F は確定行がすべて ``000`` なので使わない。
    """
    return _parse_furlong(raw, "kohan_4f_digits", "kohan_4f_divisor")


def parse_time_sa(raw: object) -> str | None:
    """1着との時計差（秒）。小数1桁の文字列。``000`` は ``0.0``。"""
    text = strip_fullwidth(raw)
    if not text:
        return None
    sign = 1
    if text[0] in "+-＋－":
        sign = -1 if text[0] in "-－" else 1
        text = text[1:]
    if not text.isdigit():
        return None
    rule = item_value("P3")
    if len(text) != int(rule["time_sa_digits"]):
        return None
    divisor = int(rule["time_sa_divisor"])
    if divisor <= 0:
        return None
    value = sign * int(text) / divisor
    return f"{value:.1f}"


def parse_weight_carried(raw: object) -> float | None:
    """斤量（kg）。``530`` は 53.0。全 0 は未設定。"""
    text = _digits(raw)
    if text is None or set(text) == {"0"}:
        return None
    rule = item_value("P4")
    divisor = int(rule["futan_divisor"])
    if divisor <= 0:
        return None
    raw_int = int(text)
    if "futan_min" in rule and raw_int < int(rule["futan_min"]):
        return None
    if "futan_max" in rule and raw_int > int(rule["futan_max"]):
        return None
    return raw_int / divisor


def parse_body_weight(raw: object) -> int | None:
    """馬体重（kg）。空・全 0・範囲外（999 以上を含む）は未設定。"""
    text = _digits(raw)
    if text is None or set(text) == {"0"}:
        return None
    kilos = int(text)
    rule = item_value("P4")
    if "body_weight_min" in rule and kilos < int(rule["body_weight_min"]):
        return None
    if "body_weight_max_exclusive" in rule and kilos >= int(rule["body_weight_max_exclusive"]):
        return None
    return kilos


def parse_body_weight_diff(sign: object, amount: object) -> int | None:
    """馬体重の増減（kg）。符号が表に無ければ ``None``。差が 0 なら 0。"""
    text = _digits(amount)
    if text is None:
        return None
    kilos = int(text)
    if kilos == 0:
        return 0
    marks = item_value("P4")["zogen_sign"]
    token = strip_fullwidth(sign)
    if token not in marks:
        return None
    return int(marks[token]) * kilos


def parse_place(raw: object) -> int | None:
    """着順・枠・馬番。空と全 0 は未設定。

    PR-6（DB の確定結果の変換）と PR-7 の書き出しが使う。
    """
    text = _digits(raw)
    if text is None or set(text) == {"0"}:
        return None
    return int(text)


def _fixed_clock(raw: object, *, digits_key: str, divisor_key: str) -> float | None:
    """P14 の桁と除数で秒にする。桁が違う、空、全 0 は ``None``。"""
    rule = item_value("P14")
    text = _digits(raw)
    width = int(rule[digits_key])
    if text is None or len(text) != width:
        return None
    if rule.get("unset_if_all_zero") and set(text) == {"0"}:
        return None
    divisor = int(rule[divisor_key])
    if divisor <= 0:
        return None
    return int(text) / divisor


def parse_workout_total(raw: object) -> float | None:
    """調教の合計時計（秒）。4 桁を 10 で割る仮置き。"""
    return _fixed_clock(raw, digits_key="total_digits", divisor_key="total_divisor")


def parse_workout_lap(raw: object) -> float | None:
    """調教のラップ（秒）。3 桁を 10 で割る仮置き。"""
    return _fixed_clock(raw, digits_key="lap_digits", divisor_key="lap_divisor")


def workout_sum_is_missing(total: float | None, laps: list[float]) -> bool:
    """合計が無い、ラップが無い、または差がしきい値以上なら欠損。"""
    rule = item_value("P14")
    if not rule.get("mismatch_is_missing", True):
        return False
    if total is None or not laps:
        return True
    return abs(total - sum(laps)) + 1e-9 >= float(rule["mismatch_seconds"])


def raw_clocks_all_zero(values: list[object] | tuple[object, ...]) -> bool:
    """計測された時計がすべて 0 なら書く対象にしない。空だけの行は 0 の行ではない。"""
    rule = item_value("P14")
    if not rule.get("unset_if_all_zero"):
        return False
    saw_zero = False
    for raw in values:
        text = _digits(raw)
        if text is None:
            continue
        if set(text) != {"0"}:
            return False
        saw_zero = True
    return saw_zero


def parse_chokyo_date(raw: object) -> str | None:
    """``YYYYMMDD`` を ``YYYY-MM-DD`` にする。日付として成立しない値は ``None``。"""
    text = _digits(raw)
    if text is None or len(text) != 8:
        return None
    year, month, day = int(text[:4]), int(text[4:6]), int(text[6:8])
    try:
        parsed = date(year, month, day)
    except ValueError:
        return None
    return parsed.isoformat()


def parse_chokyo_time(raw: object) -> str | None:
    """``HHMM`` を ``HH:MM`` にする。時が 24 以上、分が 60 以上は ``None``。"""
    text = _digits(raw)
    if text is None or len(text) != 4:
        return None
    hour, minute = int(text[:2]), int(text[2:])
    if hour > 23 or minute > 59:
        return None
    return f"{hour:02d}:{minute:02d}"


def snapshot_workout_window_days() -> int:
    """スナップショットに書く調教の日数（P18）。"""
    return int(item_value("P18")["workouts_window_days"])


def workout_as_of_uses_fromtime() -> bool:
    """最終日に ``fromtime`` を使うか。仮置きは使わない（P19）。"""
    return bool(item_value("P19")["use_fromtime"])


def same_day_workouts_kept_together() -> bool:
    """同じ馬・同じ日の坂路とウッドを両方残すか（P20）。"""
    return item_value("P20")["same_horse_same_day"] == "keep_both"


def workout_lookback_days() -> int:
    """組み立てで見る、対象日より前の日数（P21）。"""
    return int(item_value("P21")["lookback_days"])


def gap_threshold_days() -> int:
    """この日数を超える穴を gap とする（P21）。"""
    return int(item_value("P21")["gap_if_more_than_days"])


def egress_asns() -> list[int]:
    """許可する ASN（P22）。回線での確認はまだ無い。"""
    return [int(item) for item in item_value("P22")["asns"]]


def egress_country() -> str:
    """許可する国（P22）。"""
    return str(item_value("P22")["country"])


def passing_order(*corners: object) -> str | None:
    """``corner1〜4`` を ``3-3-2-2`` にする。空と 0 は除く。数字以外があれば全体を ``None``。"""
    parts: list[str] = []
    for raw in corners:
        text = strip_fullwidth(raw)
        if not text or set(text) <= {"0"}:
            continue
        if not text.isdigit():
            return None
        parts.append(str(int(text)))
    if not parts:
        return None
    return "-".join(parts)
