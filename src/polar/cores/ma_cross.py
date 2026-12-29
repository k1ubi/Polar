"""Example core: simple-moving-average cross. It exists to prove the cores are swappable, not to make money."""
from __future__ import annotations

from ..types import Context, Side, TradeIntent
from .base import Core


def _sma(values: list[float], n: int) -> float:
    return sum(values[-n:]) / n


class MaCross(Core):
    name = "ma_cross"

    def __init__(self, symbols: list[str], fast: int = 5, slow: int = 20, stop_lookback: int = 10, reward_multiple: float = 2.0):
        if fast >= slow:
            raise ValueError("fast must be shorter than slow")
        self.symbols = tuple(symbols)
        self.fast, self.slow, self.stop_lookback, self.reward_multiple = fast, slow, stop_lookback, reward_multiple

    def on_bar(self, ctx: Context) -> list[TradeIntent]:
        out: list[TradeIntent] = []
        for sym in self.symbols:
            h = ctx.history.get(sym, [])
            if len(h) < self.slow + 1 or sym in ctx.ledger:
                continue
            closes = [c.close for c in h]
            prev_fast, prev_slow = _sma(closes[:-1], self.fast), _sma(closes[:-1], self.slow)
            fast, slow = _sma(closes, self.fast), _sma(closes, self.slow)
            price, window = closes[-1], h[-self.stop_lookback:]
            if prev_fast <= prev_slow and fast > slow:
                stop = min(c.low for c in window)
                if stop < price:
                    out.append(TradeIntent(self.name, sym, Side.LONG, price, stop, price + self.reward_multiple * (price - stop), reason="fast crossed above slow"))
            elif prev_fast >= prev_slow and fast < slow:
                stop = max(c.high for c in window)
                if stop > price:
                    out.append(TradeIntent(self.name, sym, Side.SHORT, price, stop, price - self.reward_multiple * (stop - price), reason="fast crossed below slow"))
        return out
