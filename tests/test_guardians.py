from datetime import timedelta

from conftest import T0, candle, make_ctx
from polar.guardians.base import Action
from polar.guardians.library import BrokerDrift, CoreHealth, DataFreshness
from polar.types import Position, Side


def test_data_freshness():
    g = DataFreshness(["X"], max_age_s=3600)
    fresh = make_ctx(history={"X": [candle(0, 1, 1, 1, 1)]}, now=T0 + timedelta(seconds=10))
    stale = make_ctx(history={"X": [candle(0, 1, 1, 1, 1)]}, now=T0 + timedelta(hours=3))
    assert g.check(fresh) == []
    assert g.check(stale)[0].action is Action.HALT_ENTRIES
    assert g.check(make_ctx())[0].action is Action.HALT_ENTRIES                    # no data at all


def test_broker_drift():
    pos = Position("c", "X", Side.LONG, 2.0, 100, 95)
    g = BrokerDrift()
    assert g.check(make_ctx(positions=[pos], ledger={"X": 2.0})) == []
    assert g.check(make_ctx(positions=[pos], ledger={}))                           # broker has a position the engine never opened
    assert g.check(make_ctx(positions=[], ledger={"X": 2.0}))                      # engine thinks it is open, broker says no
    assert g.check(make_ctx(positions=[pos], ledger={"X": 1.0}))                   # size mismatch


def test_core_health_pauses_only_the_failing_core():
    ev = CoreHealth(3).check(make_ctx(core_errors={"a": 3, "b": 1}))
    assert [(e.action, e.target) for e in ev] == [(Action.PAUSE_CORE, "a")]
