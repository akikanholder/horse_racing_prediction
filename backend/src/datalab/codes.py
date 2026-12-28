"""JRA-VAN の生コードを名称にする。対応は ``provisional`` だけを見る。

表に無い生値は ``None``。推測しない。
"""

from __future__ import annotations

from datetime import date

from backend.datalab.provisional import item_value


def _text(raw: object) -> str | None:
    if raw is None:
        return None
    text = str(raw).replace("\u3000", "").strip()
    return text or None


def _candidates(raw: object) -> list[str]:
    """表記ゆれ（先頭の 0）だけを揃える。値そのものは変えない。"""
    text = _text(raw)
    if text is None:
        return []
    found = [text]
    if text.isdigit():
        stripped = text.lstrip("0") or "0"
        padded = text.zfill(2)
        for item in (stripped, padded):
            if item not in found:
                found.append(item)
    return found


def _lookup(table: dict[str, object], raw: object) -> object | None:
    for cand in _candidates(raw):
        if cand in table:
            return table[cand]
    return None


def is_confirmed_data_kubun(raw: object) -> bool:
    """確定結果として読む ``data_kubun`` か。"""
    allowed = {str(item) for item in item_value("P1")}
    return any(cand in allowed for cand in _candidates(raw))


def is_payout_data_kubun(raw: object) -> bool:
    """払戻（HR）として読む ``data_kubun`` か。確定は ``2`` だけ。NULL・空は読まない。"""
    return any(cand == "2" for cand in _candidates(raw))


def is_final_odds_data_kubun(raw: object) -> bool:
    """過去最終オッズ（O1）として読む ``data_kubun`` か。確定は ``5`` だけ。NULL・空は読まない。"""
    return any(cand == "5" for cand in _candidates(raw))


def _named(table: dict[str, object], raw: object) -> str | None:
    name = _lookup(table, raw)
    return name if isinstance(name, str) else None


def tracen_name(raw: object) -> str | None:
    """トレセン。表に無い値は ``None``。"""
    return _named(item_value("P15"), raw)


def wood_course_name(raw: object) -> str | None:
    """ウッドのコース名。表に無い値は ``None``。"""
    return _named(item_value("P16")["course"], raw)


def wood_direction_name(raw: object) -> str | None:
    """ウッドの回り。表に無い値は ``None``。馬場の回りとは別の表。"""
    return _named(item_value("P16")["babamawari"], raw)


def _kubun_in(raw: object, key: str) -> bool:
    allowed = {str(item) for item in item_value("P17")[key]}
    return any(cand in allowed for cand in _candidates(raw))


def is_valid_workout_kubun(raw: object) -> bool:
    """調教として読む ``data_kubun`` か。NULL と空は読まない。"""
    return _kubun_in(raw, "valid")


def is_deleted_workout_kubun(raw: object) -> bool:
    """削除を表す調教の ``data_kubun`` か。書き出しは入れない。"""
    return _kubun_in(raw, "deleted")


def track_parts(code: object) -> tuple[str | None, str | None]:
    """``(芝/ダート/障害, 右/左/直線)``。不明なコードは両方 ``None``。"""
    table = item_value("P6")
    row = _lookup(table, code)
    if not isinstance(row, dict):
        return None, None
    surface = row.get("surface")
    direction = row.get("direction")
    return (
        surface if isinstance(surface, str) else None,
        direction if isinstance(direction, str) else None,
    )


def going_name(code: object) -> str | None:
    """馬場状態の名称。0 や未知のコードは ``None``。"""
    name = _lookup(item_value("P7")["going"], code)
    return name if isinstance(name, str) else None


def going_for_surface(surface: str | None, shiba_code: object, dirt_code: object) -> str | None:
    """芝は芝の列、ダートはダートの列。障害は P7 の列（確定は芝列）。"""
    if surface == "芝":
        return going_name(shiba_code)
    if surface == "ダート":
        return going_name(dirt_code)
    if surface == "障害":
        column = item_value("P7").get("jump_uses")
        if column == "shiba":
            return going_name(shiba_code)
        if column == "dirt":
            return going_name(dirt_code)
    return None


def weather_name(code: object) -> str | None:
    name = _lookup(item_value("P7")["weather"], code)
    return name if isinstance(name, str) else None


def sex_name(code: object) -> str | None:
    name = _lookup(item_value("P7")["sex"], code)
    return name if isinstance(name, str) else None


def ijo_label(code: object) -> str | None:
    name = _lookup(item_value("P8")["labels"], code)
    return name if isinstance(name, str) else None


def ijo_disposition(code: object) -> str | None:
    """``count`` / ``skip`` / ``unplaced``。未知は ``None``。"""
    name = _lookup(item_value("P8")["disposition"], code)
    return name if isinstance(name, str) else None


def disposition_for_abnormal(abnormal: object, finish_order: int | None) -> str | None:
    """蓄積した走の異常表記を、集計の扱いへ戻す。"""
    text = _text(abnormal)
    if text is None or text == "正常":
        return "count" if finish_order is not None else None
    labels = item_value("P8")["labels"]
    aliases = item_value("P8")["aliases"]
    code = None
    for raw_code, label in labels.items():
        if text == label:
            code = str(raw_code)
            break
    if code is None and text in aliases:
        code = str(aliases[text])
    if code is None:
        return None
    return ijo_disposition(code)


def pedigree_roles() -> dict[int, str]:
    """スロット番号 → sire / dam / dam_sire など。"""
    slots = item_value("P9")["slots"]
    return {int(key): str(name) for key, name in slots.items()}


def grade_name(code: object) -> str | None:
    table = item_value("P13")
    for cand in _candidates(code):
        if cand in table:
            return str(table[cand])
    return None


def running_style_name(code: object) -> str | None:
    name = _lookup(item_value("P12"), code)
    return name if isinstance(name, str) else None


def is_active_horse(
    massho_kubun: object,
    *,
    last_run: date | None,
    as_of: date,
) -> bool:
    """現役として書き出すか。未抹消、または ``as_of`` から決められた年数以内の出走。"""
    rule = item_value("P5")
    text = _text(massho_kubun)
    active = str(rule["active_code"])
    if text == active or (text is not None and text.lstrip("0") == active):
        return True
    if last_run is None:
        return False
    years = int(rule["include_if_ran_within_years"])
    try:
        cutoff = as_of.replace(year=as_of.year - years)
    except ValueError:
        cutoff = as_of.replace(year=as_of.year - years, day=28)
    return last_run >= cutoff
