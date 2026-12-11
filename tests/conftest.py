from datetime import UTC, date, datetime, timedelta

import pytest

from trading_model.data_view import Dataset
from trading_model.types import Bar, Instrument, Universe


@pytest.fixture
def sample():
    start = datetime(2025, 1, 10, 7, tzinfo=UTC)
    bars = tuple(Bar("A", start + timedelta(minutes=i), start + timedelta(minutes=i + 1),
                     price, price + 1, price - 1, price, 100_000, 10_000_000)
                 for i, price in enumerate((100, 103, 105, 107, 108, 110)))
    return Dataset(bars, (Universe(date(2025, 1, 10), start, ("A",)),)), {"A": Instrument(10)}
