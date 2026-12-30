"""The Telegram control panel: one poller that owns `getUpdates`, and everything it can show or do.

    📊 read: status, positions, P&L, last trades, cores, guardians
    🎛 control: pause/resume a core, halt new entries, resume, close a position (each action asks for confirmation)

Only the configured chat can use it; everyone else is ignored without a reply. The bot can never open a trade, and
nothing it does bypasses the rules: closing needs two taps from you, halting only stops NEW entries.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Callable

from .connectors.base import Approver
from .connectors.telegram import Transport
from .types import CloseRequest, Side

COMMANDS = [("menu", "🏠 Main menu"), ("status", "📊 Status"), ("positions", "📈 Open positions"), ("pnl", "💰 Profit and loss"),
            ("trades", "📜 Last trades"), ("cores", "🧠 Cores"), ("guardians", "🛡 Guardians"),
            ("halt", "🛑 Halt new entries"), ("resume", "▶️ Resume trading")]
REPLY_KEYBOARD = {"keyboard": [[{"text": "🏠 Menu"}, {"text": "📊 Status"}, {"text": "📈 Positions"}]],
                  "resize_keyboard": True, "is_persistent": True}
TEXT_ALIASES = {"🏠 menu": "menu", "📊 status": "status", "📈 positions": "positions"}
VIEWS = {"menu", "status", "pos", "pnl", "trades", "cores", "guard"}
COMMAND_TO_VIEW = {"start": "menu", "menu": "menu", "help": "menu", "status": "status", "positions": "pos", "pnl": "pnl",
                   "trades": "trades", "cores": "cores", "guardians": "guard"}


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data[:64]}


def _kb(*rows) -> dict:
    return {"inline_keyboard": [list(r) for r in rows]}


MENU_KB = _kb(
    [_btn("📊 Status", "v:status"), _btn("📈 Positions", "v:pos")],
    [_btn("💰 P&L", "v:pnl"), _btn("📜 Trades", "v:trades")],
    [_btn("🧠 Cores", "v:cores"), _btn("🛡 Guardians", "v:guard")],
    [_btn("🛑 Halt entries", "halt?"), _btn("▶️ Resume", "resume?")],
)


def _nav(view: str) -> list[dict]:
    return [_btn("🔄 Refresh", f"v:{view}"), _btn("🏠 Menu", "v:menu")]


class TelegramBot:
    def __init__(self, chat_id: int | str, transport: Transport):
        self.chat_id, self.transport = str(chat_id), transport
        self.engine = None
        self.extra_status: Callable[[], str] = lambda: ""
        self.offset = 0
        self.pending: dict[str, str | None] = {}       # approval id -> None | "approve" | "deny"
        self.busy = False                              # True while an approval is waiting: no state changes from the menu
        self._seq = 0

    def attach(self, engine) -> None:
        self.engine = engine

    # -- plumbing --------------------------------------------------------------------------------
    def _call(self, method: str, payload: dict) -> dict:
        try:
            r = self.transport(method, payload)
            return r if isinstance(r, dict) else {}
        except Exception:
            return {}

    def _send(self, text: str, markup: dict | None = None) -> dict:
        p = {"chat_id": self.chat_id, "text": text}
        if markup:
            p["reply_markup"] = markup
        return self._call("sendMessage", p)

    def setup(self) -> None:
        self._call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})

    def poll(self) -> bool:
        """Fetch and handle new updates. Returns False if Telegram could not be reached (nothing is lost: retried next time)."""
        try:
            updates = self.transport("getUpdates", {"offset": self.offset, "timeout": 0,
                                                    "allowed_updates": ["message", "callback_query"]}).get("result", [])
        except Exception:
            return False
        for u in updates:
            self.offset = max(self.offset, u["update_id"] + 1)
            try:
                self.handle(u)
            except Exception as exc:                                   # one bad update must never kill the loop
                self._send(f"⚠️ Could not handle that: {type(exc).__name__}: {exc}")
        return True

    # -- dispatch --------------------------------------------------------------------------------
    def _is_mine(self, chat_id, from_id) -> bool:
        return str(chat_id) == self.chat_id and (from_id is None or str(from_id) == self.chat_id)

    def handle(self, update: dict) -> None:
        cb = update.get("callback_query")
        if cb:
            msg = cb.get("message") or {}
            if not self._is_mine((msg.get("chat") or {}).get("id"), (cb.get("from") or {}).get("id")):
                return                                                # strangers get no reply at all
            self._on_callback(cb, msg)
            return
        msg = update.get("message") or {}
        if not self._is_mine((msg.get("chat") or {}).get("id"), (msg.get("from") or {}).get("id")):
            return
        self._on_text((msg.get("text") or "").strip())

    def _on_text(self, text: str) -> None:
        low = text.lower()
        cmd = TEXT_ALIASES.get(low) or (low.split()[0].lstrip("/").split("@")[0] if low.startswith("/") else None)
        words = text.split()
        if cmd in ("approve", "deny") and len(words) == 2:
            if self.pending.get(words[1], "x") is None:                  # typed fallback for the approval buttons
                self.pending[words[1]] = cmd
        elif cmd in COMMAND_TO_VIEW:
            if cmd == "start":
                self._send("👋 Polar is online. Use the buttons below or the / menu.", REPLY_KEYBOARD)
            t, kb = self.render(COMMAND_TO_VIEW[cmd])
            self._send(t, kb)
        elif cmd in ("halt", "resume"):
            t, kb = self.render(f"{cmd}?")
            self._send(t, kb)
        elif cmd is not None:
            self._send("🤷 I don't know that command. Try /menu.", MENU_KB)

    def _on_callback(self, cb: dict, msg: dict) -> None:
        data, cid, mid = cb.get("data") or "", cb.get("id"), msg.get("message_id")
        toast = ""
        if data.startswith("ap:"):
            _, action, rid = (data.split(":") + ["", ""])[:3]
            if rid in self.pending and self.pending[rid] is None and action in ("approve", "deny"):
                self.pending[rid] = action
                toast = "✅ Approved" if action == "approve" else "❌ Denied"
            else:
                toast = "⌛ This request has expired."
            self._call("answerCallbackQuery", {"callback_query_id": cid, "text": toast})
            return
        mutating = data in ("halt!", "resume!") or data.startswith(("close!:", "core:"))
        if self.busy and mutating:
            self._call("answerCallbackQuery", {"callback_query_id": cid, "text": "⏳ Waiting on an approval answer first.", "show_alert": True})
            return
        text, kb, toast = self.act(data)
        self._call("answerCallbackQuery", {"callback_query_id": cid, **({"text": toast} if toast else {})})
        if mid is not None:
            self._call("editMessageText", {"chat_id": self.chat_id, "message_id": mid, "text": text, "reply_markup": kb})
        else:
            self._send(text, kb)

    # -- actions ---------------------------------------------------------------------------------
    def act(self, data: str) -> tuple[str, dict, str]:
        e = self.engine
        if data.startswith("v:"):
            t, kb = self.render(data[2:])
            return t, kb, ""
        if data in ("halt?", "resume?") or data.startswith("close?:"):
            t, kb = self.render(data)
            return t, kb, ""
        if data == "halt!":
            e.halt("stopped by you from Telegram")
            return "🛑 New entries are halted. Open positions keep their stop and target.\nUse ▶️ Resume when you want trading back.", _kb([_btn("🏠 Menu", "v:menu")]), "🛑 Halted"
        if data == "resume!":
            e.resume()
            return "▶️ Trading resumed: halt, paused cores and error counts cleared.", _kb([_btn("🏠 Menu", "v:menu")]), "▶️ Resumed"
        if data.startswith("close!:"):
            sym = data.split(":", 1)[1]
            ok = e.close_by_operator(sym)
            return (f"🏁 {sym} closed (confirmed by you)." if ok else f"ℹ️ {sym} is not open any more."), _kb([_btn("📈 Positions", "v:pos"), _btn("🏠 Menu", "v:menu")]), "🏁 Closed" if ok else ""
        if data.startswith("core:"):
            _, action, name = (data.split(":", 2) + ["", ""])[:3]
            ok = e.set_core_paused(name, action == "pause")
            t, kb = self.render("cores")
            return t, kb, ("⏸ Paused" if action == "pause" else "▶️ Resumed") if ok else "unknown core"
        return "🤷 That button is out of date.", MENU_KB, ""

    # -- views -----------------------------------------------------------------------------------
    def render(self, view: str) -> tuple[str, dict]:
        e = self.engine
        if e is None:
            return "⏳ Polar is starting…", MENU_KB
        if view == "menu":
            return "🏠 Polar — what do you need?", MENU_KB
        if view == "status":
            return self._status(), _kb(_nav("status"))
        if view == "pos":
            return self._positions()
        if view == "pnl":
            return self._pnl(), _kb(_nav("pnl"))
        if view == "trades":
            return self._trades(), _kb(_nav("trades"))
        if view == "cores":
            return self._cores()
        if view == "guard":
            return self._guardians(), _kb(_nav("guard"))
        if view == "halt?":
            if e.halted:
                return f"🚨 Entries are already halted.\nReason: {e.halt_reason}", _kb([_btn("▶️ Resume", "resume?"), _btn("🏠 Menu", "v:menu")])
            return ("🛑 Halt new entries?\nOpen positions keep their stop and target; nothing is closed.",
                    _kb([_btn("✅ Yes, halt", "halt!"), _btn("❌ Cancel", "v:menu")]))
        if view == "resume?":
            if not e.halted and not e.paused:
                return "✅ Nothing to resume: entries are running and no core is paused.", _kb([_btn("🏠 Menu", "v:menu")])
            why = f"Halt reason: {e.halt_reason}\n" if e.halted else ""
            paused = f"Paused cores: {', '.join(sorted(e.paused))}\n" if e.paused else ""
            return (f"▶️ Resume trading?\n{why}{paused}This clears the halt, paused cores and error counts.",
                    _kb([_btn("✅ Yes, resume", "resume!"), _btn("❌ Cancel", "v:menu")]))
        if view.startswith("close?:"):
            sym = view.split(":", 1)[1]
            pos = next((p for p in e.broker.positions() if p.symbol == sym), None)
            if pos is None:
                return f"ℹ️ {sym} is not open.", _kb([_btn("📈 Positions", "v:pos")])
            return (f"🔻 Close {sym} {pos.side.value.upper()} now?\nunrealised {self._upnl(pos):+.2f}",
                    _kb([_btn("✅ Yes, close it", f"close!:{sym}"), _btn("❌ Keep open", "v:pos")]))
        return "🤷 Unknown view.", MENU_KB

    def _last_price(self, sym: str):
        h = self.engine.history.get(sym)
        return h[-1].close if h else None

    def _upnl(self, pos) -> float:
        price = self._last_price(pos.symbol)
        return pos.pnl(price) if price is not None else 0.0

    def _status(self) -> str:
        e = self.engine
        eq, peak, day0 = e.broker.equity(), e.peak_equity, e.day_start_equity
        day = eq - day0
        dd = (peak - eq) / peak if peak else 0.0
        state = f"🚨 HALTED — {e.halt_reason}" if e.halted else "✅ running"
        cores = ", ".join(f"{c.name} {'⏸' if c.name in e.paused else '✅'}" for c in e.cores) or "none"
        extra = self.extra_status()
        return (f"📊 Polar status (paper)\n💵 Equity {eq:,.2f}\n{'💚' if day >= 0 else '🔻'} Today {day:+,.2f}\n"
                f"📉 Drawdown from peak {dd:.2%}\n📈 Open positions {len(e.broker.positions())}\n🚦 New entries: {state}\n🧠 Cores: {cores}"
                + (f"\n{extra}" if extra else ""))

    def _positions(self) -> tuple[str, dict]:
        e = self.engine
        poss = e.broker.positions()
        if not poss:
            return "📈 No open positions.", _kb(_nav("pos"))
        lines, rows = ["📈 Open positions"], []
        for p in poss:
            price = self._last_price(p.symbol)
            u = self._upnl(p)
            icon = "🟢" if p.side is Side.LONG else "🔴"
            now = f" → {price:g}" if price is not None else ""
            tgt = f"{p.target:g}" if p.target is not None else "—"
            lines.append(f"\n{icon} {p.side.value.upper()} {p.symbol} [{p.core}]\nsize {p.size:.6g} @ {p.entry:g}{now}  {'💚' if u >= 0 else '🔻'} {u:+.2f}\n🛑 {p.stop:g}   🎯 {tgt}")
            rows.append([_btn(f"🔻 Close {p.symbol}", f"close?:{p.symbol}")])
        return "\n".join(lines), _kb(*rows, _nav("pos"))

    def _closed(self) -> list:
        return list(getattr(self.engine.broker, "closed", []))

    def _pnl(self) -> str:
        e = self.engine
        eq, day = e.broker.equity(), e.broker.equity() - e.day_start_equity
        closed = self._closed()
        wins = [c for c in closed if c[2] > 0]
        total = sum(c[2] for c in closed)
        rate = f"{len(wins) / len(closed):.0%}" if closed else "—"
        return (f"💰 Profit and loss\n💵 Equity {eq:,.2f}\n📅 Today {day:+,.2f}\n"
                f"🏦 Realised (recent {len(closed)} trades) {total:+,.2f}\n🏆 Winners {len(wins)} · 💔 Losers {len(closed) - len(wins)} · win rate {rate}")

    def _trades(self) -> str:
        closed = self._closed()[-5:]
        if not closed:
            return "📜 No closed trades yet."
        out = ["📜 Last trades"]
        for pos, price, pnl, why in reversed(closed):
            out.append(f"{'🟢' if pnl > 0 else '🔻'} {pos.symbol} {pos.side.value} → {price:g}  {pnl:+.2f}  ({why})")
        return "\n".join(out)

    def _cores(self) -> tuple[str, dict]:
        e = self.engine
        lines, rows = ["🧠 Cores (they only propose; rules decide)"], []
        for c in e.cores:
            paused = c.name in e.paused
            errs = e.core_errors.get(c.name, 0)
            lines.append(f"{'⏸' if paused else '✅'} {c.name}  {', '.join(c.symbols)}" + (f"  ⚠️ {errs} errors" if errs else ""))
            rows.append([_btn(f"▶️ Resume {c.name}", f"core:resume:{c.name}") if paused else _btn(f"⏸ Pause {c.name}", f"core:pause:{c.name}")])
        return "\n".join(lines), _kb(*rows, _nav("cores"))

    def _guardians(self) -> str:
        e = self.engine
        out = ["🛡 Guardians (they watch and can pause or halt, never close)", ", ".join(g.name for g in e.guardians) or "none"]
        out.append("🚨 " + e.halt_reason if e.halted else "✅ All quiet")
        if e.recent_events:
            out += ["", "Recent:"] + list(e.recent_events)[-5:]
        out += ["", "📏 Rules (in order): " + " → ".join(r.name for r in e.rules.rules)]
        return "\n".join(out)

    # -- close approvals asked by cores ----------------------------------------------------------
    def new_request(self, request: CloseRequest) -> tuple[str, int | None]:
        self._seq += 1
        rid = str(self._seq)
        self.pending[rid] = None
        r = self._send(f"⚠️ Close {request.symbol}?\nrequested by {request.requested_by}: {request.reason}\nNo answer = no close; entries pause until you decide.",
                       _kb([_btn("✅ Approve close", f"ap:approve:{rid}"), _btn("❌ Deny", f"ap:deny:{rid}")]))
        return rid, (r.get("result") or {}).get("message_id") if r.get("ok", True) and r else None

    def end_request(self, rid: str, message_id, symbol: str, outcome: str) -> None:
        self.pending.pop(rid, None)
        if message_id is not None:
            self._call("editMessageReplyMarkup", {"chat_id": self.chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}})
        self._send({"approved": f"✅ Closing {symbol}", "denied": f"🛑 {symbol} stays open"}.get(outcome, f"⌛ No answer — {symbol} stays open"))


class BotApprover(Approver):
    """Asks through the bot and waits, still serving the bot's other updates (read-only ones) while it waits.
    Approve = explicit tap/command from your chat. Deny, silence, timeout or error = no close."""

    def __init__(self, bot: TelegramBot, timeout_s: float = 300, poll_s: float = 2,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.bot, self.timeout_s, self.poll_s, self._clock, self._sleep = bot, timeout_s, poll_s, clock, sleep

    def approve_close(self, request: CloseRequest) -> bool:
        self.outcome = "error"
        rid, mid = None, None
        try:
            rid, mid = self.bot.new_request(request)
            if mid is None:
                self.bot.pending.pop(rid, None)
                return False                                         # could not even ask: that is an error, not a yes
            self.bot.busy = True
            deadline = self._clock() + self.timeout_s
            while self.bot.pending.get(rid) is None and self._clock() < deadline:
                self.bot.poll()
                if self.bot.pending.get(rid) is None:
                    self._sleep(self.poll_s)
            answer = self.bot.pending.get(rid)
            self.outcome = {"approve": "approved", "deny": "denied"}.get(answer, "timeout")
        except Exception:
            self.outcome = "error"
        finally:
            self.bot.busy = False
            if rid is not None and mid is not None:
                self.bot.end_request(rid, mid, request.symbol, self.outcome)
        return self.outcome == "approved"
