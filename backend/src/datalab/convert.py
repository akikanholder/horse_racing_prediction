"""固定長の文字列を、スナップショットに書く正規の値にする。

桁と除数は ``provisional`` から取る。空と、時計・オッズ・斤量の全 0 は未設定（``None``）。
"""

from __future__ import annotations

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
    """後4F（秒）。"""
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
    divisor = int(item_value("P4")["futan_divisor"])
    if divisor <= 0:
        return None
    return int(text) / divisor


def parse_body_weight(raw: object) -> int | None:
    """馬体重（kg）。空と全 0 は未設定。"""
    text = _digits(raw)
    if text is None or set(text) == {"0"}:
        return None
    return int(text)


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
