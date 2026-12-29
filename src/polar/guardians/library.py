"""The built-in guardians."""
from __future__ import annotations

from ..types import Context
from .base import Action, Event, Guardian


class DataFreshness(Guardian):
    """Halt entries if the newest candle of a watched symbol is older than `max_age_s`."""

    name = "data_freshness"

    def __init__(self, symbols: list[str], max_age_s: float = 3600):
        self.symbols, self.max_age_s = list(symbols), max_age_s

    def check(self, ctx: Context) -> list[Event]:
        events = []
        for sym in self.symbols:
            c = ctx.last(sym)
            if c is None:
                events.append(Event(self.name, Action.HALT_ENTRIES, f"no data for {sym}"))
                continue
            age = (ctx.now - c.ts).total_seconds()
            if age > self.max_age_s:
                events.append(Event(self.name, Action.HALT_ENTRIES, f"{sym} data is {age:.0f}s old (max {self.max_age_s:.0f}s)"))
        return events


class BrokerDrift(Guardian):
    """Halt entries if the broker's positions differ from what the engine believes it opened."""

    name = "broker_drift"

    def __init__(self, tolerance: float = 1e-9):
        self.tolerance = tolerance

    def check(self, ctx: Context) -> list[Event]:
        actual = {p.symbol: p.size * p.side.sign for p in ctx.positions}
        events = []
        for sym in sorted(set(actual) | set(ctx.ledger)):
            if abs(actual.get(sym, 0.0) - ctx.ledger.get(sym, 0.0)) > self.tolerance:
                events.append(Event(self.name, Action.HALT_ENTRIES,
                                    f"{sym}: engine expects {ctx.ledger.get(sym, 0.0)}, broker has {actual.get(sym, 0.0)}"))
        return events


class CoreHealth(Guardian):
    """Pause a core that raised an exception `max_consecutive_errors` steps in a row."""

    name = "core_health"

    def __init__(self, max_consecutive_errors: int = 3):
        self.max_errors = max_consecutive_errors

    def check(self, ctx: Context) -> list[Event]:
        return [Event(self.name, Action.PAUSE_CORE, f"core {core} failed {n} steps in a row", target=core)
                for core, n in ctx.core_errors.items() if n >= self.max_errors]
