from datetime import datetime, timedelta

import pytest

from polar.types import Account, Candle, Context, Side, TradeIntent

T0 = datetime(2026, 1, 1)


def candle(i, o, h, l, c):
    return Candle(T0 + timedelta(hours=i), o, h, l, c, 1.0)


def make_ctx(equity=10_000.0, peak=None, day_start=None, positions=(), ledger=None, history=None, now=T0, core_errors=None):
    return Context(now=now, account=Account(equity, peak if peak is not None else equity, day_start if day_start is not None else equity),
                   positions=list(positions), history=history or {}, ledger=ledger or {}, core_errors=core_errors or {})


def intent(side=Side.LONG, entry=100.0, stop=95.0, target=110.0, size=None, symbol="X", core="t"):
    return TradeIntent(core, symbol, side, entry, stop, target, size)
