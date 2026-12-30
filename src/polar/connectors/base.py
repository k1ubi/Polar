"""Connector interfaces: everything that touches the outside world sits behind one of these."""
from __future__ import annotations

from abc import ABC, abstractmethod

from ..types import Candle, CloseRequest, Position, TradeIntent


class Broker(ABC):
    @abstractmethod
    def equity(self) -> float: ...

    @abstractmethod
    def positions(self) -> list[Position]: ...

    @abstractmethod
    def open(self, intent: TradeIntent) -> Position:
        """Open a position from an approved, sized intent. The stop (and target) must be placed WITH the entry."""

    @abstractmethod
    def close(self, symbol: str) -> None:
        """Flatten a position. Only the engine's approval gate may call this."""

    def on_candle(self, symbol: str, candle: Candle) -> list[Position]:
        """Simulated brokers use this to trigger resting stops/targets; real brokers return []."""
        return []

    def last_close(self, symbol: str) -> tuple[float, float, str] | None:
        """(exit price, pnl, why) of the most recent close of `symbol`, if the broker keeps that."""
        return None


class Notifier(ABC):
    @abstractmethod
    def send(self, text: str) -> None: ...

    def flush(self) -> None:
        """Deliver anything still buffered. Notifiers that do not buffer have nothing to do."""

    def pump(self) -> None:
        """Called regularly by the runner: deliver buffered text if the rate limit allows."""


class Approver(ABC):
    outcome: str = "denied"          # approved | denied | timeout | error  (set by every approve_close call)

    @abstractmethod
    def approve_close(self, request: CloseRequest) -> bool:
        """True only on an explicit yes. Anything else (timeout, error, silence) must be False."""


class DenyAll(Approver):
    """Default approver: nothing is ever closed by hand."""

    def approve_close(self, request: CloseRequest) -> bool:
        return False


class ConsoleNotifier(Notifier):
    def send(self, text: str) -> None:
        print(f"[polar] {text}")
