from datetime import timedelta

from conftest import T0, candle
from polar.connectors.base import Approver
from polar.connectors.paper import PaperBroker
from polar.cores.base import Core
from polar.engine import Engine
from polar.guardians.library import BrokerDrift, CoreHealth, DataFreshness
from polar.rules.base import RuleSet
from polar.rules.library import MinRiskReward, OnePositionPerSymbol, RequireStop, RiskPerTrade
from polar.types import CloseRequest, Side, TradeIntent


class Scripted(Core):
    """Proposes one fixed intent on the first step, then optionally asks to close it."""
    def __init__(self, name="s", intent=None, ask_close=False):
        self.name, self.symbols = name, ("X",)
        self._intent, self._ask_close, self._done = intent, ask_close, False

    def on_bar(self, ctx):
        if self._done or self._intent is None:
            return []
        self._done = True
        return [self._intent]

    def close_requests(self, ctx):
        return [CloseRequest("X", self.name, "wants out")] if self._ask_close and ctx.positions else []


class Boom(Core):
    name, symbols = "boom", ("X",)
    def on_bar(self, ctx): raise RuntimeError("bug")


class Yes(Approver):
    def approve_close(self, request): return True


def rules():
    return RuleSet([RequireStop(), MinRiskReward(2.0), OnePositionPerSymbol(), RiskPerTrade(0.01, 3.0)])


def good(core="s"):
    return TradeIntent(core, "X", Side.LONG, 100.0, 95.0, 110.0)


def feed(engine, n=1, start=0):
    last = None
    for i in range(start, start + n):
        last = engine.step(T0 + timedelta(hours=i), {"X": candle(i, 100, 101, 99, 100)})
    return last


def test_core_proposes_rules_size_broker_executes():
    e = Engine([Scripted(intent=good())], rules(), [], PaperBroker(10_000))
    res = feed(e)
    assert len(res.opened) == 1 and res.opened[0].size == 20 and e.ledger == {"X": 20}


def test_rules_reject_bad_trade_before_it_reaches_the_broker():
    bad = TradeIntent("s", "X", Side.LONG, 100.0, 95.0, 101.0)           # r:r 0.2
    e = Engine([Scripted(intent=bad)], rules(), [], PaperBroker())
    res = feed(e)
    assert res.opened == [] and res.rejected[0].rule == "min_risk_reward" and e.broker.positions() == []


def test_a_core_cannot_force_its_own_size_past_the_rules():
    greedy = TradeIntent("s", "X", Side.LONG, 100.0, 95.0, 110.0, size=10_000)
    e = Engine([Scripted(intent=greedy)], rules(), [], PaperBroker(10_000))
    assert feed(e).opened[0].size == 20


def test_guardian_halt_blocks_new_entries_until_a_human_resumes():
    e = Engine([Scripted(intent=good())], rules(), [DataFreshness(["X"], max_age_s=60)], PaperBroker())
    res = e.step(T0 + timedelta(hours=5), {"X": candle(0, 100, 101, 99, 100)})      # candle is 5h old
    assert e.halted and res.opened == [] and "data_freshness" in e.halt_reason
    e.resume()
    assert not e.halted


def test_broken_core_is_isolated_then_paused_by_core_health():
    good_core = Scripted(name="ok", intent=good("ok"))
    e = Engine([Boom(), good_core], rules(), [CoreHealth(2)], PaperBroker())
    r1 = feed(e)
    assert len(r1.opened) == 1                                                        # the healthy core still traded
    feed(e, 2, start=1)
    assert "boom" in e.paused


def test_broker_drift_halts():
    e = Engine([], rules(), [BrokerDrift()], PaperBroker())
    e.broker.open(TradeIntent("x", "X", Side.LONG, 100, 95, 110, 1.0))               # position the engine never opened
    feed(e)
    assert e.halted and "broker_drift" in e.halt_reason


def test_close_is_denied_by_default():
    e = Engine([Scripted(intent=good(), ask_close=True)], rules(), [], PaperBroker())
    feed(e, 2)
    assert len(e.broker.positions()) == 1                                             # the core asked, nobody approved


def test_close_happens_only_with_approval():
    e = Engine([Scripted(intent=good(), ask_close=True)], rules(), [], PaperBroker(), approver=Yes())
    feed(e, 2)
    assert e.broker.positions() == [] and e.ledger == {}


def test_guardians_cannot_close_positions():
    # guardian actions are only ALERT / PAUSE_CORE / HALT_ENTRIES: nothing in the enum closes a position
    from polar.guardians.base import Action
    assert {a.value for a in Action} == {"alert", "pause_core", "halt_entries"}


def test_resting_stop_closes_and_updates_ledger():
    e = Engine([Scripted(intent=good())], rules(), [], PaperBroker(10_000))
    feed(e)
    res = e.step(T0 + timedelta(hours=1), {"X": candle(1, 100, 101, 90, 92)})          # hits the stop at 95
    assert len(res.closed) == 1 and e.ledger == {} and e.broker.cash == 10_000 - 100
