"""ワイドオッズの引用規則。netkeiba の API パーサは撤去した。"""

from datetime import datetime

import pytest

from backend.models.odds import OddsQuote

RACE_ID = "202609040711"
FETCHED_AT = datetime(2026, 9, 26, 16, 0, 0)


def test_wide_quote_requires_a_range():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="wide",
            combination="7-3",
            odds_min=1.2,
            odds_max=1.5,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_wide_quote_rejects_a_single_price():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="wide",
            combination="3-7",
            odds=1.4,
            odds_min=1.2,
            odds_max=1.5,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_wide_quote_accepts_a_printed_range():
    quote = OddsQuote(
        race_id=RACE_ID,
        bet_type="wide",
        combination="3-7",
        odds_min=1.2,
        odds_max=1.5,
        source="jra_html",
        kind="live",
        fetched_at=FETCHED_AT,
    )
    assert quote.odds is None
    assert quote.odds_min == 1.2
