"""Market data from Bitget's PUBLIC candle endpoint. No account and no API keys are used or needed.

Only CLOSED bars are returned: the newest bar Bitget sends is still forming, and stepping the engine on a partial
high/low would trigger simulated stops that the finished bar might not have touched.
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timezone
from typing import Callable

from ..types import Candle

# our name -> (Bitget spot granularity, seconds)
GRANULARITY = {"1m": ("1min", 60), "5m": ("5min", 300), "15m": ("15min", 900), "30m": ("30min", 1800),
               "1h": ("1h", 3600), "4h": ("4h", 14400), "1d": ("1day", 86400)}
URL = "https://api.bitget.com/api/v2/spot/market/candles"


def http_get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "polar/0.1 (paper trading, public data)"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


class BitgetFeed:
    def __init__(self, granularity: str = "1h", limit: int = 200, get: Callable[[str], dict] = http_get_json,
                 clock: Callable[[], float] = time.time):
        if granularity not in GRANULARITY:
            raise ValueError(f"granularity must be one of {sorted(GRANULARITY)}")
        self.granularity = granularity
        self._code, self.interval_s = GRANULARITY[granularity]
        self.limit, self._get, self._clock = limit, get, clock

    def closed_candles(self, symbol: str) -> list[Candle]:
        data = self._get(f"{URL}?symbol={symbol}&granularity={self._code}&limit={self.limit}")
        if data.get("code") != "00000":
            raise RuntimeError(f"bitget: {data.get('msg') or data}")
        now_ms = self._clock() * 1000
        out: dict[int, Candle] = {}
        for row in data.get("data", []):
            ts_ms = int(row[0])
            if ts_ms + self.interval_s * 1000 > now_ms:
                continue                                              # still forming
            ts = datetime.fromtimestamp(ts_ms / 1000, timezone.utc).replace(tzinfo=None)
            out[ts_ms] = Candle(ts, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]))
        return [out[k] for k in sorted(out)]
