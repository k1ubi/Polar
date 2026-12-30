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
    """Asks in the chat with ✅ Approve / ❌ Deny buttons and waits. Deny, silence, timeout or any error means no.

    Only taps and messages from the configured chat count, and only for the request that is currently open.
    The typed commands `/approve <id>` and `/deny <id>` keep working as a fallback.
    """

    APPROVE, DENY = "✅ Approve close", "❌ Deny"

    def __init__(self, chat_id: int | str, transport: Transport, timeout_s: float = 300, poll_s: float = 2,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.chat_id, self.transport, self.timeout_s, self.poll_s = chat_id, transport, timeout_s, poll_s
        self._clock, self._sleep = clock, sleep
        self._offset = 0
        self._seq = 0

    def approve_close(self, request: CloseRequest) -> bool:
        self._seq += 1
        rid = str(self._seq)
        message_id = None
        decision = False
        try:
            sent = self.transport("sendMessage", {"chat_id": self.chat_id, "text":
                f"⚠️ Close {request.symbol}?\nrequested by {request.requested_by}: {request.reason}\n"
                f"No answer = no close (expires in {int(self.timeout_s)}s)",
                "reply_markup": {"inline_keyboard": [[
                    {"text": self.APPROVE, "callback_data": f"approve:{rid}"},
                    {"text": self.DENY, "callback_data": f"deny:{rid}"}]]}})
            message_id = (sent.get("result") or {}).get("message_id") if isinstance(sent, dict) else None
            deadline = self._clock() + self.timeout_s
            answer = None
            while answer is None and self._clock() < deadline:
                for update in self.transport("getUpdates", {"offset": self._offset, "timeout": 0}).get("result", []):
                    self._offset = max(self._offset, update["update_id"] + 1)
                    answer = self._read(update, rid) or answer
                    if answer:
                        break
                if answer is None:
                    self._sleep(self.poll_s)
            decision = answer == "approve"
        except Exception:
            decision = False
        self._finish(message_id, request.symbol, decision)
        return decision

    def _read(self, update: dict, rid: str) -> str | None:
        cb = update.get("callback_query")
        if cb:
            chat = ((cb.get("message") or {}).get("chat") or {}).get("id")
            if str(chat) != str(self.chat_id):
                return None                                          # a tap from anyone else is ignored
            action, _, which = (cb.get("data") or "").partition(":")
            if which != rid or action not in ("approve", "deny"):
                self._best_effort("answerCallbackQuery", {"callback_query_id": cb.get("id"), "text": "This request has expired."})
                return None
            self._best_effort("answerCallbackQuery", {"callback_query_id": cb.get("id"),
                                                      "text": "✅ Approved" if action == "approve" else "❌ Denied"})
            return action
        msg = update.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(self.chat_id):
            return None                                              # anyone else's message is ignored
        text = (msg.get("text") or "").strip()
        if text == f"/approve {rid}":
            return "approve"
        if text == f"/deny {rid}":
            return "deny"
        return None

    def _finish(self, message_id, symbol: str, approved: bool) -> None:
        """Remove the buttons so an old message can never be tapped again, and say what happened."""
        if message_id is not None:
            self._best_effort("editMessageReplyMarkup", {"chat_id": self.chat_id, "message_id": message_id,
                                                         "reply_markup": {"inline_keyboard": []}})
        self._best_effort("sendMessage", {"chat_id": self.chat_id, "text":
            f"✅ Closing {symbol}" if approved else f"🛑 {symbol} stays open"})

    def _best_effort(self, method: str, payload: dict) -> None:
        try:
            self.transport(method, payload)
        except Exception:
            pass
