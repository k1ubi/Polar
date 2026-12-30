"""Replay a CSV of candles through the engine on the paper broker. Columns: ts,symbol,open,high,low,close,volume."""
from __future__ import annotations

import csv
import sys
from collections import defaultdict
from datetime import datetime

from .connectors.paper import PaperBroker
from .factory import build_engine, load_config
from .types import Candle


def load_candles(path: str) -> dict[datetime, dict[str, Candle]]:
    by_ts: dict[datetime, dict[str, Candle]] = defaultdict(dict)
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            ts = datetime.fromisoformat(row["ts"])
            by_ts[ts][row["symbol"]] = Candle(ts, float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), float(row.get("volume") or 0))
    return dict(sorted(by_ts.items()))


def main(argv: list[str]) -> int:
    use_telegram = "--telegram" in argv
    argv = [a for a in argv if a != "--telegram"]
    if len(argv) != 2:
        print("usage: polar replay <config.toml> <candles.csv> [--telegram]", file=sys.stderr)
        return 2
    cfg = load_config(argv[0])
    if not use_telegram:
        cfg["telegram"] = {"enabled": False}          # a replay prints to the console; it must not compete with the service for the bot
    engine = build_engine(cfg)
    start = engine.broker.equity()
    opened = rejected = 0
    for ts, candles in load_candles(argv[1]).items():
        res = engine.step(ts, candles)
        opened, rejected = opened + len(res.opened), rejected + len(res.rejected)
    b = engine.broker
    wins = sum(1 for _p, _x, pnl, _w in getattr(b, "closed", []) if pnl > 0) if isinstance(b, PaperBroker) else 0
    n = len(b.closed) if isinstance(b, PaperBroker) else 0
    print(f"opened {opened}, rejected by rules {rejected}, closed {n} ({wins} winners), open now {len(b.positions())}")
    print(f"equity {start:.2f} -> {b.equity():.2f}" + (f"   HALTED: {engine.halt_reason}" if engine.halted else ""))
    if engine.notifier:
        engine.notifier.flush()
    return 0
