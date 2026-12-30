import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import T0
from polar.connectors.bitget_feed import BitgetFeed
from polar.connectors.paper import PaperBroker
from polar.cores.base import Core
from polar.engine import Engine
from polar.guardians.library import DataFreshness
from polar.rules.base import RuleSet
from polar.rules.library import MinRiskReward, RequireStop, RiskPerTrade
from polar.runner import Runner
from polar.types import Candle, Side, TradeIntent

H = 3600


def bitget_rows(start_ms, n, step_ms=H * 1000, price=100.0):
    return [[str(start_ms + i * step_ms), str(price), str(price + 1), str(price - 1), str(price), "5", "0", "0"] for i in range(n)]


def test_feed_drops_the_still_forming_bar_and_sorts():
    start = 1_700_000_000_000 - (1_700_000_000_000 % (H * 1000))
    rows = bitget_rows(start, 4)[::-1]                                       # newest first on purpose
    now = (start + 3 * H * 1000 + 600_000) / 1000                            # 10 min into the 4th bar
    feed = BitgetFeed("1h", get=lambda url: {"code": "00000", "data": rows}, clock=lambda: now)
    got = feed.closed_candles("BTCUSDT")
    assert len(got) == 3 and got == sorted(got, key=lambda c: c.ts)
    assert got[-1].ts == datetime.fromtimestamp((start + 2 * H * 1000) / 1000, timezone.utc).replace(tzinfo=None)


def test_feed_errors_and_bad_granularity():
    with pytest.raises(RuntimeError):
        BitgetFeed(get=lambda u: {"code": "40001", "msg": "bad"}).closed_candles("X")
    with pytest.raises(ValueError):
        BitgetFeed("7m")


class FakeFeed:
    interval_s, granularity = H, "1h"

    def __init__(self):
        self.bars, self.fail = [], False

    def closed_candles(self, sym):
        if self.fail:
            raise OSError("net down")
        return list(self.bars)


class LongOnce(Core):
    name = "once"
    symbols = ("X",)

    def on_bar(self, ctx):
        return [] if "X" in ctx.ledger or ctx.account.equity != 10_000 else [TradeIntent("once", "X", Side.LONG, 100, 95, 110)]


def bar(i, price=100.0):
    return Candle(T0 + timedelta(hours=i), price, price + 1, price - 1, price, 1.0)


def make_runner(tmp_path, feed, now, guardians=()):
    eng = Engine([LongOnce()], RuleSet([RequireStop(), MinRiskReward(2), RiskPerTrade()]), list(guardians), PaperBroker(10_000))
    msgs = []
    eng.notifier = type("N", (), {"send": lambda self, t: msgs.append(t), "flush": lambda self: None, "pump": lambda self: None})()
    t = [0.0]
    r = Runner(eng, feed, ["X"], state_path=str(tmp_path / "s.json"), fetch_every_s=30, utcnow=lambda: now[0], clock=lambda: t[0], sleep=lambda s: None)
    r._t = t
    return r, eng, msgs


def test_start_warms_up_without_trading_then_trades_only_new_closed_bars(tmp_path):
    feed, now = FakeFeed(), [T0 + timedelta(hours=30)]
    feed.bars = [bar(i) for i in range(25)]
    r, eng, msgs = make_runner(tmp_path, feed, now)
    r.start()
    assert eng.broker.positions() == [] and len(eng.history["X"]) == 25      # history only
    r.tick()
    assert eng.broker.positions() == []                                       # nothing new yet
    feed.bars.append(bar(25)); now[0] = T0 + timedelta(hours=26, minutes=1); r._t[0] += 60
    r.tick()
    assert len(eng.broker.positions()) == 1
    r._t[0] += 60; r.tick()
    assert len(eng.broker.positions()) == 1 and len(eng.history["X"]) == 26   # the same bar is never stepped twice


def test_late_bars_after_downtime_close_stops_but_never_open_trades(tmp_path):
    feed, now = FakeFeed(), [T0 + timedelta(hours=100)]
    feed.bars = [bar(i) for i in range(25)] + [bar(26), bar(27, 100.0)]
    r, eng, msgs = make_runner(tmp_path, feed, now)
    r.seen = {"X": bar(24).ts.isoformat()}
    r.state_path = None
    r.start()
    r.tick()
    assert eng.broker.positions() == []                                       # old bars: observed, not traded


def test_state_survives_a_restart(tmp_path):
    feed, now = FakeFeed(), [T0 + timedelta(hours=30)]
    feed.bars = [bar(i) for i in range(25)]
    r, eng, _ = make_runner(tmp_path, feed, now)
    r.start()
    feed.bars.append(bar(25)); now[0] = T0 + timedelta(hours=26, minutes=1); r._t[0] += 60
    r.tick()
    eng.halt("test halt"); eng.set_core_paused("once", True)
    r.tick()
    saved = json.loads((tmp_path / "s.json").read_text())
    assert saved["broker"]["positions"][0]["symbol"] == "X"
    r2, eng2, _ = make_runner(tmp_path, feed, now)
    r2.start()
    assert [p.symbol for p in eng2.broker.positions()] == ["X"] and eng2.halted and eng2.halt_reason == "test halt"
    assert eng2.paused == {"once"} and eng2.ledger == {"X": eng.ledger["X"]} and r2.seen["X"] == bar(25).ts.isoformat()
    assert abs(eng2.broker.cash - eng.broker.cash) < 1e-9


def test_feed_outage_is_announced_once_and_stale_data_halts_entries(tmp_path):
    feed, now = FakeFeed(), [T0 + timedelta(hours=25)]
    feed.bars = [bar(i) for i in range(25)]
    r, eng, msgs = make_runner(tmp_path, feed, now, guardians=[DataFreshness(["X"], max_age_s=3 * H)])
    r.start()
    feed.fail = True
    for _ in range(3):
        now[0] += timedelta(hours=1); r._t[0] += 60; r.tick()
    assert sum("Price feed problem" in m for m in msgs) == 1                  # once, not every 30 s
    assert eng.halted and "data_freshness" in eng.halt_reason
    assert sum("data_freshness" in m for m in msgs) == 1                      # the guardian event is announced once too
    feed.fail = False; feed.bars.append(bar(25)); now[0] += timedelta(hours=1); r._t[0] += 60; r.tick()
    assert any("feed is back" in m for m in msgs) and eng.halted              # recovery does NOT auto-resume: a human does


def test_late_bar_control_the_same_bars_trade_when_they_are_fresh(tmp_path):
    feed, now = FakeFeed(), [T0 + timedelta(hours=28, minutes=1)]
    feed.bars = [bar(i) for i in range(25)] + [bar(26), bar(27)]
    r, eng, _ = make_runner(tmp_path, feed, now)
    r.seen = {"X": bar(24).ts.isoformat()}
    r.state_path = None
    r.start()
    r.tick()
    assert len(eng.broker.positions()) == 1                                   # bar 26 is stale-ish (observed), bar 27 is fresh (traded)
