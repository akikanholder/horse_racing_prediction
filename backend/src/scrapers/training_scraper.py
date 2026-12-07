"""Training is not collected in this release.

The frame stays so callers can attach ``unavailable_training``. Keibabook and
speedkeiba parsers are gone. The netkeiba workout page is added later.
"""

from __future__ import annotations

from datetime import date

from backend.models.training import TRAINING_NOT_FETCHED, Training, unavailable_training
from backend.scrapers.base_scraper import BaseScraper


class TrainingScraper(BaseScraper):
    """Returns an unavailable training record and does not open a socket."""

    def training_for_horse(
        self,
        horse_name: str,
        *,
        birth_date: date | None = None,
        sex: str | None = None,
    ) -> Training:
        del horse_name, birth_date, sex
        return unavailable_training(TRAINING_NOT_FETCHED)

    def training_for_race(
        self, race_id: str, race_name: str, horse_names: list[str]
    ) -> dict[str, Training]:
        del race_id, race_name
        return {name: unavailable_training(TRAINING_NOT_FETCHED) for name in horse_names}
