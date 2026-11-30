"""Position manager — opens pairs, completes or manages unmatched legs, settles.

Each `step()`:

1. Settle positions whose market has resolved (winning shares pay $1).
2. For every open position with an unmatched leg (one side has more shares
   than the other, e.g. the second leg only partly filled):
   a. Try to *complete* the pair: buy the missing side if
      held-leg cost + other ask (fees incl.) still clears `min_yield`.
   b. Otherwise apply the beta-calibration rule: p_s = calibrated fair
      probability of the held leg; if p_s > best bid keep a portion
      (proportional to the edge), else sell the excess.
3. Scan for new pairs and open them (Up and Down bought separately), up to
   `max_open_pairs` and the USDC budget.

State lives in a JSON file (atomic replace), same approach as the other Cores.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .beta_calibration import BetaCalibration, LegDecision, decide_leg
from .client import (
    MIN_ORDER_SHARES,
    BinaryMarket,
    Executor,
    FeeSchedule,
    Fill,
    floor_shares,
    PolymarketClient,
)
from .pair_scanner import PairQuote, PairScanner, max_cost_for_yield

log = logging.getLogger(__name__)

DEFAULT_STATE = Path(__file__).parent / "data" / "state.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Leg:
    token_id: str
    shares: float = 0.0
    cost: float = 0.0  # USDC paid incl. fees for the shares still held

    @property
    def cost_per_share(self) -> float:
        return self.cost / self.shares if self.shares > 0 else 0.0

    def add(self, fill: Fill) -> None:
        self.shares += fill.shares
        self.cost += fill.notional + fill.fee

    def remove(self, shares: float) -> float:
        """Drop `shares` at average cost; returns the cost basis removed."""
        shares = min(shares, self.shares)
        basis = self.cost_per_share * shares
        self.shares -= shares
        self.cost -= basis
        if self.shares < 1e-9:
            self.shares, self.cost = 0.0, 0.0
        return basis


@dataclass
class Position:
    market_id: str
    question: str
    slug: str
    end_date: str | None
    up: Leg
    down: Leg
    fee_rate: float = 0.0
    fee_exponent: float = 1.0
    opened_at: str = field(default_factory=_now)
    status: str = "open"  # open | closed
    realized_pnl: float = 0.0
    unmatched_ref: float = 0.0  # excess size when the leg first became unmatched
    log: list[str] = field(default_factory=list)

    @property
    def fees(self) -> FeeSchedule:
        return FeeSchedule(self.fee_rate, self.fee_exponent)

    @property
    def matched(self) -> float:
        return min(self.up.shares, self.down.shares)

    @property
    def excess(self) -> tuple[str, float]:
        """(side holding the excess, excess shares) — side is "" when balanced."""
        d = self.up.shares - self.down.shares
        if abs(d) < 0.01:
            return "", 0.0
        return ("Up", d) if d > 0 else ("Down", -d)

    @property
    def cost(self) -> float:
        return self.up.cost + self.down.cost

    def leg(self, side: str) -> Leg:
        return self.up if side == "Up" else self.down

    def note(self, msg: str) -> None:
        self.log.append(f"{_now()} {msg}")
        log.info("[%s] %s", self.slug or self.market_id, msg)

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        d = dict(d)
        d["up"] = Leg(**d["up"])
        d["down"] = Leg(**d["down"])
        return cls(**d)


@dataclass
class ManagerConfig:
    min_yield: float = 0.02
    shares_per_pair: float = 50.0
    max_open_pairs: int = 5
    budget_usdc: float = 500.0  # max capital tied up in open positions
    min_order_shares: float = MIN_ORDER_SHARES
    full_keep_edge: float = 0.05  # p_s − bid at which the whole leg is kept
    max_sell_slippage: float = 0.02  # sell down to bid − this
    min_seconds_to_expiry: float = 120.0  # don't open pairs closer to expiry


class StateStore:
    def __init__(self, path: Path | str = DEFAULT_STATE):
        self.path = Path(path)

    def load(self) -> list[Position]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text())
        return [Position.from_dict(p) for p in raw.get("positions", [])]

    def save(self, positions: list[Position]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"updated": _now(), "positions": [asdict(p) for p in positions]}, indent=2))
        os.replace(tmp, self.path)


def completion_limit(held_cost_per_share: float, fees: FeeSchedule, min_yield: float) -> float:
    """Highest ask for the missing leg that keeps the pair at ≥ min_yield.

    Solves held + a + fee(a) ≤ 1/(1+min_yield); a + fee(a) is increasing in
    a for any fee rate < 1, so bisection is exact enough.
    """
    budget = max_cost_for_yield(min_yield) - held_cost_per_share
    if budget <= 0:
        return 0.0
    lo, hi = 0.0, 1.0
    for _ in range(50):
        mid = (lo + hi) / 2
        if mid + fees.per_share(mid) <= budget:
            lo = mid
        else:
            hi = mid
    return math.floor(lo * 1000) / 1000


class PositionManager:
    def __init__(
        self,
        client: PolymarketClient,
        executor: Executor,
        calibration: BetaCalibration | None = None,
        config: ManagerConfig | None = None,
        store: StateStore | None = None,
    ):
        self.client = client
        self.executor = executor
        self.config = config or ManagerConfig()
        self.store = store or StateStore()
        if calibration is None:
            log.warning("no calibration loaded — using identity (p_s = q_s)")
        self.calibration = calibration or BetaCalibration.identity()
        self.scanner = PairScanner(
            client,
            min_yield=self.config.min_yield,
            max_shares=self.config.shares_per_pair,
            min_shares=self.config.min_order_shares,
            min_seconds_to_expiry=self.config.min_seconds_to_expiry,
        )
        self.positions: list[Position] = self.store.load()

    # ── public ────────────────────────────────────────────────────────────

    def open_positions(self) -> list[Position]:
        return [p for p in self.positions if p.status == "open"]

    def capital_in_use(self) -> float:
        return sum(p.cost for p in self.open_positions())

    def step(self, markets: list[BinaryMarket] | None = None, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            for pos in self.open_positions():
                try:
                    self._manage(pos, now)
                except Exception as e:
                    log.exception("managing %s failed: %s", pos.slug, e)
            self._open_new(markets, now)
        finally:
            self.store.save(self.positions)

    # ── existing positions ────────────────────────────────────────────────

    def _manage(self, pos: Position, now: datetime) -> None:
        market = self.client.market(pos.market_id)
        if market is not None and market.closed:
            self._settle(pos, market)
            return
        side, excess = pos.excess
        if not side:
            pos.unmatched_ref = 0.0
            return
        if market is not None and not market.accepting_orders:
            return  # trading halted pre-resolution; wait for settlement
        if pos.unmatched_ref <= 0:
            pos.unmatched_ref = excess
        if self._try_complete(pos, side, excess):
            side, excess = pos.excess
            if not side:
                pos.unmatched_ref = 0.0
                return
        self._apply_calibration(pos, side, excess)

    def _try_complete(self, pos: Position, side: str, excess: float) -> bool:
        other = "Down" if side == "Up" else "Up"
        held = pos.leg(side)
        limit = completion_limit(held.cost_per_share, pos.fees, self.config.min_yield)
        if limit <= 0:
            return False
        book = self.client.order_book(pos.leg(other).token_id)
        if book.best_ask is None or book.best_ask > limit:
            return False
        if excess < self.config.min_order_shares:
            return False
        fill = self.executor.buy(pos.leg(other).token_id, excess, limit, pos.fees)
        if fill is None:
            return False
        pos.leg(other).add(fill)
        pos.note(f"completed pair: bought {fill.shares:.2f} {other} @ {fill.avg_price:.3f}")
        return True

    def _apply_calibration(self, pos: Position, side: str, excess: float) -> LegDecision | None:
        leg = pos.leg(side)
        book = self.client.order_book(leg.token_id)
        if book.best_bid is None:
            return None
        q = book.mid if book.mid is not None else book.best_bid
        d = decide_leg(self.calibration, q, book.best_bid, self.config.full_keep_edge)
        target_keep = d.keep_fraction * pos.unmatched_ref
        to_sell = excess - target_keep
        if to_sell < self.config.min_order_shares:
            # Small residual: sell it all only when the rule says close.
            if d.action != "close" or excess < self.config.min_order_shares:
                return d
            to_sell = excess
        limit = max(0.001, book.best_bid - self.config.max_sell_slippage)
        fill = self.executor.sell(leg.token_id, to_sell, limit, pos.fees)
        if fill is None:
            return d
        basis = leg.remove(fill.shares)
        pnl = fill.notional - fill.fee - basis
        pos.realized_pnl += pnl
        pos.note(
            f"{d.action} {side}: q={d.q:.3f} p_s={d.p_fair:.3f} bid={d.close_price:.3f} "
            f"sold {fill.shares:.2f} @ {fill.avg_price:.3f} pnl {pnl:+.2f}"
        )
        if pos.up.shares <= 0 and pos.down.shares <= 0:
            pos.status = "closed"
        return d

    def _settle(self, pos: Position, market: BinaryMarket) -> None:
        if market.resolved_up is None:
            return  # closed but not yet resolved
        win = pos.up if market.resolved_up else pos.down
        payout = win.shares
        pnl = payout - pos.cost
        pos.realized_pnl += pnl
        pos.note(f"resolved {'Up' if market.resolved_up else 'Down'}: payout {payout:.2f} pnl {pnl:+.2f}")
        pos.up = Leg(pos.up.token_id)
        pos.down = Leg(pos.down.token_id)
        pos.status = "closed"

    # ── new pairs ─────────────────────────────────────────────────────────

    def _open_new(self, markets: list[BinaryMarket] | None, now: datetime) -> None:
        held = {p.market_id for p in self.open_positions()}
        slots = self.config.max_open_pairs - len(held)
        if slots <= 0:
            return
        for q in self.scanner.scan(markets, now=now):
            if slots <= 0:
                break
            if q.market.market_id in held:
                continue
            budget = self.config.budget_usdc - self.capital_in_use()
            shares = floor_shares(min(q.shares, budget / q.avg_cost))
            if shares < self.config.min_order_shares:
                log.info("budget exhausted (%.2f USDC left)", budget)
                return
            if self._open_pair(q, shares):
                held.add(q.market.market_id)
                slots -= 1

    def _open_pair(self, q: PairQuote, shares: float) -> bool:
        m = q.market
        pos = Position(
            market_id=m.market_id,
            question=m.question,
            slug=m.slug,
            end_date=m.end_date.isoformat() if m.end_date else None,
            up=Leg(m.up_token),
            down=Leg(m.down_token),
            fee_rate=m.fees.rate,
            fee_exponent=m.fees.exponent,
        )
        # Buy the more expensive leg first: it is the one more likely to move
        # away, and an unfilled first leg leaves us flat instead of one-sided.
        order = [("Up", q.up_limit), ("Down", q.down_limit)]
        if q.down_ask > q.up_ask:
            order.reverse()
        (s1, lim1), (s2, lim2) = order
        f1 = self.executor.buy(pos.leg(s1).token_id, shares, lim1, m.fees)
        if f1 is None or f1.shares < self.config.min_order_shares:
            if f1 is not None:
                pos.leg(s1).add(f1)
                self.positions.append(pos)
                pos.note(f"first leg only {f1.shares:.2f} {s1}, below min order")
                return True
            log.info("first leg %s did not fill for %s", s1, m.slug)
            return False
        pos.leg(s1).add(f1)
        f2 = self.executor.buy(pos.leg(s2).token_id, f1.shares, lim2, m.fees)
        if f2 is not None:
            pos.leg(s2).add(f2)
        self.positions.append(pos)
        pos.note(
            f"opened pair {pos.up.shares:.2f} Up / {pos.down.shares:.2f} Down, "
            f"cost {pos.cost:.2f} (quote yield {q.top_yield:.2%})"
        )
        return True

    # ── reporting ─────────────────────────────────────────────────────────

    def summary(self) -> dict:
        open_ = self.open_positions()
        return {
            "open_positions": len(open_),
            "capital_in_use": round(self.capital_in_use(), 2),
            "realized_pnl": round(sum(p.realized_pnl for p in self.positions), 2),
            "unmatched": [
                {"market": p.slug or p.market_id, "side": p.excess[0], "shares": round(p.excess[1], 2)}
                for p in open_
                if p.excess[0]
            ],
        }
