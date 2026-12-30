import pytest

from conftest import candle
from polar.bot import BotApprover, TelegramBot
from polar.connectors.paper import PaperBroker
from polar.connectors.telegram import TelegramNotifier
from polar.cores.base import Core
from polar.engine import Engine
from polar.guardians.library import CoreHealth
from polar.rules.base import RuleSet
from polar.rules.library import RequireStop
from polar.types import CloseRequest, Side, TradeIntent

CHAT = 111


class FakeTG:
    """Records every call; hands out queued updates exactly once."""
    def __init__(self, updates=()):
        self.updates, self.calls = list(updates), []

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if method == "getUpdates":
            batch, self.updates = self.updates, []
            return {"result": batch}
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 42}}
        return {"ok": True}

    def sent(self):
        return [p for m, p in self.calls if m == "sendMessage"]

    def methods(self):
        return [m for m, _ in self.calls]


def msg(i, text, chat=CHAT, frm=None):
    return {"update_id": i, "message": {"chat": {"id": chat}, "from": {"id": frm if frm is not None else chat}, "text": text}}


def tap(i, data, chat=CHAT, frm=None, mid=7):
    return {"update_id": i, "callback_query": {"id": f"cb{i}", "data": data, "from": {"id": frm if frm is not None else chat},
                                               "message": {"chat": {"id": chat}, "message_id": mid}}}


class Quiet(Core):
    name = "quiet"
    symbols = ("X",)

    def on_bar(self, ctx):
        return []


def make(updates=()):
    tg = FakeTG(updates)
    broker = PaperBroker(10_000)
    eng = Engine([Quiet()], RuleSet([RequireStop()]), [CoreHealth()], broker)
    bot = TelegramBot(CHAT, tg)
    bot.attach(eng)
    eng.history["X"] = [candle(0, 100, 101, 99, 100)]
    return bot, eng, tg


def open_pos(eng):
    eng.broker.open(TradeIntent("quiet", "X", Side.LONG, 100, 95, 110, 10.0))
    eng.ledger["X"] = 10.0


def test_strangers_are_ignored_without_any_reply():
    bot, eng, tg = make([msg(1, "/halt", chat=999), tap(2, "halt!", chat=999), msg(3, "/status", chat=CHAT, frm=999)])
    bot.poll()
    assert tg.sent() == [] and not eng.halted
    assert set(tg.methods()) == {"getUpdates"}                   # not even a callback answer


def test_menu_and_status_have_emoji_buttons():
    bot, eng, tg = make([msg(1, "/menu"), msg(2, "/status")])
    bot.poll()
    menu, status = tg.sent()
    texts = [b["text"] for row in menu["reply_markup"]["inline_keyboard"] for b in row]
    assert "📊 Status" in texts and "🛑 Halt entries" in texts and "▶️ Resume" in texts
    assert "💵 Equity 10,000.00" in status["text"] and "✅ running" in status["text"]


def test_start_sends_persistent_reply_keyboard_and_menu():
    bot, eng, tg = make([msg(1, "/start")])
    bot.poll()
    assert tg.sent()[0]["reply_markup"]["keyboard"][0][0]["text"] == "🏠 Menu"
    assert len(tg.sent()) == 2


def test_reply_keyboard_text_works_like_a_command():
    bot, eng, tg = make([msg(1, "📈 Positions")])
    bot.poll()
    assert "No open positions" in tg.sent()[0]["text"]


def test_halt_needs_confirmation_and_resume_clears_it():
    bot, eng, tg = make([msg(1, "/halt")])
    bot.poll()
    assert not eng.halted and "Yes, halt" in str(tg.sent()[0]["reply_markup"])
    tg.updates = [tap(2, "halt!")]
    bot.poll()
    assert eng.halted and "stopped by you" in eng.halt_reason
    assert "editMessageText" in tg.methods() and "answerCallbackQuery" in tg.methods()
    tg.updates = [tap(3, "resume!")]
    bot.poll()
    assert not eng.halted


def test_close_is_two_taps_and_only_from_you():
    bot, eng, tg = make([tap(1, "close?:X")])
    open_pos(eng)
    bot.poll()
    assert len(eng.broker.positions()) == 1                       # first tap only asks
    tg.updates = [tap(2, "close!:X", chat=999)]
    bot.poll()
    assert len(eng.broker.positions()) == 1                       # stranger can't confirm
    tg.updates = [tap(3, "close!:X")]
    bot.poll()
    assert eng.broker.positions() == [] and eng.ledger == {}


