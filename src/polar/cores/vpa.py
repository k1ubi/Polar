"""VPA core: trade volume-validated breakouts out of congestion, with every confirmation gate switchable and measurable.

Timeframes (feed this core 1h bars): the 4h chart, built from the 1h bars, gives context and bias; the 1h chart gives
the entry. The core only PROPOSES. Rules size the trade, and nothing here closes a position: the stop and target are
placed with the entry, and there is no time-of-day or holding-time exit, so trades are swing trades.

Setup (long; short is the mirror image)
  cause        the last `zone_4h` completed 4h bars form a tight range on low volume (congestion)
  breakout     a 1h bar closes `break_atr` ATRs above the zone ceiling, having closed inside the zone before
  gates        volume   the breakout bar's volume is >= `vol_mult` x its 20-bar average   ("effort")
               spread   it is a wide bar that closes near its high                         ("result agrees with effort")
               congestion  the zone is tight and quiet (the "cause")
               trend    the completed 4h closes are above a rising 4h SMA
               confirm  the NEXT 1h bar still closes above the broken level on real volume; entry is that bar's close
  stop         the opposite side of the zone (`stop_mode="zone"`) or the zone midpoint (`"mid"`); market-derived either way,
               rejected if wider than `max_stop_atr` 4h ATRs
  target       measured move: `target_mult` x zone height above the broken level

Causal by construction: a decision at bar i only reads bars <= i (tests perturb the future to prove it).
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import timedelta

from ..types import Candle, Context, Side, TradeIntent
from .base import Core

H4 = timedelta(hours=4)


class _Agg:
    """Incremental 4h aggregation of the 1h history for one symbol."""

    def __init__(self):
        self.last = None
        self.buckets: dict = {}
        self.keys: list = []

    def update(self, history: list[Candle]) -> None:
        fresh = []
        for c in reversed(history):                                   # only the bars not seen yet (usually one)
            if (self.last is not None and c.ts <= self.last) or len(fresh) >= 400:
                break
            fresh.append(c)
        for c in reversed(fresh):
            start = c.ts.replace(hour=c.ts.hour - c.ts.hour % 4, minute=0, second=0, microsecond=0)
            b = self.buckets.get(start)
            if b is None:
                self.buckets[start] = [c.open, c.high, c.low, c.close, c.volume, 1]
                self.keys.append(start)
            else:
                b[1], b[2], b[3], b[4], b[5] = max(b[1], c.high), min(b[2], c.low), c.close, b[4] + c.volume, b[5] + 1
            self.last = c.ts
        while len(self.keys) > 300:
            del self.buckets[self.keys.pop(0)]

    def complete_before(self, ts, n: int) -> list[list]:
        """The last `n` COMPLETE 4h buckets that ended at or before `ts`."""
        hi = bisect_right(self.keys, ts - H4)
        return [self.buckets[k] for k in self.keys[max(0, hi - n):hi] if self.buckets[k][5] == 4]


def _atr(bars: list, n: int) -> float:
    """Mean true range over the last n entries; bars are (high, low, close) triples."""
    trs = [max(h - l, abs(h - bars[i - 1][2]), abs(l - bars[i - 1][2])) for i, (h, l, _c) in enumerate(bars) if i > 0]
    trs = trs[-n:]
    return sum(trs) / len(trs) if trs else 0.0


class Vpa(Core):
    def __init__(self, symbols: list[str], name: str = "vpa", zone_4h: int = 12, max_zone_atr: float = 4.0, vol_mult: float = 1.5,
                 break_atr: float = 0.25, wide_atr: float = 1.0, close_frac: float = 0.3, trend_sma: int = 50,
                 target_mult: float = 2.0, max_stop_atr: float = 5.0, confirm_vol_frac: float = 0.6,
                 stop_mode: str = "zone", sides: list[str] | None = None, gate_volume: bool = True, gate_spread: bool = True, gate_congestion: bool = True,
                 gate_trend: bool = True, gate_confirm: bool = True):
        self.name, self.symbols = name, tuple(symbols)
        self.zone_4h, self.max_zone_atr, self.vol_mult, self.break_atr, self.wide_atr = zone_4h, max_zone_atr, vol_mult, break_atr, wide_atr
        self.close_frac, self.trend_sma, self.target_mult, self.max_stop_atr = close_frac, trend_sma, target_mult, max_stop_atr
        self.confirm_vol_frac = confirm_vol_frac
        if stop_mode not in ("zone", "mid"):
            raise ValueError("stop_mode must be 'zone' or 'mid'")
        self.stop_mode = stop_mode
        self.sides = tuple(sides or ("long", "short"))
        self.g_vol, self.g_spread, self.g_cong, self.g_trend, self.g_confirm = gate_volume, gate_spread, gate_congestion, gate_trend, gate_confirm
        self._agg: dict[str, _Agg] = {}

    def on_bar(self, ctx: Context) -> list[TradeIntent]:
        out: list[TradeIntent] = []
        for sym in self.symbols:
            h = ctx.history.get(sym, [])
            if sym in ctx.ledger or len(h) < 120:
                continue
            agg = self._agg.setdefault(sym, _Agg())
            agg.update(h)
            intent = self._look(sym, h, agg)
            if intent:
                out.append(intent)
        return out

    def _look(self, sym: str, h: list[Candle], agg: _Agg) -> TradeIntent | None:
        si = len(h) - 2 if self.g_confirm else len(h) - 1            # the signal bar; with confirmation the last bar is the confirming one
        sig, prev, last = h[si], h[si - 1], h[-1]
        win = h[si - 20:si]
        avg_v = sum(c.volume for c in win) / 20
        if avg_v <= 0:
            return None
        atr1 = _atr([(c.high, c.low, c.close) for c in h[si - 15:si + 1]], 14)
        if atr1 <= 0:
            return None

        need = self.zone_4h + 50
        b4 = agg.complete_before(sig.ts, max(need, self.trend_sma + 6))
        if len(b4) < need:
            return None
        zone = b4[-self.zone_4h:]
        ceil, floor = max(b[1] for b in zone), min(b[2] for b in zone)
        height = ceil - floor
        atr4 = _atr([(b[1], b[2], b[3]) for b in b4[-15:]], 14)
        if height <= 0 or atr4 <= 0:
            return None
        if self.g_cong:
            quiet = sum(b[4] for b in zone) / len(zone) < sum(b[4] for b in b4[-50:-self.zone_4h]) / max(1, len(b4[-50:-self.zone_4h]))
            if height > self.max_zone_atr * atr4 or not quiet:
                return None

        rng = sig.high - sig.low
        for side in self.sides:
            long = side == "long"
            level = ceil if long else floor
            beyond = (sig.close - level) if long else (level - sig.close)
            if beyond < self.break_atr * atr1 or ((prev.close > ceil) if long else (prev.close < floor)):
                continue                                              # no clear-water close, or this is not a fresh breakout
            if self.g_vol and sig.volume < self.vol_mult * avg_v:
                continue
            if self.g_spread and (rng < self.wide_atr * atr1 or ((sig.high - sig.close) if long else (sig.close - sig.low)) > self.close_frac * rng):
                continue
            if self.g_trend:
                closes = [b[3] for b in b4[-(self.trend_sma + 6):]]
                sma_now, sma_then = sum(closes[-self.trend_sma:]) / self.trend_sma, sum(closes[:self.trend_sma]) / self.trend_sma
                up = closes[-1] > sma_now and sma_now >= sma_then
                dn = closes[-1] < sma_now and sma_now <= sma_then
                if not (up if long else dn):
                    continue
            if self.g_confirm:
                held = (last.close > level) if long else (last.close < level)
                if not held or last.volume < self.confirm_vol_frac * avg_v:
                    continue
            entry = last.close
            stop = (floor if long else ceil) if self.stop_mode == "zone" else (ceil + floor) / 2
            risk = (entry - stop) if long else (stop - entry)
            if risk <= 0 or risk > self.max_stop_atr * atr4:
                continue
            target = level + self.target_mult * height if long else level - self.target_mult * height
            if (target <= entry) if long else (target >= entry):
                continue                                              # the measured move is already behind us
            return TradeIntent(self.name, sym, Side.LONG if long else Side.SHORT, entry, stop, target,
                               reason=f"{side} breakout of a {height / entry:.1%} zone, vol x{sig.volume / avg_v:.1f}")
        return None
