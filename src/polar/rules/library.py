"""The built-in rules."""
from __future__ import annotations

from ..types import Context, TradeIntent
from .base import Rule, Verdict


class RequireStop(Rule):
    """Every trade needs a stop on the losing side of the entry. No stop, no trade."""

    name = "require_stop"

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        if intent.risk_per_unit <= 0 or not intent.stop_is_valid:
            return self.reject(intent, f"stop {intent.stop} is not on the losing side of entry {intent.entry}")
        return self.approve(intent)


class MinRiskReward(Rule):
    """Reject trades whose target is missing or pays less than `minimum` times the risk."""

    name = "min_risk_reward"

    def __init__(self, minimum: float = 2.0):
        self.minimum = minimum

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        rr = intent.risk_reward
        if rr is None:
            return self.reject(intent, "no target, risk:reward cannot be checked")
        if rr < self.minimum:
            return self.reject(intent, f"risk:reward {rr:.2f} is below the minimum {self.minimum:.2f}")
        return self.approve(intent, f"risk:reward {rr:.2f}")


class RiskPerTrade(Rule):
    """Size the trade so that hitting the stop loses at most `risk_pct` of equity; cap notional by `max_leverage`."""

    name = "risk_per_trade"

    def __init__(self, risk_pct: float = 0.01, max_leverage: float = 3.0):
        self.risk_pct, self.max_leverage = risk_pct, max_leverage

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        equity = ctx.account.equity
        if equity <= 0 or intent.risk_per_unit <= 0:
            return self.reject(intent, "cannot size: no equity or zero risk per unit")
        allowed = min(equity * self.risk_pct / intent.risk_per_unit, equity * self.max_leverage / intent.entry)
        if intent.size is None or intent.size > allowed:
            return self.resize(intent, allowed, f"sized to risk {self.risk_pct:.2%} of equity (max leverage {self.max_leverage}x)")
        return self.approve(intent, "requested size is within the risk budget")


class MaxOpenPositions(Rule):
    name = "max_open_positions"

    def __init__(self, limit: int = 3):
        self.limit = limit

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        if len(ctx.positions) >= self.limit:
            return self.reject(intent, f"already {len(ctx.positions)} open positions (limit {self.limit})")
        return self.approve(intent)


class OnePositionPerSymbol(Rule):
    name = "one_position_per_symbol"

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        if any(p.symbol == intent.symbol for p in ctx.positions) or intent.symbol in ctx.ledger:
            return self.reject(intent, f"{intent.symbol} already has an open position")
        return self.approve(intent)


class DailyLossLimit(Rule):
    """No new entries once the day's loss reaches `limit_pct` of the day's starting equity."""

    name = "daily_loss_limit"

    def __init__(self, limit_pct: float = 0.03):
        self.limit_pct = limit_pct

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        floor = ctx.account.day_start_equity * (1 - self.limit_pct)
        if ctx.account.equity <= floor:
            return self.reject(intent, f"daily loss limit reached (equity {ctx.account.equity:.2f} <= {floor:.2f})")
        return self.approve(intent)


class DrawdownBreaker(Rule):
    """No new entries while equity is more than `limit_pct` below its peak."""

    name = "drawdown_breaker"

    def __init__(self, limit_pct: float = 0.10):
        self.limit_pct = limit_pct

    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        floor = ctx.account.peak_equity * (1 - self.limit_pct)
        if ctx.account.equity <= floor:
            return self.reject(intent, f"drawdown breaker tripped (equity {ctx.account.equity:.2f} <= {floor:.2f})")
        return self.approve(intent)
