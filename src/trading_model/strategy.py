"""Public interface for a fresh strategy instance per simulation."""
from typing import Protocol

from .data_view import PointInTimeMarketView
from .types import Signal


class Strategy(Protocol):
    def on_bar(self, ctx: PointInTimeMarketView) -> list[Signal]: ...
