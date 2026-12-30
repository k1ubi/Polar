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

    def last_close(self, symbol: str):
        for pos, price, pnl, why in reversed(self.closed):
            if pos.symbol == symbol:
                return price, pnl, why
        return None

    def to_dict(self) -> dict:
        pd = lambda p: {"core": p.core, "symbol": p.symbol, "side": p.side.value, "size": p.size, "entry": p.entry, "stop": p.stop, "target": p.target}
        return {"cash": self.cash, "last": self._last, "positions": [pd(p) for p in self._positions.values()],
                "closed": [{"position": pd(p), "exit": x, "pnl": pnl, "why": why} for p, x, pnl, why in self.closed[-200:]]}

    def load_dict(self, d: dict) -> None:
        mk = lambda x: Position(x["core"], x["symbol"], Side(x["side"]), x["size"], x["entry"], x["stop"], x["target"])
        self.cash, self._last = d["cash"], dict(d.get("last", {}))
        self._positions = {x["symbol"]: mk(x) for x in d.get("positions", [])}
        self.closed = [(mk(c["position"]), c["exit"], c["pnl"], c["why"]) for c in d.get("closed", [])]

    def _settle(self, pos: Position, price: float, why: str) -> None:
        pnl = pos.pnl(price) - price * pos.size * self.fee_rate
        self.cash += pnl
        del self._positions[pos.symbol]
        self.closed.append((pos, price, pnl, why))
