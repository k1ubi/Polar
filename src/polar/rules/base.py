"""Rules: everything a trade must satisfy (risk:reward, sizing, loss prevention). Cores cannot bypass them."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from enum import Enum

from ..types import Context, TradeIntent


class Status(str, Enum):
    APPROVE = "approve"
    RESIZE = "resize"      # approved, but the rule changed the intent (usually the size)
    REJECT = "reject"


@dataclass(frozen=True)
class Verdict:
    status: Status
    intent: TradeIntent
    rule: str
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not Status.REJECT


class Rule(ABC):
    name: str = "rule"

    @abstractmethod
    def evaluate(self, intent: TradeIntent, ctx: Context) -> Verdict:
        ...

    def approve(self, intent: TradeIntent, reason: str = "") -> Verdict:
        return Verdict(Status.APPROVE, intent, self.name, reason)

    def reject(self, intent: TradeIntent, reason: str) -> Verdict:
        return Verdict(Status.REJECT, intent, self.name, reason)

    def resize(self, intent: TradeIntent, size: float, reason: str) -> Verdict:
        return Verdict(Status.RESIZE, replace(intent, size=size), self.name, reason)


class RuleSet:
    """Runs rules in order. The first rejection stops the chain; resizes carry forward to the next rule."""

    def __init__(self, rules: list[Rule]):
        self.rules = list(rules)

    def evaluate(self, intent: TradeIntent, ctx: Context) -> tuple[Verdict, list[Verdict]]:
        trail: list[Verdict] = []
        current = intent
        for rule in self.rules:
            v = rule.evaluate(current, ctx)
            trail.append(v)
            if not v.ok:
                return v, trail
            current = v.intent
        if current.size is None or current.size <= 0:
            v = Verdict(Status.REJECT, current, "ruleset", "no rule produced a positive size (add a sizing rule)")
            trail.append(v)
            return v, trail
        return Verdict(Status.APPROVE, current, "ruleset", "all rules passed"), trail
