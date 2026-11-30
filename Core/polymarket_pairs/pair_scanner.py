"""Pair yield scanner.

Buying one Up and one Down share of the same market pays exactly $1 at
resolution, whichever way BTC moves. The pair yield is

    Y_pair = 1 / (c_Up + c_Down) − 1

with c_Up, c_Down the ask prices. Fees are added to each leg's cost
(fee per share = rate × (p(1−p))**exponent), so the yield used for the
decision is

    Y_pair = 1 / (c_Up + f(c_Up) + c_Down + f(c_Down)) − 1

A pair is opened only if Y_pair ≥ min_yield (default 2%). Depth is walked
level by level on both books so the size we report is the size where every
*marginal* pair still clears the threshold.

Example (no fees): Up 0.46 + Down 0.51 = 0.97 → 1/0.97 − 1 = 3.09% → open.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from .client import MIN_ORDER_SHARES, BinaryMarket, FeeSchedule, OrderBook, PolymarketClient

log = logging.getLogger(__name__)

DEFAULT_MIN_YIELD = 0.02


def pair_yield(c_up: float, c_down: float, fee_up: float = 0.0, fee_down: float = 0.0) -> float:
    """Y = 1/(c_up + c_down + per-share fees) − 1."""
    cost = c_up + c_down + fee_up + fee_down
    if cost <= 0:
        raise ValueError("pair cost must be positive")
    return 1.0 / cost - 1.0


def max_cost_for_yield(min_yield: float) -> float:
    """Largest all-in pair cost that still yields `min_yield`."""
    return 1.0 / (1.0 + min_yield)


@dataclass(frozen=True)
class PairQuote:
    market: BinaryMarket
    up_ask: float
    down_ask: float
    top_yield: float  # at best asks, fees included
    shares: float  # pair size fillable with every marginal pair ≥ min_yield
    avg_cost: float  # all-in cost per pair over `shares` (incl. fees)
    up_limit: float  # worst Up price used
    down_limit: float  # worst Down price used

    @property
    def avg_yield(self) -> float:
        return 1.0 / self.avg_cost - 1.0 if self.avg_cost > 0 else 0.0

    @property
    def expected_profit(self) -> float:
        return self.shares * (1.0 - self.avg_cost)


def evaluate_pair(
    market: BinaryMarket,
    up_book: OrderBook,
    down_book: OrderBook,
    min_yield: float = DEFAULT_MIN_YIELD,
    max_shares: float = float("inf"),
    fees: FeeSchedule | None = None,
) -> PairQuote | None:
    """Price a pair against both books. None if the books are empty."""
    fees = fees or market.fees
    if not up_book.asks or not down_book.asks:
        return None
    ua, da = up_book.asks[0][0], down_book.asks[0][0]
    top = pair_yield(ua, da, fees.per_share(ua), fees.per_share(da))

    cap = max_cost_for_yield(min_yield)
    i = j = 0
    rem_u, rem_d = up_book.asks[0][1], down_book.asks[0][1]
    shares = cost = 0.0
    u_lim, d_lim = ua, da
    while i < len(up_book.asks) and j < len(down_book.asks) and shares < max_shares:
        pu, pd = up_book.asks[i][0], down_book.asks[j][0]
        unit = pu + fees.per_share(pu) + pd + fees.per_share(pd)
        if unit > cap + 1e-12:
            break
        q = min(rem_u, rem_d, max_shares - shares)
        shares += q
        cost += q * unit
        u_lim, d_lim = pu, pd
        rem_u -= q
        rem_d -= q
        if rem_u <= 1e-12:
            i += 1
            rem_u = up_book.asks[i][1] if i < len(up_book.asks) else 0.0
        if rem_d <= 1e-12:
            j += 1
            rem_d = down_book.asks[j][1] if j < len(down_book.asks) else 0.0

    return PairQuote(
        market=market,
        up_ask=ua,
        down_ask=da,
        top_yield=top,
        shares=shares,
        avg_cost=cost / shares if shares > 0 else ua + da + fees.per_share(ua) + fees.per_share(da),
        up_limit=u_lim,
        down_limit=d_lim,
    )


class PairScanner:
    """Scan active BTC Up/Down markets for pairs that clear the yield threshold."""

    def __init__(
        self,
        client: PolymarketClient,
        min_yield: float = DEFAULT_MIN_YIELD,
        max_shares: float = float("inf"),
        min_shares: float = MIN_ORDER_SHARES,
        min_seconds_to_expiry: float = 60.0,
    ):
        self.client = client
        self.min_yield = min_yield
        self.max_shares = max_shares
        self.min_shares = min_shares
        self.min_seconds_to_expiry = min_seconds_to_expiry

    def quote(self, market: BinaryMarket) -> PairQuote | None:
        up = self.client.order_book(market.up_token)
        down = self.client.order_book(market.down_token)
        return evaluate_pair(market, up, down, self.min_yield, self.max_shares)

    def scan(
        self,
        markets: list[BinaryMarket] | None = None,
        now: datetime | None = None,
        include_rejected: bool = False,
    ) -> list[PairQuote]:
        """Quotes sorted by top yield (best first). By default only tradeable ones."""
        now = now or datetime.now(timezone.utc)
        markets = markets if markets is not None else self.client.active_updown_markets(now=now)
        out: list[PairQuote] = []
        for m in markets:
            if m.closed or not m.accepting_orders:
                continue
            ttl = m.seconds_to_expiry(now)
            if ttl is not None and ttl < self.min_seconds_to_expiry:
                continue
            try:
                q = self.quote(m)
            except Exception as e:  # one bad book shouldn't kill the scan
                log.warning("book fetch failed for %s: %s", m.slug or m.market_id, e)
                continue
            if q is None:
                continue
            if include_rejected or self.is_tradeable(q):
                out.append(q)
        return sorted(out, key=lambda q: q.top_yield, reverse=True)

    def is_tradeable(self, q: PairQuote) -> bool:
        return q.top_yield >= self.min_yield and q.shares >= self.min_shares
