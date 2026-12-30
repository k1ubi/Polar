import pytest

from conftest import candle, intent
from polar.connectors.paper import PaperBroker
from polar.types import Side


def sized(**kw):
    i = intent(**kw)
    return type(i)(i.core, i.symbol, i.side, i.entry, i.stop, i.target, kw.get("size", 10.0))


def test_paper_broker_refuses_unsized_intent():
    with pytest.raises(ValueError):
        PaperBroker().open(intent())


def test_paper_stop_and_target_and_same_bar_assumes_stop_first():
    b = PaperBroker(10_000)
    b.open(sized())                                                                 # long 10 @100, stop 95, target 110
    assert b.on_candle("X", candle(1, 100, 104, 99, 103)) == [] and len(b.positions()) == 1
    assert len(b.on_candle("X", candle(2, 103, 111, 102, 110))) == 1 and b.cash == 10_100   # +10 * 10
    b.open(sized())
    b.on_candle("X", candle(3, 100, 111, 94, 100))                                  # touches both: stop wins
    assert b.cash == 10_100 - 50 and b.closed[-1][3] == "stop"


def test_paper_short_pnl():
    b = PaperBroker(10_000)
    b.open(sized(side=Side.SHORT, entry=100, stop=105, target=90))
    b.on_candle("X", candle(1, 100, 101, 89, 90))
    assert b.cash == 10_100
