from conftest import intent, make_ctx
from polar.rules.base import RuleSet, Status
from polar.rules.library import (DailyLossLimit, DrawdownBreaker, MaxOpenPositions, MinRiskReward, OnePositionPerSymbol,
                                 RequireStop, RiskPerTrade)
from polar.types import Position, Side


def test_require_stop_rejects_wrong_side_and_zero_risk():
    r = RequireStop()
    assert r.evaluate(intent(), make_ctx()).ok
    assert not r.evaluate(intent(stop=105.0), make_ctx()).ok                       # long with stop above entry
    assert not r.evaluate(intent(side=Side.SHORT, stop=95.0, target=90.0), make_ctx()).ok
    assert not r.evaluate(intent(stop=100.0), make_ctx()).ok                       # zero risk


def test_min_risk_reward():
    r = MinRiskReward(2.0)
    assert r.evaluate(intent(target=110.0), make_ctx()).ok                         # 10 / 5 = 2.0
    assert not r.evaluate(intent(target=107.0), make_ctx()).ok                     # 1.4
    assert not r.evaluate(intent(target=None), make_ctx()).ok                      # no target = cannot verify


def test_risk_per_trade_sizes_and_caps():
    r = RiskPerTrade(risk_pct=0.01, max_leverage=3.0)
    v = r.evaluate(intent(), make_ctx(equity=10_000))                              # risk 100 / 5 per unit = 20 units, notional 2000
    assert v.status is Status.RESIZE and v.intent.size == 20
    v = r.evaluate(intent(stop=99.9, target=120.0), make_ctx(equity=10_000))       # tiny stop -> leverage cap: 30000/100 = 300
    assert v.intent.size == 300
    assert r.evaluate(intent(size=5), make_ctx()).status is Status.APPROVE         # smaller than allowed is kept
    assert r.evaluate(intent(size=500), make_ctx()).intent.size == 20              # larger is cut down
    assert not r.evaluate(intent(), make_ctx(equity=0)).ok


def test_position_limits():
    pos = Position("c", "X", Side.LONG, 1, 100, 95)
    assert not MaxOpenPositions(1).evaluate(intent(symbol="Y"), make_ctx(positions=[pos])).ok
    assert MaxOpenPositions(2).evaluate(intent(symbol="Y"), make_ctx(positions=[pos])).ok
    assert not OnePositionPerSymbol().evaluate(intent(symbol="X"), make_ctx(positions=[pos])).ok
    assert not OnePositionPerSymbol().evaluate(intent(symbol="X"), make_ctx(ledger={"X": 1.0})).ok


def test_loss_prevention_rules():
    assert not DailyLossLimit(0.03).evaluate(intent(), make_ctx(equity=9_700, day_start=10_000)).ok
    assert DailyLossLimit(0.03).evaluate(intent(), make_ctx(equity=9_800, day_start=10_000)).ok
    assert not DrawdownBreaker(0.10).evaluate(intent(), make_ctx(equity=9_000, peak=10_000)).ok
    assert DrawdownBreaker(0.10).evaluate(intent(), make_ctx(equity=9_500, peak=10_000)).ok


def test_ruleset_stops_at_first_rejection_and_needs_a_size():
    rs = RuleSet([RequireStop(), MinRiskReward(2.0), RiskPerTrade()])
    ok, trail = rs.evaluate(intent(), make_ctx())
    assert ok.ok and ok.intent.size == 20 and len(trail) == 3
    bad, trail = rs.evaluate(intent(target=101.0), make_ctx())
    assert not bad.ok and bad.rule == "min_risk_reward" and len(trail) == 2        # sizing never ran
    unsized, _ = RuleSet([RequireStop()]).evaluate(intent(), make_ctx())
    assert not unsized.ok and "size" in unsized.reason
