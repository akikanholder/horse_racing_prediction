"""着順と出馬表の境界。netkeiba の結果 HTML パーサは撤去した。"""

import sys

import pytest
from fastapi.testclient import TestClient

from backend.cli import main as cli_main
from backend.main import app
from backend.models.horse import Horse
from backend.models.race import Race, RaceEntry

RACE_ID = "202605040711"


def test_pre_race_models_do_not_carry_result_fields():
    """Race and Horse stay free of settlement fields.

    RaceEntry carries the pre-race status and the printed label. demoted,
    complete, and result_phase stay on the settled result.
    """
    banned = {"status", "status_label", "demoted", "complete", "result_phase", "refunds"}
    for model in (Race, Horse):
        assert banned.isdisjoint(model.model_fields)
    settlement_only = {"demoted", "complete", "result_phase", "refunds"}
    assert settlement_only.isdisjoint(RaceEntry.model_fields)
    assert {"status", "status_label", "source", "fetched_at"} <= set(RaceEntry.model_fields)


def test_cli_help_separates_result_from_horse_history(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backend.cli", "result", "--help"])
    with pytest.raises(SystemExit) as caught:
        cli_main()
    assert caught.value.code == 0
    output = capsys.readouterr().out
    assert "近走" in output
    assert "期待値" in output

    monkeypatch.setattr(sys, "argv", ["backend.cli", "horse", "--help"])
    with pytest.raises(SystemExit) as caught:
        cli_main()
    assert caught.value.code == 0
    horse_help = capsys.readouterr().out
    assert "近走" in horse_help


def test_cli_and_api_reject_non_finite_wait(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["backend.cli", "result", RACE_ID, "--max-wait", "nan"])
    with pytest.raises(SystemExit) as caught:
        cli_main()
    assert caught.value.code == 2
    assert "max_wait must be a finite number >= 0" in capsys.readouterr().err

    monkeypatch.setattr(
        sys, "argv", ["backend.cli", "track", "--retry-interval", "-1", "--wait-fresh"]
    )
    with pytest.raises(SystemExit) as caught:
        cli_main()
    assert caught.value.code == 2
    assert "retry_interval must be a finite number >= 0" in capsys.readouterr().err

    with TestClient(app) as client:
        result = client.get(f"/api/races/{RACE_ID}/result", params={"max_wait": "nan"})
        track = client.get("/api/tracks", params={"retry_interval": "inf"})
    assert result.status_code == 422
    assert "max_wait" in result.text
    assert track.status_code == 422
    assert "retry_interval" in track.text
