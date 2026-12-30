"""The engine wires the four parts together:

    cores propose  ->  rules gate  ->  connectors execute        guardians watch all of it

Fail-safe defaults: a crashing guardian halts entries, a crashing core is skipped, a close needs approval,
and an unanswered close request pauses new entries until a human decides.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime

from .connectors.base import Approver, Broker, DenyAll, Notifier
from .cores.base import Core
from .guardians.base import Action, Event, Guardian
from .rules.base import RuleSet, Verdict
from .types import Account, Candle, CloseRequest, Context, Position, Side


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
        self.recent_events: deque[str] = deque(maxlen=20)
        self._active_events: set[tuple] = set()      # events already announced and still firing
        self._peak = broker.equity()
        self._day = None
        self._day_start = self._peak

    # -- operator controls (humans only) ---------------------------------------------------------
    def resume(self) -> None:
        self.halted, self.halt_reason = False, ""
        self.paused.clear()
        self.core_errors.clear()
        self._active_events.clear()

    def halt(self, reason: str) -> None:
        """Stop NEW entries. Open positions keep their stop and target."""
        if not self.halted:
            self.halted, self.halt_reason = True, reason

    def set_core_paused(self, name: str, paused: bool) -> bool:
        if name not in {c.name for c in self.cores}:
            return False
        (self.paused.add if paused else self.paused.discard)(name)
        if not paused:
            self.core_errors.pop(name, None)
        return True

    def request_close(self, request: CloseRequest) -> bool:
        """A discretionary close asked for by a core: explicit approval, otherwise nothing happens.
        An unanswered request (timeout or error) pauses new entries until a human decides."""
        if request.symbol not in {p.symbol for p in self.broker.positions()}:
            return False
        if not self.approver.approve_close(request):
            if self.approver.outcome in ("timeout", "error"):
                self.halt(f"no answer to the close request for {request.symbol} ({request.requested_by})")
                self._notify(f"⏸ No answer about closing {request.symbol}. New entries are paused and the position stays open. "
                             f"Resume from the menu when you have decided.")
            else:
                self._notify(f"🛑 Close of {request.symbol} not approved ({request.requested_by})")
            return False
        return self._close(request.symbol, f"approved; requested by {request.requested_by}")

    def close_by_operator(self, symbol: str) -> bool:
        """Close a position because a human explicitly confirmed it (the bot's two-step confirmation)."""
        if symbol not in {p.symbol for p in self.broker.positions()}:
            return False
        return self._close(symbol, "confirmed by you")

    def _close(self, symbol: str, why: str) -> bool:
        self.broker.close(symbol)
        self.ledger.pop(symbol, None)
        info = self.broker.last_close(symbol)
        pnl = f" ({info[1]:+.2f})" if info else ""
        self._notify(f"🏁 Closed {symbol}{pnl} — {why}")
        return True

    # -- data ------------------------------------------------------------------------------------
    def warm_up(self, symbol: str, candles: list[Candle]) -> None:
        """Give cores history without trading on it (used when the service starts)."""
        h = self.history.setdefault(symbol, [])
        known = {c.ts for c in h}
        h.extend(c for c in candles if c.ts not in known)
        h.sort(key=lambda c: c.ts)
        del h[:-self.history_limit]

    def watch(self, now: datetime) -> list[Event]:
        """Run the guardians without a new bar, so stale data or a drifting broker is noticed between bars."""
        return self._run_guardians(self._context(now, self.broker.equity()))

    # -- one step --------------------------------------------------------------------------------
    @property
    def peak_equity(self) -> float:
        return self._peak

    @property
    def day_start_equity(self) -> float:
        return self._day_start

    def observe(self, candles: dict[str, Candle]) -> StepResult:
        """Take in bars without letting cores trade on them: history and resting stops/targets only.
        Used for bars that arrived late (after downtime), so nothing is opened at a stale price."""
        res = StepResult()
        self._ingest(candles, res)
        return res

    def export_state(self) -> dict:
        return {"halted": self.halted, "halt_reason": self.halt_reason, "paused": sorted(self.paused), "peak": self._peak,
                "day": self._day.isoformat() if self._day else None, "day_start": self._day_start, "ledger": self.ledger}

    def import_state(self, d: dict) -> None:
        self.halted, self.halt_reason, self.paused = bool(d.get("halted")), d.get("halt_reason", ""), set(d.get("paused", []))
        self._peak, self._day_start = d.get("peak", self._peak), d.get("day_start", self._day_start)
        self._day = datetime.fromisoformat(d["day"]).date() if d.get("day") else None
        self.ledger = dict(d.get("ledger", {}))

    def step(self, now: datetime, candles: dict[str, Candle]) -> StepResult:
        res = StepResult()
        self._ingest(candles, res)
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
                self._notify(f"⚠️ Core {core.name} raised {type(exc).__name__}: {exc}")
                continue
            for intent in intents:
                verdict, _trail = self.rules.evaluate(intent, self._context(now, self.broker.equity()))
                if not verdict.ok:
                    res.rejected.append(verdict)
                    self._notify(f"🚫 Rule {verdict.rule} rejected {intent.side.value} {intent.symbol}: {verdict.reason}")
                    continue
                pos = self.broker.open(verdict.intent)
                pos.opened_at = now
                self.ledger[pos.symbol] = pos.size * pos.side.sign
                res.opened.append(pos)
                icon = "🟢" if pos.side is Side.LONG else "🔴"
                rr = verdict.intent.risk_reward
                self._notify(f"{icon} Opened {pos.side.value.upper()} {pos.symbol} [{core.name}]\n"
                             f"size {pos.size:.6g} @ {pos.entry:g}\n🛑 stop {pos.stop:g}   🎯 target {pos.target if pos.target is None else format(pos.target, 'g')}"
                             + (f"   R:R {rr:.2f}" if rr else ""))
            try:
                for req in core.close_requests(self._context(now, self.broker.equity())):
                    self.request_close(req)
            except Exception as exc:
                self._notify(f"⚠️ Core {core.name} close_requests raised {type(exc).__name__}: {exc}")
        return res

    # -- internals -------------------------------------------------------------------------------
    def _ingest(self, candles: dict[str, Candle], res: StepResult) -> None:
        for sym, candle in candles.items():
            h = self.history.setdefault(sym, [])
            h.append(candle)
            del h[:-self.history_limit]
            for pos in self.broker.on_candle(sym, candle):
                self.ledger.pop(pos.symbol, None)
                res.closed.append(pos)
                info = self.broker.last_close(pos.symbol)
                if info:
                    icon, label = ("🎯", "Target hit") if info[2] == "target" else ("🛑", "Stop hit")
                    self._notify(f"{icon} {label}: {pos.symbol} {pos.side.value} closed at {info[0]:g} ({info[1]:+.2f})")
                else:
                    self._notify(f"🏁 {pos.symbol} {pos.side.value} closed by its resting stop/target")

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
        keys = {(e.guardian, e.action, e.target, e.message) for e in events}
        for e in events:
            if e.action is Action.HALT_ENTRIES:
                self.halt(f"{e.guardian}: {e.message}")
            elif e.action is Action.PAUSE_CORE and e.target:
                self.paused.add(e.target)
            if (e.guardian, e.action, e.target, e.message) not in self._active_events:      # announce each problem once
                icon = {"ALERT": "⚠️", "PAUSE_CORE": "⏸", "HALT_ENTRIES": "🚨"}.get(e.action.name, "⚠️")
                self.recent_events.append(f"{icon} {e.guardian}: {e.message}")
                self._notify(f"{icon} {e.guardian}: {e.message}" + ("\nNew entries are halted." if e.action is Action.HALT_ENTRIES else ""))
        self._active_events = keys
        return events

    def _notify(self, text: str) -> None:
        if self.notifier:
            try:
                self.notifier.send(text)
            except Exception:
                pass                                                   # a dead notifier must never stop trading logic
