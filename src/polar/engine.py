"""The engine wires the four parts together:

    cores propose  ->  rules gate  ->  connectors execute        guardians watch all of it

Fail-safe defaults: a crashing guardian halts entries, a crashing core is skipped, a close needs approval.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .connectors.base import Approver, Broker, DenyAll, Notifier
from .cores.base import Core
from .guardians.base import Action, Event, Guardian
from .rules.base import RuleSet, Verdict
from .types import Account, Candle, CloseRequest, Context, Position


@dataclass
class StepResult:
    opened: list[Position] = field(default_factory=list)
    closed: list[Position] = field(default_factory=list)
    rejected: list[Verdict] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)


class Engine:
    def __init__(self, cores: list[Core], rules: RuleSet, guardians: list[Guardian], broker: Broker,
                 notifier: Notifier | None = None, approver: Approver | None = None, history_limit: int = 500):
        names = [c.name for c in cores]
        if len(set(names)) != len(names):
            raise ValueError(f"core names must be unique: {names}")
        self.cores, self.rules, self.guardians, self.broker = cores, rules, guardians, broker
        self.notifier, self.approver = notifier, approver or DenyAll()
        self.history_limit = history_limit
        self.history: dict[str, list[Candle]] = {}
        self.ledger: dict[str, float] = {}           # what we believe is open: symbol -> signed size
        self.core_errors: dict[str, int] = {}
        self.paused: set[str] = set()
        self.halted = False
        self.halt_reason = ""
        self._peak = broker.equity()
        self._day = None
        self._day_start = self._peak

    # -- operator controls (humans only) ---------------------------------------------------------
    def resume(self) -> None:
        self.halted, self.halt_reason = False, ""
        self.paused.clear()
        self.core_errors.clear()

    def request_close(self, request: CloseRequest) -> bool:
        """The only path to a discretionary close: explicit approval, otherwise nothing happens."""
        if request.symbol not in {p.symbol for p in self.broker.positions()}:
            return False
        if not self.approver.approve_close(request):
            self._notify(f"close of {request.symbol} not approved ({request.requested_by})")
            return False
        self.broker.close(request.symbol)
        self.ledger.pop(request.symbol, None)
        self._notify(f"closed {request.symbol} (approved; requested by {request.requested_by})")
        return True

    # -- one step --------------------------------------------------------------------------------
    def step(self, now: datetime, candles: dict[str, Candle]) -> StepResult:
        res = StepResult()
        for sym, candle in candles.items():
            h = self.history.setdefault(sym, [])
            h.append(candle)
            del h[:-self.history_limit]
            for pos in self.broker.on_candle(sym, candle):
                self.ledger.pop(pos.symbol, None)
                res.closed.append(pos)
                self._notify(f"{pos.symbol} {pos.side.value} closed by its resting stop/target")

        equity = self.broker.equity()
        if self._day != now.date():
            self._day, self._day_start = now.date(), equity
        self._peak = max(self._peak, equity)

        ctx = self._context(now, equity)
        res.events = self._run_guardians(ctx)
        if self.halted:
            return res

        for core in self.cores:
            if core.name in self.paused:
                continue
            try:
                intents = core.on_bar(self._context(now, self.broker.equity()))
                self.core_errors[core.name] = 0
            except Exception as exc:                                   # a broken core must not take the engine down
                self.core_errors[core.name] = self.core_errors.get(core.name, 0) + 1
                self._notify(f"core {core.name} raised {type(exc).__name__}: {exc}")
                continue
            for intent in intents:
                verdict, _trail = self.rules.evaluate(intent, self._context(now, self.broker.equity()))
                if not verdict.ok:
                    res.rejected.append(verdict)
                    continue
                pos = self.broker.open(verdict.intent)
                self.ledger[pos.symbol] = pos.size * pos.side.sign
                res.opened.append(pos)
                self._notify(f"opened {pos.side.value} {pos.symbol} size {pos.size:.6g} entry {pos.entry} stop {pos.stop} target {pos.target} [{core.name}]")
            try:
                for req in core.close_requests(self._context(now, self.broker.equity())):
                    self.request_close(req)
            except Exception as exc:
                self._notify(f"core {core.name} close_requests raised {type(exc).__name__}: {exc}")
        return res

    # -- internals -------------------------------------------------------------------------------
    def _context(self, now: datetime, equity: float) -> Context:
        return Context(now=now, account=Account(equity, self._peak, self._day_start), positions=self.broker.positions(),
                       history=self.history, ledger=dict(self.ledger), core_errors=dict(self.core_errors))

    def _run_guardians(self, ctx: Context) -> list[Event]:
        events: list[Event] = []
        for g in self.guardians:
            try:
                events.extend(g.check(ctx))
            except Exception as exc:                                   # fail safe: a guardian that cannot check halts entries
                events.append(Event(g.name, Action.HALT_ENTRIES, f"guardian crashed: {type(exc).__name__}: {exc}"))
        for e in events:
            if e.action is Action.HALT_ENTRIES and not self.halted:
                self.halted, self.halt_reason = True, f"{e.guardian}: {e.message}"
            elif e.action is Action.PAUSE_CORE and e.target:
                self.paused.add(e.target)
            self._notify(f"[{e.action.value}] {e.guardian}: {e.message}")
        return events

    def _notify(self, text: str) -> None:
        if self.notifier:
            try:
                self.notifier.send(text)
            except Exception:
                pass                                                   # a dead notifier must never stop trading logic
