"""産駒の道悪成績。キーは繁殖登録番号と role。"""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, Field


class ProgenyGoingStat(BaseModel):
    """父産駒または母父産駒の、芝/ダート × 重/不良の1行。"""

    sire_no: str = Field(..., description="繁殖登録番号。競走馬の10桁登録番号ではない")
    role: str = Field(..., description="sire（父産駒）または damsire（母父産駒）")
    surface: str = Field(..., description="芝 または ダート")
    going: str = Field(..., description="重 または 不良")
    n1: int | None = Field(None, description="1着")
    n2: int | None = Field(None, description="2着")
    n3: int | None = Field(None, description="3着")
    n_out: int | None = Field(None, description="着外。中止・失格を含む")
    starts: int | None = Field(None, description="出走数。取消・除外は含めない")
    horses: int | None = Field(None, description="その区分で1走以上した産駒の頭数")
    as_of: date | None = Field(None, description="この数字の最終日")
    source: str | None = Field(
        None,
        description=(
            "datalab_jra_all_progeny。"
            "results_as_of より後の蓄積確定結果を足した行は "
            "datalab_jra_all_progeny+official_after"
        ),
    )
    scope_note: str | None = Field(
        None,
        description="集計範囲。JRA中央の全産駒、芝・ダートの重・不良、確定 data_kubun=7",
    )
