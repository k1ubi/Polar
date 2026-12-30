import random
from datetime import datetime, timedelta

import pytest

from polar.cores.vpa import Vpa
from polar.types import Account, Candle, Context, Side

T0 = datetime(2026, 1, 1)          # midnight: 4h buckets line up


def mk(i, o, h, l, c, v):
    return Candle(T0 + timedelta(hours=i), o, h, l, c, v)


def series(confirm=True, breakout_vol=300.0, breakout_off=3.0, trend="up", confirm_off=3.5, confirm_vol=150.0, zone_vol=60.0):
    """~300 trending 1h bars, a quiet 12x4h (48 bar) congestion, a breakout bar, then a confirming bar."""
    bars, i = [], 0
    price = 80.0
    rnd = random.Random(7)
    for _ in range(300):
        step = 0.06 if trend == "up" else -0.06
        o = price; c = price + step + rnd.uniform(-0.15, 0.15)
        bars.append(mk(i, o, max(o, c) + 0.1, min(o, c) - 0.1, c, 100.0 + rnd.uniform(-10, 10))); price = c; i += 1
    base = price
    for k in range(48):                                           # congestion: +-1 around base, low volume
        o = base + (0.4 if k % 2 else -0.4); c = base + (-0.4 if k % 2 else 0.4)
        bars.append(mk(i, o, base + 1.0, base - 1.0, c, zone_vol)); i += 1
    top = base + 1.0
    close = top + breakout_off                                    # a clear, wide, strong close above the zone
    bars.append(mk(i, top - 0.2, close + 0.1, top - 0.3, close, breakout_vol)); i += 1
    if confirm:
        cc = top + confirm_off
        bars.append(mk(i, close, max(cc, close) + 0.3, min(cc, close) - 0.2, cc, confirm_vol)); i += 1
    return bars, base


def ctx_for(bars, ledger=None):
    return Context(datetime.now(), Account(10_000, 10_000, 10_000), [], {"X": bars}, ledger or {}, {})


def run(bars, **kw):
    return Vpa(["X"], **kw).on_bar(ctx_for(bars))


def test_a_validated_confirmed_breakout_in_an_uptrend_proposes_a_long_with_market_derived_stop_and_target():

    bars, _ = series()
    got = run(bars)
    assert len(got) == 1
    i = got[0]
    assert i.side is Side.LONG and i.symbol == "X" and i.core == "vpa"
    zone = bars[300:348]
    assert i.stop == min(b.low for b in zone)                      # opposite side of the congestion zone
    height = max(b.high for b in zone) - min(b.low for b in zone)
    assert i.target == pytest.approx(max(b.high for b in zone) + 2.0 * height)
    assert i.entry == bars[-1].close                               # entry is the CONFIRMING bar's close, not the signal bar


def test_each_gate_blocks_when_it_fails_and_only_that_gate():
    bars, _ = series()
    assert run(bars)
    cases = {
        "volume": (series(breakout_vol=70.0)[0], "gate_volume"),
        "confirm_held": (series(confirm_off=-1.0)[0], "gate_confirm"),
        "confirm_dry": (series(confirm_vol=10.0)[0], "gate_confirm"),
        "trend": (series(trend="down")[0], "gate_trend"),
        "congestion": (series(zone_vol=400.0, breakout_vol=900.0, confirm_vol=500.0)[0], "gate_congestion"),
    }
    for name, (b, gate) in cases.items():
        assert run(b, sides=["long"]) == [], name                  # gate on: no trade
        # gate off: the trade appears. Without the confirm gate the core acts on the signal bar itself, i.e. one bar earlier.
        assert run(b[:-1] if gate == "gate_confirm" else b, sides=["long"], **{gate: False}), name


def test_spread_gate_needs_a_close_near_the_high():
    bars, _ = series()
    sig = bars[-2]
    bars[-2] = Candle(sig.ts, sig.open, sig.high + 6.0, sig.low, sig.close, sig.volume)      # long upper wick: close far from the high
    assert run(bars, sides=["long"]) == []
    assert run(bars, sides=["long"], gate_spread=False)


def test_without_confirmation_it_trades_the_signal_bar_itself():
    bars, _ = series(confirm=False)
    assert run(bars, sides=["long"]) == []                         # the last bar is the signal bar: confirmation is still pending
    got = run(bars, sides=["long"], gate_confirm=False)
    assert got and got[0].entry == bars[-1].close


def test_no_trade_while_a_position_is_open_and_not_enough_history():
    bars, _ = series()
    assert Vpa(["X"]).on_bar(ctx_for(bars, ledger={"X": 1.0})) == []
    assert run(bars[:100]) == []


def test_stop_wider_than_the_cap_is_rejected():
    bars, _ = series()
    assert run(bars, max_stop_atr=0.1) == []


def test_decisions_are_causal_the_future_cannot_change_the_past():
    """Re-run the core bar by bar; then change every bar after i and the decision at i must not move."""
    bars, _ = series()

    def decisions(series_):
        core = Vpa(["X"], sides=["long"])
        out = []
        for n in range(120, len(series_) + 1):
            out.append(tuple((x.side, round(x.entry, 6), round(x.stop, 6), round(x.target, 6)) for x in core.on_bar(ctx_for(series_[:n]))))
        return out
    base = decisions(bars)
    assert any(base), "the scenario must actually trade or this test proves nothing"
    cut = 320
    changed = bars[:cut] + [Candle(c.ts, c.open * 1.5, c.high * 1.5, c.low * 1.5, c.close * 1.5, c.volume * 3) for c in bars[cut:]]
    other = decisions(changed)
    assert base[:cut - 120 + 1] == other[:cut - 120 + 1]