def test_core_pause_and_resume_buttons():
    bot, eng, tg = make([tap(1, "core:pause:quiet")])
    bot.poll()
    assert "quiet" in eng.paused
    tg.updates = [tap(2, "core:resume:quiet")]
    bot.poll()
    assert eng.paused == set()
    tg.updates = [tap(3, "core:pause:nope")]
    bot.poll()                                                    # unknown core: no crash, nothing paused
    assert eng.paused == set()


def test_positions_view_has_close_button_per_position():
    bot, eng, tg = make([msg(1, "/positions")])
    open_pos(eng)
    bot.poll()
    s = tg.sent()[0]
    assert "🟢 LONG X" in s["text"] and "🔻 Close X" in str(s["reply_markup"])


def test_garbage_update_does_not_stop_the_loop():
    bot, eng, tg = make([{"update_id": 1, "callback_query": {"id": "c", "data": "???", "from": {"id": CHAT}, "message": {"chat": {"id": CHAT}}}},
                         msg(2, "/status")])
    assert bot.poll() is True and len(tg.sent()) >= 1


def test_poll_failure_is_reported_not_raised():
    def boom(m, p): raise OSError("down")
    bot = TelegramBot(CHAT, boom)
    assert bot.poll() is False


# ---- approvals asked by cores -----------------------------------------------------------------
REQ = CloseRequest("X", "core_a", "test")


def approver(tg, bot=None, timeout=10):
    t = [0.0]
    bot = bot or TelegramBot(CHAT, tg)
    def sleep(s): t[0] += s
    return BotApprover(bot, timeout_s=timeout, poll_s=1, clock=lambda: t[0], sleep=sleep), bot


def test_approval_buttons_and_outcomes():
    tg = FakeTG([tap(1, "ap:approve:1")])
    a, _ = approver(tg)
    assert a.approve_close(REQ) is True and a.outcome == "approved"
    kb = tg.sent()[0]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in kb] == ["✅ Approve close", "❌ Deny"]
    assert "editMessageReplyMarkup" in tg.methods() and tg.sent()[-1]["text"].startswith("✅ Closing X")

    tg = FakeTG([tap(1, "ap:deny:1")]); a, _ = approver(tg)
    assert a.approve_close(REQ) is False and a.outcome == "denied"
    tg = FakeTG([tap(1, "ap:approve:1", chat=999)]); a, _ = approver(tg)
    assert a.approve_close(REQ) is False and a.outcome == "timeout"       # stranger tap = silence
    tg = FakeTG([tap(1, "ap:approve:9")]); a, _ = approver(tg)
    assert a.approve_close(REQ) is False                                   # stale button
    tg = FakeTG([msg(1, "/approve 1")]); a, _ = approver(tg)
    assert a.approve_close(REQ) is True                                    # typed fallback


def test_commands_are_still_served_while_waiting_but_cannot_change_state():
    tg = FakeTG([msg(1, "/status"), tap(2, "halt!"), tap(3, "ap:deny:1")])
    bot, eng, _ = make()
    bot.transport = tg
    a, _ = approver(tg, bot)
    assert a.approve_close(REQ) is False
    assert any("Polar status" in p["text"] for p in tg.sent())
    assert not eng.halted                                                   # the halt tap was refused while busy
    assert bot.busy is False


def test_unsendable_request_is_an_error_not_a_yes():
    def boom(m, p): raise OSError("down")
    a, _ = approver(boom)
    assert a.approve_close(REQ) is False and a.outcome == "error"


def test_engine_pauses_entries_when_the_close_request_gets_no_answer():
    tg = FakeTG([])
    a, bot = approver(tg)
    eng = Engine([Quiet()], RuleSet([]), [], PaperBroker(10_000), approver=a)
    open_pos(eng)
    assert eng.request_close(REQ) is False
    assert eng.halted and "no answer" in eng.halt_reason
    assert len(eng.broker.positions()) == 1                                 # position untouched

    eng2 = Engine([Quiet()], RuleSet([]), [], PaperBroker(10_000), approver=approver(FakeTG([tap(1, "ap:deny:1")]))[0])
    open_pos(eng2)
    assert eng2.request_close(REQ) is False and not eng2.halted             # an explicit no is just no


# ---- notifier ---------------------------------------------------------------------------------
def test_notifier_batches_to_respect_the_rate_limit():
    t = [0.0]
    tg = FakeTG()
    n = TelegramNotifier(CHAT, tg, min_interval_s=1.5, clock=lambda: t[0])
    n.send("a"); n.send("b"); n.send("c")
    assert [p["text"] for p in tg.sent()] == ["a"]                          # b, c wait
    t[0] = 2.0
    n.pump()
    assert [p["text"] for p in tg.sent()] == ["a", "b\n\nc"]
    n.send("d"); n.flush()
    assert tg.sent()[-1]["text"] == "d"                                     # flush forces delivery
