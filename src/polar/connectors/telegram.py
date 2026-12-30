"""Telegram transport and notifier. Stdlib only. The bot token and chat id come from the environment, never the repo.

Messages are buffered and sent at most once per `min_interval_s` (Telegram allows about one message per second per chat),
so a burst of events becomes one message instead of being throttled or dropped.
"""
from __future__ import annotations

import json
import time
import urllib.request
from typing import Callable

from .base import Notifier

Transport = Callable[[str, dict], dict]


def http_transport(token: str) -> Transport:
    def call(method: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.load(resp)
    return call


class TelegramNotifier(Notifier):
    MAX_CHARS, MAX_BUFFER = 3500, 100

    def __init__(self, chat_id: int | str, transport: Transport, min_interval_s: float = 1.5,
                 clock: Callable[[], float] = time.monotonic):
        self.chat_id, self.transport, self.min_interval_s, self._clock = chat_id, transport, min_interval_s, clock
        self._buf: list[str] = []
        self._last = -1e9

    def send(self, text: str) -> None:
        self._buf.append(text)
        del self._buf[:-self.MAX_BUFFER]
        self.pump()

    def pump(self) -> None:
        if self._buf and self._clock() - self._last >= self.min_interval_s:
            self.flush()

    def flush(self) -> None:
        """Send everything buffered now (in as few messages as the size limit allows)."""
        buf, self._buf = self._buf, []
        chunk = ""
        for text in buf:
            if chunk and len(chunk) + len(text) + 2 > self.MAX_CHARS:
                self._deliver(chunk)
                chunk = ""
            chunk = f"{chunk}\n\n{text}" if chunk else text
        if chunk:
            self._deliver(chunk)

    def _deliver(self, text: str) -> None:
        self._last = self._clock()
        try:
            self.transport("sendMessage", {"chat_id": self.chat_id, "text": text[:4000]})
        except Exception:
            pass                                                       # a dead notifier must never stop trading logic
