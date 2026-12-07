"""3連複オッズの引用規則。netkeiba の API パーサは撤去した。"""

from datetime import datetime

import pytest

from backend.models.odds import OddsQuote

RACE_ID = "202609040711"
FETCHED_AT = datetime(2026, 9, 26, 16, 0, 0)


def test_sanrenpuku_quote_requires_ascending_trio():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="sanrenpuku",
            combination="5-1-2",
            odds=94.1,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_sanrenpuku_quote_rejects_a_pair():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="sanrenpuku",
            combination="1-2",
            odds=94.1,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_sanrenpuku_quote_rejects_a_range():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="sanrenpuku",
            combination="1-2-5",
            odds=94.1,
            odds_min=94.1,
            odds_max=94.1,
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_sanrenpuku_quote_requires_odds():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="sanrenpuku",
            combination="1-2-5",
            source="jra_html",
            kind="live",
            fetched_at=FETCHED_AT,
        )


def test_sanrenpuku_quote_rejects_cli_source():
    with pytest.raises(ValueError):
        OddsQuote(
            race_id=RACE_ID,
            bet_type="sanrenpuku",
            combination="1-2-5",
            odds=94.1,
            source="cli",
            kind="live",
            fetched_at=FETCHED_AT,
        )
