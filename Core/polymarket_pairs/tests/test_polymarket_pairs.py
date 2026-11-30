from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from Core.polymarket_pairs.beta_calibration import (
    BetaCalibration,
    decide_leg,
    fit_beta_calibration,
    price_at,
)
from Core.polymarket_pairs.client import (
    BinaryMarket,
    FeeSchedule,
    OrderBook,
    PaperExecutor,
    parse_book,
    parse_market,
)
from Core.polymarket_pairs.pair_scanner import PairScanner, evaluate_pair, pair_yield
from Core.polymarket_pairs.position_manager import (
    ManagerConfig,
    PositionManager,
    StateStore,
    completion_limit,
)

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
NOFEE = FeeSchedule(0.0)


def make_market(mid="m1", fees=NOFEE, closed=False, resolved_up=None, end=NOW + timedelta(minutes=15)):
    return BinaryMarket(
        market_id=mid, condition_id="c", question="Bitcoin Up or Down", slug=f"btc-updown-15m-{mid}",
        end_date=end, up_token=f"{mid}-up", down_token=f"{mid}-down", active=True, closed=closed,
        accepting_orders=not closed, fees=fees, resolved_up=resolved_up,
    )


class FakeClient:
    def __init__(self, markets, books):
        self.markets = {m.market_id: m for m in markets}
        self.books = books

    def order_book(self, token_id):
        return self.books.get(token_id, OrderBook(token_id))

    def market(self, market_id):
        return self.markets.get(market_id)

    def active_updown_markets(self, **_):
        return list(self.markets.values())


# ── yield ────────────────────────────────────────────────────────────────────


def test_pair_yield_example_from_spec():
    assert pair_yield(0.46, 0.51) == pytest.approx(0.0309, abs=1e-4)


def test_fees_reduce_yield():
    f = FeeSchedule(0.05)
    y = pair_yield(0.46, 0.51, f.per_share(0.46), f.per_share(0.51))
    # 0.05·0.46·0.54 + 0.05·0.51·0.49 ≈ 0.0249 per pair
    assert y == pytest.approx(1 / (0.97 + 0.02491) - 1, abs=1e-5)
    assert y < 0.02  # 3.09% gross no longer clears 2% after BTC 15m fees


def test_fee_schedule_rounding_and_minimum():
    f = FeeSchedule(0.05)
    assert f.fee(100, 0.5) == pytest.approx(1.25)
    assert f.fee(0.0001, 0.5) == 0.00001
    assert FeeSchedule(0).fee(100, 0.5) == 0


def test_evaluate_pair_walks_depth_until_marginal_yield_fails():
    m = make_market()
    up = OrderBook("u", asks=[(0.46, 100), (0.48, 100)])
    down = OrderBook("d", asks=[(0.51, 150), (0.55, 100)])
    q = evaluate_pair(m, up, down, min_yield=0.02)
    # 0.46+0.51 ok (100), 0.48+0.51=0.99 → 1.01% fails
    assert q.shares == 100
    assert q.avg_cost == pytest.approx(0.97)
    assert q.up_limit == 0.46 and q.down_limit == 0.51


def test_evaluate_pair_respects_max_shares():
    m = make_market()
    up = OrderBook("u", asks=[(0.40, 1000)])
    down = OrderBook("d", asks=[(0.50, 1000)])
    assert evaluate_pair(m, up, down, 0.02, max_shares=30).shares == 30


def test_scanner_filters_and_sorts():
    good, bad, late = make_market("a"), make_market("b"), make_market("c", end=NOW + timedelta(seconds=30))
    books = {
        "a-up": OrderBook("a-up", asks=[(0.45, 50)]), "a-down": OrderBook("a-down", asks=[(0.50, 50)]),
        "b-up": OrderBook("b-up", asks=[(0.50, 50)]), "b-down": OrderBook("b-down", asks=[(0.50, 50)]),
        "c-up": OrderBook("c-up", asks=[(0.30, 50)]), "c-down": OrderBook("c-down", asks=[(0.30, 50)]),
    }
    s = PairScanner(FakeClient([good, bad, late], books), min_yield=0.02)
    out = s.scan(now=NOW)
    assert [q.market.market_id for q in out] == ["a"]


# ── parsing ──────────────────────────────────────────────────────────────────


def test_parse_market_gamma_shape():
    raw = {
        "id": "123", "conditionId": "0xabc", "question": "Bitcoin Up or Down - Nov 30, 10:00AM-10:15AM ET",
        "slug": "btc-updown-15m-1764496800", "endDate": "2026-11-30T15:15:00Z",
        "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0"]', "clobTokenIds": '["111", "222"]',
        "active": True, "closed": True, "feesEnabled": True, "feeSchedule": {"rate": 0.05, "exponent": 1},
    }
    m = parse_market(raw)
    assert (m.up_token, m.down_token) == ("111", "222")
    assert m.resolved_up is True
    assert m.fees == FeeSchedule(0.05, 1.0)
    assert parse_market({**raw, "outcomes": '["Yes","No"]'}) is None
    assert parse_market({**raw, "feesEnabled": False}).fees.rate == 0


def test_parse_book_sorts_levels():
    b = parse_book("t", {"bids": [{"price": "0.4", "size": "10"}, {"price": "0.45", "size": "5"}],
                         "asks": [{"price": "0.55", "size": "3"}, {"price": "0.5", "size": "7"}]})
    assert b.best_bid == 0.45 and b.best_ask == 0.5 and b.mid == pytest.approx(0.475)


