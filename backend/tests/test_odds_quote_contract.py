"""Odds quote contract: encoding, race_phase, and empty failures.

Failures return quotes=[] and reason. Prices in an HTTP 400 body are not quotes.
"""

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
import requests

from backend.cli import main as cli_main

FIXTURES = Path(__file__).parent / "fixtures"
FETCHED_AT = datetime(2026, 9, 26, 16, 0, 0)
RACE_ID = "202609040711"



def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _http_error(status: int, body: str) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = body.encode("utf-8")
    response.encoding = "utf-8"
    return requests.HTTPError(f"http {status}", response=response)


class _RaisingHTTP:
    def __init__(self, error: Exception):
        self.error = error

    def get(self, url, params=None, headers=None, encoding=None):
        raise self.error

    def close(self):
        return None


class _SplitOdds:
    """One snapshot per bet type. Unused types are not called."""

    def __init__(self, **snapshots):
        self.snapshots = snapshots
        self.calls: list[str] = []

    def get_win_odds(self, race_id, fetched_at=None):
        return self._get("win", race_id)

    def get_wide_odds(self, race_id, fetched_at=None):
        return self._get("wide", race_id)

    def get_umaren_odds(self, race_id, fetched_at=None):
        return self._get("umaren", race_id)

    def get_sanrenpuku_odds(self, race_id, fetched_at=None):
        return self._get("sanrenpuku", race_id)

    def _get(self, bet_type: str, race_id: str):
        self.calls.append(bet_type)
        assert race_id == RACE_ID
        return self.snapshots[bet_type]

    def close(self):
        return None


def test_odds_help_documents_encoding_and_race_phase(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backend.cli", "odds", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli_main()

    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert "encoding" in text
    assert "utf-8" in text
    assert "race_phase" in text
    assert "pre" in text
    assert "post" in text
    assert "401" in text


