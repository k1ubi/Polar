"""Simulated broker. Fills at the intent's entry price; resting stop/target trigger on candle highs and lows."""
from __future__ import annotations

from ..types import Candle, Position, Side, TradeIntent
from .base import Broker


class PaperBroker(Broker):
    def __init__(self, equity: float = 10_000.0, fee_rate: float = 0.0):
        self.cash = equity
        self.fee_rate = fee_rate
        self._positions: dict[str, Position] = {}
        self._last: dict[str, float] = {}
        self.closed: list[tuple[Position, float, float, str]] = []   # (position, exit price, pnl, why)

    def equity(self) -> float:
        return self.cash + sum(p.pnl(self._last.get(p.symbol, p.entry)) for p in self._positions.values())

    def positions(self) -> list[Position]:
        return list(self._positions.values())

    def open(self, intent: TradeIntent) -> Position:
        if intent.size is None or intent.size <= 0:
            raise ValueError("intent must be sized before it reaches the broker")
        if intent.symbol in self._positions:
            raise ValueError(f"{intent.symbol} already open")
        self.cash -= intent.entry * intent.size * self.fee_rate
        pos = Position(intent.core, intent.symbol, intent.side, intent.size, intent.entry, intent.stop, intent.target)
        self._positions[intent.symbol] = pos
        self._last[intent.symbol] = intent.entry
        return pos

    def close(self, symbol: str) -> None:
        pos = self._positions.get(symbol)
        if pos:
            self._settle(pos, self._last.get(symbol, pos.entry), "manual close")

    def on_candle(self, symbol: str, candle: Candle) -> list[Position]:
        self._last[symbol] = candle.close
        pos = self._positions.get(symbol)
        if pos is None:
            return []
        stop_hit = candle.low <= pos.stop if pos.side is Side.LONG else candle.high >= pos.stop
        target_hit = pos.target is not None and (candle.high >= pos.target if pos.side is Side.LONG else candle.low <= pos.target)
        if stop_hit:                      # both inside one bar: assume the worst, the stop came first
            self._settle(pos, pos.stop, "stop")
            return [pos]
        if target_hit:
            self._settle(pos, pos.target, "target")
            return [pos]
        return []

    def _settle(self, pos: Position, price: float, why: str) -> None:
        pnl = pos.pnl(price) - price * pos.size * self.fee_rate
        self.cash += pnl
        del self._positions[pos.symbol]
        self.closed.append((pos, price, pnl, why))
