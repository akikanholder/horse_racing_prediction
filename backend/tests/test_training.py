"""このスクレイパは調教を取りにいかない。取得は collect と training コマンド。"""

from backend.models.training import TRAINING_NOT_FETCHED
from backend.scrapers.training_scraper import TrainingScraper


class _Pages:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url, params=None, headers=None, encoding=None):
        self.calls.append(url)
        raise AssertionError(url)

    def post(self, url, data=None, headers=None, encoding=None):
        self.calls.append(url)
        raise AssertionError(url)

    def close(self) -> None:
        return None


def test_horse_training_does_not_fetch():
    client = _Pages()
    scraper = TrainingScraper(http_client=client)  # type: ignore[arg-type]
    training = scraper.training_for_horse("ビー")
    assert training.warning == TRAINING_NOT_FETCHED
    assert training.workouts == []
    assert training.source is None
    assert client.calls == []
