"""The long-running loop behind `polar run`: fetch closed bars, step the engine, serve the Telegram bot, save state."""
from __future__ import annotations

import signal
import time
from datetime import datetime, timezone
from typing import Callable

from . import state as state_mod


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Runner:
    def __init__(self, engine, feed, symbols: list[str], bot=None, state_path: str | None = None, fetch_every_s: float = 30,
                 poll_s: float = 1.5, utcnow: Callable[[], datetime] = utcnow, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.engine, self.feed, self.symbols, self.bot, self.state_path = engine, feed, list(symbols), bot, state_path
        self.fetch_every_s, self.poll_s, self._utcnow, self._clock, self._sleep = fetch_every_s, poll_s, utcnow, clock, sleep
        self.seen: dict[str, str] = {}
        self.feed_down = False
        self.last_bar: datetime | None = None
        self._last_fetch = -1e9
        self._saved = ""
        self._stop = False
        if bot:
            bot.extra_status = self.status_line

    # -- lifecycle -------------------------------------------------------------------------------
    def start(self) -> None:
        if self.state_path:
            self.seen = state_mod.load(self.state_path, self.engine)
        for sym in self.symbols:
            candles = self.feed.closed_candles(sym)
            cutoff = datetime.fromisoformat(self.seen[sym]) if sym in self.seen else (candles[-1].ts if candles else None)
            self.engine.warm_up(sym, [c for c in candles if cutoff is not None and c.ts <= cutoff])   # history only: no trading on the past
            if cutoff is not None:
                self.seen[sym] = cutoff.isoformat()
                self.last_bar = max(filter(None, [self.last_bar, cutoff]))
        if self.bot:
            self.bot.setup()
        e = self.engine
        self.engine._notify(f"🟢 Polar is online (paper) · {self.feed.granularity} bars · {', '.join(self.symbols)}\n"
                            f"💵 Equity {e.broker.equity():,.2f} · positions {len(e.broker.positions())} · "
                            + ("🚨 entries HALTED: " + e.halt_reason if e.halted else "entries running")
                            + ("\nSend /menu for the control panel." if self.bot else ""))
        self._persist()

    def stop(self, *_args) -> None:
        self._stop = True

    def run_forever(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.start()
        while not self._stop:
            self.tick()
            self._sleep(self.poll_s)
        self.engine._notify("🔴 Polar stopped. Open positions keep their resting stop/target in the paper broker's state.")
        self._persist()
        if self.engine.notifier:
            self.engine.notifier.flush()

    # -- one pass --------------------------------------------------------------------------------
    def tick(self) -> None:
        if self.bot:
            self.bot.poll()
        if self._clock() - self._last_fetch >= self.fetch_every_s:
            self._last_fetch = self._clock()
            self._fetch_and_step(self._utcnow())
        self._persist()
        if self.engine.notifier:
            self.engine.notifier.pump()

    def _fetch_and_step(self, now: datetime) -> None:
        new: dict[datetime, dict] = {}
        for sym in self.symbols:
            try:
                candles = self.feed.closed_candles(sym)
            except Exception as exc:
                if not self.feed_down:
                    self.feed_down = True
                    self.engine._notify(f"📡 Price feed problem: {type(exc).__name__}: {exc}\nRetrying; entries halt if data goes stale.")
                continue
            last = datetime.fromisoformat(self.seen[sym]) if sym in self.seen else None
            for c in candles:
                if last is None or c.ts > last:
                    new.setdefault(c.ts, {})[sym] = c
        if new and self.feed_down:
            self.feed_down = False
            self.engine._notify("📡 Price feed is back.")
        for ts in sorted(new):
            bars = new[ts]
            fresh = (now - ts).total_seconds() <= 2 * self.feed.interval_s + self.fetch_every_s
            if fresh:
                self.engine.step(now, bars)
            else:
                self.engine.observe(bars)                              # late bars: exits only, never new entries at old prices
            for sym, c in bars.items():
                self.seen[sym] = c.ts.isoformat()
            self.last_bar = ts
        self.engine.watch(now)                                         # guardians also run between bars

    # -- helpers ---------------------------------------------------------------------------------
    def status_line(self) -> str:
        bar = f"🕒 Last closed {self.feed.granularity} bar: {self.last_bar:%Y-%m-%d %H:%M} UTC" if self.last_bar else "🕒 No bar yet"
        return bar + ("\n📡 Price feed DOWN" if self.feed_down else "")

    def _persist(self) -> None:
        if not self.state_path:
            return
        text = state_mod.dump(self.engine, self.seen)
        if text != self._saved:
            state_mod.save(self.state_path, text)
            self._saved = text
