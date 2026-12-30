"""Historical candles from Bitget's PUBLIC endpoint (no keys), cached as CSV outside the repo."""
from __future__ import annotations

import csv
import time
from datetime import datetime, timezone
from pathlib import Path

from .connectors.bitget_feed import GRANULARITY, http_get_json
from .types import Candle

CACHE = Path("~/.local/share/polar/data").expanduser()
URL = "https://api.bitget.com/api/v2/spot/market/history-candles"


def _row(r) -> Candle:
    return Candle(datetime.fromtimestamp(int(r[0]) / 1000, timezone.utc).replace(tzinfo=None), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))


def fetch(symbol: str, granularity: str, start: datetime, end: datetime | None = None, get=http_get_json, pause_s: float = 0.12) -> list[Candle]:
    code, step = GRANULARITY[granularity]
    end_ms = int((end or datetime.now(timezone.utc).replace(tzinfo=None)).replace(tzinfo=timezone.utc).timestamp() * 1000)
    start_ms = int(start.replace(tzinfo=timezone.utc).timestamp() * 1000)
    out: dict[int, Candle] = {}
    while end_ms > start_ms:
        d = get(f"{URL}?symbol={symbol}&granularity={code}&endTime={end_ms}&limit=200")
        if d.get("code") != "00000":
            raise RuntimeError(f"bitget: {d.get('msg')}")
        rows = d.get("data") or []
        if not rows:
            break
        for r in rows:
            out[int(r[0])] = _row(r)
        oldest = min(int(r[0]) for r in rows)
        if oldest >= end_ms:
            break
        end_ms = oldest
        time.sleep(pause_s)
    bar_ms = step * 1000
    now_ms = time.time() * 1000
    return [out[k] for k in sorted(out) if k >= start_ms and k + bar_ms <= now_ms]       # closed bars only


def cache_path(symbol: str, granularity: str) -> Path:
    return CACHE / f"{symbol}_{granularity}.csv"


def save(symbol: str, granularity: str, candles: list[Candle]) -> Path:
    p = cache_path(symbol, granularity)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        for c in candles:
            w.writerow([c.ts.isoformat(), c.open, c.high, c.low, c.close, c.volume])
    return p


def load(symbol: str, granularity: str) -> list[Candle]:
    with open(cache_path(symbol, granularity), newline="") as fh:
        return [Candle(datetime.fromisoformat(r["ts"]), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"]))
                for r in csv.DictReader(fh)]
