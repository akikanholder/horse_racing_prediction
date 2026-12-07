"""馬連オッズの引用規則。netkeiba の API パーサは撤去した。"""

from datetime import datetime

import pytest

from backend.models.odds import OddsQuote

RACE_ID = "202609040711"
FETCHED_AT = datetime(2026, 9, 26, 16, 0, 0)


def test_umaren_quote_requires_lower_higher():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="umaren",
            combination="7-3",
            odds=53.9,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_umaren_quote_rejects_a_range():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="umaren",
            combination="3-7",
            odds=53.9,
            odds_min=53.9,
            odds_max=53.9,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_umaren_quote_requires_odds():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="umaren",
            combination="3-7",
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )
