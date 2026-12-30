"""Shared data types. Plain dataclasses, no behaviour that talks to the outside world."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"

    @property
    def sign(self) -> int:
        return 1 if self is Side.LONG else -1


@dataclass(frozen=True)
class Candle:
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class TradeIntent:
    """What a core wants to do. A core never sizes or places orders: rules decide whether and how much."""

    core: str
    symbol: str
    side: Side
    entry: float
    stop: float
    target: float | None = None
    size: float | None = None          # None = let the rules size it
    reason: str = ""

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop)

    @property
    def reward_per_unit(self) -> float | None:
        return None if self.target is None else abs(self.target - self.entry)

    @property
    def risk_reward(self) -> float | None:
        r, w = self.risk_per_unit, self.reward_per_unit
        return None if w is None or r == 0 else w / r

    @property
    def stop_is_valid(self) -> bool:
        """The stop must sit on the losing side of the entry."""
        return self.stop < self.entry if self.side is Side.LONG else self.stop > self.entry


@dataclass(frozen=True)
class CloseRequest:
    """A wish to close a position by hand. Never executed without explicit approval."""

    symbol: str
    requested_by: str
    reason: str = ""


@dataclass
class Position:
    core: str
    symbol: str
    side: Side
    size: float
    entry: float
    stop: float
    target: float | None = None
    opened_at: datetime | None = None

    def pnl(self, price: float) -> float:
        return (price - self.entry) * self.size * self.side.sign


@dataclass(frozen=True)
class Account:
    equity: float
    peak_equity: float
    day_start_equity: float


@dataclass
class Context:
    """Read-only view handed to cores, rules and guardians on every step."""

    now: datetime
    account: Account
    positions: list[Position]
    history: dict[str, list[Candle]]
    ledger: dict[str, float] = field(default_factory=dict)       # what the engine believes is open: symbol -> signed size
    core_errors: dict[str, int] = field(default_factory=dict)    # consecutive errors per core

    def last(self, symbol: str) -> Candle | None:
        h = self.history.get(symbol)
        return h[-1] if h else None
