"""Replay history through the SAME engine (cores -> rules -> broker) and measure what happened.

Honest-by-construction details:
  * decisions at bar i use only bars <= i; the entry is that bar's close and the stop/target are checked from the next bar on
  * costs: `fee_rate` is charged on both the entry and the exit notional (fee + slippage, per side)
  * a bar that touches both stop and target counts as the stop (the paper broker assumes the worst)
  * the drawdown breaker and the guardians are left out (they would end a run early); max drawdown is reported instead
  * results are reported separately for an in-sample and an out-of-sample period, so a rule is never judged on the data it was shaped on
"""
from __future__ import annotations

import copy
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .connectors.base import ConsoleNotifier, Notifier
from .connectors.paper import PaperBroker
from .factory import build_engine
from .types import Candle


class _Silent(Notifier):
    def send(self, text: str) -> None:
        pass


@dataclass
class Trade:
    symbol: str
    side: str
    opened: datetime
    closed: datetime
    r: float                 # P&L in units of the initial risk, after costs
    pnl: float
    why: str
    hours: float


@dataclass
class Result:
    trades: list[Trade] = field(default_factory=list)
    start_equity: float = 0.0
    end_equity: float = 0.0
    max_drawdown: float = 0.0
    rejected: dict[str, int] = field(default_factory=dict)

    def summary(self, trades: list[Trade] | None = None) -> dict:
        t = self.trades if trades is None else trades
        n = len(t)
        if n == 0:
            return {"n": 0}
        rs = [x.r for x in t]
        wins = [x for x in rs if x > 0]
        losses = [x for x in rs if x <= 0]
        gross_w, gross_l = sum(wins), -sum(losses)
        holds = sorted(x.hours for x in t)
        overnight = sum(1 for x in t if x.closed.date() != x.opened.date()) / n
        return {"n": n, "win": len(wins) / n, "avg_r": statistics.fmean(rs), "median_r": statistics.median(rs),
                "pf": (gross_w / gross_l) if gross_l else float("inf"), "total_r": sum(rs),
                "median_hold_h": holds[n // 2], "overnight": overnight,
                "longs": sum(1 for x in t if x.side == "long"), "shorts": sum(1 for x in t if x.side == "short")}


def prepare_config(cfg: dict, core_overrides: dict | None = None, fee_rate: float = 0.0009, equity: float = 10_000.0) -> dict:
    c = copy.deepcopy(cfg)
    c["telegram"] = {"enabled": False}
    c["guardians"] = []                                           # live-only watchers
    c["rules"] = [r for r in c.get("rules", []) if r.get("type") != "drawdown_breaker"]
    c.setdefault("broker", {})["paper"] = {"equity": equity, "fee_rate": fee_rate}
    if core_overrides:
        for core in c["cores"]:
            core.update(core_overrides)
    return c


def run(cfg: dict, data: dict[str, list[Candle]], start: datetime | None = None, end: datetime | None = None) -> Result:
    engine = build_engine(cfg)
    engine.notifier = _Silent()
    broker: PaperBroker = engine.broker                           # type: ignore[assignment]
    by_ts: dict[datetime, dict[str, Candle]] = defaultdict(dict)
    for sym, candles in data.items():
        for c in candles:
            by_ts[c.ts][sym] = c
    res = Result(start_equity=broker.equity())
    rejected: dict[str, int] = defaultdict(int)
    peak, seen_closed = broker.equity(), 0
    for ts in sorted(by_ts):
        if (end and ts >= end):
            break
        step = engine.step(ts, by_ts[ts])
        for v in step.rejected:
            rejected[v.rule] += 1
        while seen_closed < len(broker.closed):
            pos, exit_px, pnl, why = broker.closed[seen_closed]
            seen_closed += 1
            risk = abs(pos.entry - pos.stop) * pos.size
            opened = pos.opened_at or ts
            if not start or opened >= start:
                res.trades.append(Trade(pos.symbol, pos.side.value, opened, ts, pnl / risk if risk else 0.0, pnl, why, (ts - opened).total_seconds() / 3600))
        eq = broker.equity()
        peak = max(peak, eq)
        res.max_drawdown = max(res.max_drawdown, (peak - eq) / peak if peak else 0)
    res.end_equity = broker.equity()
    res.rejected = dict(rejected)
    return res


def fmt(s: dict) -> str:
    if not s.get("n"):
        return "n=0"
    return (f"n={s['n']:4d}  win {s['win']:4.0%}  avgR {s['avg_r']:+.2f}  PF {min(s['pf'], 99):4.2f}  totalR {s['total_r']:+7.1f}  "
            f"hold~{s['median_hold_h']:.0f}h  overnight {s['overnight']:.0%}  L/S {s['longs']}/{s['shorts']}")


GATES = ["gate_volume", "gate_spread", "gate_congestion", "gate_trend", "gate_confirm"]


def _report(label: str, res: Result, split: datetime | None) -> None:
    if split:
        a = [t for t in res.trades if t.opened < split]
        b = [t for t in res.trades if t.opened >= split]
        print(f"{label:24s} IN  {fmt(res.summary(a))}\n{'':24s} OUT {fmt(res.summary(b))}")
    else:
        print(f"{label:24s} {fmt(res.summary())}  maxDD {res.max_drawdown:.1%}")


def main(argv: list[str]) -> int:
    """polar backtest <config.toml> [--symbols A,B] [--split YYYY-MM-DD] [--ablate] [--fee 0.0009] [--set key=value ...]"""
    import tomllib

    from . import data as data_mod
    if not argv:
        print(main.__doc__)
        return 2
    args = list(argv)
    cfg = tomllib.load(open(args.pop(0), "rb"))

    def opt(name, default=None):
        if name in args:
            i = args.index(name)
            v = args[i + 1]
            del args[i:i + 2]
            return v
        return default
    ablate = "--ablate" in args
    args = [a for a in args if a != "--ablate"]
    symbols = (opt("--symbols") or ",".join(dict.fromkeys(s for c in cfg["cores"] for s in c.get("symbols", [])))).split(",")
    split_arg = opt("--split")
    split = datetime.fromisoformat(split_arg) if split_arg else None
    fee = float(opt("--fee", 0.0009))
    sets = {}
    while "--set" in args:
        k, _, v = opt("--set").partition("=")
        sets[k] = {"true": True, "false": False}.get(v.lower(), float(v) if v.replace(".", "", 1).isdigit() else v)
    cfg["cores"] = [dict(c, symbols=symbols) for c in cfg["cores"]]
    hist = {s: data_mod.load(s, "1h") for s in symbols}
    print(f"{len(symbols)} symbols, {sum(len(v) for v in hist.values()):,} bars, fee {fee:.2%}/side, split {split.date() if split else 'none'}")
    variants = {"all gates on": {}}
    if ablate:
        variants["no gates (raw breakout)"] = {g: False for g in GATES}
        for g in GATES:
            variants[f"without {g[5:]}"] = {g: False}
    for label, ov in variants.items():
        res = run(prepare_config(cfg, {**sets, **ov}, fee_rate=fee), hist)
        _report(label, res, split)
    return 0