# ── calibration ──────────────────────────────────────────────────────────────


def test_identity_calibration():
    cal = BetaCalibration.identity()
    assert cal.predict(0.3) == pytest.approx(0.3)


def test_fit_recovers_known_parameters():
    rng = np.random.default_rng(0)
    q = rng.uniform(0.02, 0.98, 40000)
    a, b, g = 0.3, 1.4, 0.8
    logit = a + b * np.log(q) - g * np.log(1 - q)
    y = (rng.uniform(size=q.size) < 1 / (1 + np.exp(-logit))).astype(int)
    cal = fit_beta_calibration(q, y, l2=0.0)
    assert cal.alpha == pytest.approx(a, abs=0.1)
    assert cal.beta == pytest.approx(b, abs=0.1)
    assert cal.gamma == pytest.approx(g, abs=0.1)
    assert cal.log_loss < cal.log_loss_raw


def test_calibration_roundtrip(tmp_path):
    cal = BetaCalibration(alpha=0.1, beta=1.2, gamma=0.9, n_samples=10)
    cal.save(tmp_path / "c.json")
    assert BetaCalibration.load(tmp_path / "c.json").predict(0.4) == pytest.approx(cal.predict(0.4))


def test_price_at_uses_last_known_price():
    h = [(100, 0.4), (160, 0.5), (220, 0.6)]
    assert price_at(h, 99) is None
    assert price_at(h, 160) == 0.5
    assert price_at(h, 200) == 0.5


def test_decide_leg_rule():
    cal = BetaCalibration.identity()
    assert decide_leg(cal, 0.60, 0.50).action == "keep"  # edge 0.10 ≥ 0.05
    d = decide_leg(cal, 0.52, 0.50)
    assert d.action == "reduce" and d.keep_fraction == pytest.approx(0.4)
    assert decide_leg(cal, 0.48, 0.50).action == "close"


# ── position manager ─────────────────────────────────────────────────────────


def test_completion_limit_no_fees():
    # held at 0.46 → other leg up to 1/1.02 − 0.46 ≈ 0.5203
    assert completion_limit(0.46, NOFEE, 0.02) == pytest.approx(0.520, abs=1e-3)


def _manager(tmp_path, markets, books, **cfg):
    client = FakeClient(markets, books)
    return PositionManager(
        client, PaperExecutor(client), BetaCalibration.identity(),
        ManagerConfig(**{"shares_per_pair": 50, "budget_usdc": 1000, **cfg}), StateStore(tmp_path / "s.json"),
    ), client


def test_opens_balanced_pair(tmp_path):
    m = make_market()
    books = {"m1-up": OrderBook("m1-up", asks=[(0.46, 100)]), "m1-down": OrderBook("m1-down", asks=[(0.51, 100)])}
    mgr, _ = _manager(tmp_path, [m], books)
    mgr.step(now=NOW)
    (p,) = mgr.open_positions()
    assert p.up.shares == p.down.shares == 50
    assert p.cost == pytest.approx(50 * 0.97)
    assert StateStore(tmp_path / "s.json").load()[0].up.shares == 50


def test_partial_second_leg_then_calibration_closes_excess(tmp_path):
    m = make_market()
    books = {"m1-up": OrderBook("m1-up", asks=[(0.46, 100)]), "m1-down": OrderBook("m1-down", asks=[(0.51, 20)])}
    mgr, client = _manager(tmp_path, [m], books)
    mgr.step(now=NOW)
    (p,) = mgr.open_positions()
    # Down (pricier) bought first: 20; then Up matched to 20.
    assert (p.up.shares, p.down.shares) == (20, 20)

    # Now force an unmatched Up leg: 30 extra Up shares, no Down liquidity.
    p.up.shares, p.up.cost = 50, 50 * 0.46
    client.books = {
        "m1-up": OrderBook("m1-up", bids=[(0.40, 100)], asks=[(0.42, 100)]),  # mid 0.41 < bid? no: p=0.41 > 0.40
        "m1-down": OrderBook("m1-down", asks=[(0.70, 100)]),  # too expensive to complete
    }
    mgr.step(now=NOW)
    # identity: p_s = mid 0.41, bid 0.40 → edge 0.01 → keep 20% of 30 = 6 → sell 24
    assert p.up.shares == pytest.approx(26)
    assert p.realized_pnl == pytest.approx(24 * (0.40 - 0.46))


def test_unmatched_leg_completed_when_yield_allows(tmp_path):
    m = make_market()
    books = {"m1-up": OrderBook("m1-up", asks=[(0.46, 100)]), "m1-down": OrderBook("m1-down", asks=[(0.51, 100)])}
    mgr, client = _manager(tmp_path, [m], books, max_open_pairs=1)
    mgr.step(now=NOW)
    (p,) = mgr.open_positions()
    p.up.shares, p.up.cost = 80, 80 * 0.46
    mgr.step(now=NOW)
    assert p.up.shares == p.down.shares == 80


def test_settlement(tmp_path):
    m = make_market()
    books = {"m1-up": OrderBook("m1-up", asks=[(0.46, 100)]), "m1-down": OrderBook("m1-down", asks=[(0.51, 100)])}
    mgr, client = _manager(tmp_path, [m], books, max_open_pairs=1)
    mgr.step(now=NOW)
    client.markets["m1"] = make_market(closed=True, resolved_up=False)
    mgr.step(now=NOW)
    (p,) = mgr.positions
    assert p.status == "closed"
    assert p.realized_pnl == pytest.approx(50 * (1 - 0.97))
