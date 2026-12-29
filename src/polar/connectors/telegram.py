"""Telegram connector: notifications and the explicit-approval gate for closing positions. Stdlib only.

The bot token and chat id come from the environment (never from the repo). Only messages from the configured
chat id can approve anything; timeout, error or any other answer means NO.
"""
from __future__ import annotations

import json
import time
import urllib.request
from typing import Callable

from ..types import CloseRequest
from .base import Approver, Notifier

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
    def __init__(self, chat_id: int | str, transport: Transport):
        self.chat_id, self.transport = chat_id, transport

    def send(self, text: str) -> None:
        self.transport("sendMessage", {"chat_id": self.chat_id, "text": text})


class TelegramApprover(Approver):
    """Asks in the chat and waits for `/approve <id>`. `/deny <id>` or silence until the timeout means no."""

    def __init__(self, chat_id: int | str, transport: Transport, timeout_s: float = 300, poll_s: float = 2,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.chat_id, self.transport, self.timeout_s, self.poll_s = chat_id, transport, timeout_s, poll_s
        self._clock, self._sleep = clock, sleep
        self._offset = 0
        self._seq = 0

    def approve_close(self, request: CloseRequest) -> bool:
        self._seq += 1
        rid = str(self._seq)
        try:
            self.transport("sendMessage", {"chat_id": self.chat_id, "text":
                f"Close {request.symbol}? requested by {request.requested_by}: {request.reason}\n"
                f"Reply /approve {rid} or /deny {rid} (no answer = no close)"})
            deadline = self._clock() + self.timeout_s
            while self._clock() < deadline:
                for update in self.transport("getUpdates", {"offset": self._offset, "timeout": 0}).get("result", []):
                    self._offset = max(self._offset, update["update_id"] + 1)
                    msg = update.get("message") or {}
                    if str((msg.get("chat") or {}).get("id")) != str(self.chat_id):
                        continue                                     # anyone else's message is ignored
                    text = (msg.get("text") or "").strip()
                    if text == f"/approve {rid}":
                        return True
                    if text == f"/deny {rid}":
                        return False
                self._sleep(self.poll_s)
        except Exception:
            return False
        return False
