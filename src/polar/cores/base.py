"""Cores: the swappable strategies. A core only PROPOSES; it cannot size, place or close anything."""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..types import CloseRequest, Context, TradeIntent


class Core(ABC):
    name: str = "core"
    symbols: tuple[str, ...] = ()

    @abstractmethod
    def on_bar(self, ctx: Context) -> list[TradeIntent]:
        """Return trade intents for this step (empty list = nothing to do)."""

    def close_requests(self, ctx: Context) -> list[CloseRequest]:
        """Optional: discretionary exits. These are only requests; they need explicit approval."""
        return []
