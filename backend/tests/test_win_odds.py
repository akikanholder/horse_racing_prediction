"""単勝オッズの引用規則。netkeiba の API パーサは撤去した。"""

from datetime import datetime

import pytest

from backend.models.odds import OddsQuote

RACE_ID = "202609040711"
FETCHED_AT = datetime(2026, 9, 26, 16, 0, 0)


def test_yoso_quote_cannot_be_marked_live():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            combination="1",
            odds=2.5,
            source="netkeiba_live",
            kind="yoso",
            fetched_at=FETCHED_AT,
        )


def test_jra_win_quote_is_a_single_price():
    quote = OddsQuote(
        race_id=RACE_ID,
        combination="1",
        odds=2.5,
        source="jra_html",
        kind="live",
        fetched_at=FETCHED_AT,
    )
    assert quote.bet_type == "win"
    assert quote.odds_min is None
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            combination="1",
            odds=2.5,
            odds_min=2.0,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )
