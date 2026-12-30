import pytest

from conftest import candle, intent
from polar.connectors.paper import PaperBroker
from polar.connectors.telegram import TelegramApprover, TelegramNotifier
from polar.types import CloseRequest, Side


def sized(**kw):
    i = intent(**kw)
    return type(i)(i.core, i.symbol, i.side, i.entry, i.stop, i.target, kw.get("size", 10.0))


def test_paper_broker_refuses_unsized_intent():
    with pytest.raises(ValueError):
        PaperBroker().open(intent())


def test_paper_stop_and_target_and_same_bar_assumes_stop_first():
    b = PaperBroker(10_000)
    b.open(sized())                                                                 # long 10 @100, stop 95, target 110
    assert b.on_candle("X", candle(1, 100, 104, 99, 103)) == [] and len(b.positions()) == 1
    assert len(b.on_candle("X", candle(2, 103, 111, 102, 110))) == 1 and b.cash == 10_100   # +10 * 10
    b.open(sized())
    b.on_candle("X", candle(3, 100, 111, 94, 100))                                  # touches both: stop wins
    assert b.cash == 10_100 - 50 and b.closed[-1][3] == "stop"


def test_paper_short_pnl():
    b = PaperBroker(10_000)
    b.open(sized(side=Side.SHORT, entry=100, stop=105, target=90))
    b.on_candle("X", candle(1, 100, 101, 89, 90))
    assert b.cash == 10_100


class FakeTelegram:
    def __init__(self, updates):
        self.updates, self.sent, self.calls = list(updates), [], []

    def __call__(self, method, payload):
        self.calls.append((method, payload))
        if method == "sendMessage":
            self.sent.append(payload["text"]); return {"ok": True, "result": {"message_id": 42}}
        if method == "getUpdates":
            batch, self.updates = self.updates, []
            return {"result": batch}
        return {"ok": True}


def upd(i, chat, text):
    return {"update_id": i, "message": {"chat": {"id": chat}, "text": text}}


def approver(tg, **kw):
    t = [0.0]
    def clock(): return t[0]
    def sleep(s): t[0] += s
    return TelegramApprover(111, tg, timeout_s=10, poll_s=1, clock=clock, sleep=sleep, **kw)


REQ = CloseRequest("X", "core_a", "test")


def test_approval_needs_the_right_chat_and_the_right_id():
    assert approver(FakeTelegram([upd(1, 111, "/approve 1")])).approve_close(REQ) is True
    assert approver(FakeTelegram([upd(1, 999, "/approve 1")])).approve_close(REQ) is False      # stranger
    assert approver(FakeTelegram([upd(1, 111, "/approve 7")])).approve_close(REQ) is False      # wrong request id
    assert approver(FakeTelegram([upd(1, 111, "/deny 1")])).approve_close(REQ) is False
    assert approver(FakeTelegram([])).approve_close(REQ) is False                                # silence = no


def test_transport_failure_means_no():
    def boom(method, payload): raise OSError("network down")
    assert approver(boom).approve_close(REQ) is False


def test_notifier_sends():
    tg = FakeTelegram([]); TelegramNotifier(111, tg).send("hi")
    assert tg.sent == ["hi"]


def tap(i, chat, data, cb_id="cb1"):
    return {"update_id": i, "callback_query": {"id": cb_id, "data": data, "message": {"chat": {"id": chat}}}}


def test_buttons_have_emojis_and_ids():
    tg = FakeTelegram([tap(1, 111, "deny:1")])
    approver(tg).approve_close(REQ)
    kb = next(p for m, p in tg.calls if m == "sendMessage")["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in kb] == ["✅ Approve close", "❌ Deny"]
    assert [b["callback_data"] for b in kb] == ["approve:1", "deny:1"]


def test_button_tap_approves_only_from_the_right_chat_for_the_open_request():
    assert approver(FakeTelegram([tap(1, 111, "approve:1")])).approve_close(REQ) is True
    assert approver(FakeTelegram([tap(1, 999, "approve:1")])).approve_close(REQ) is False       # stranger taps
    assert approver(FakeTelegram([tap(1, 111, "approve:7")])).approve_close(REQ) is False       # stale button
    assert approver(FakeTelegram([tap(1, 111, "deny:1")])).approve_close(REQ) is False
    assert approver(FakeTelegram([tap(1, 111, "bogus")])).approve_close(REQ) is False


def test_buttons_are_removed_and_result_reported():
    tg = FakeTelegram([tap(1, 111, "approve:1")])
    approver(tg).approve_close(REQ)
    methods = [m for m, _ in tg.calls]
    assert "answerCallbackQuery" in methods and "editMessageReplyMarkup" in methods
    assert tg.sent[-1].startswith("✅ Closing X")
    tg = FakeTelegram([])
    approver(tg).approve_close(REQ)
    assert tg.sent[-1].startswith("🛑 X stays open")                                            # timeout also cleans up


def test_cleanup_failure_cannot_flip_the_decision():
    class Flaky(FakeTelegram):
        def __call__(self, method, payload):
            if method in ("answerCallbackQuery", "editMessageReplyMarkup"):
                raise OSError("down")
            return super().__call__(method, payload)
    assert approver(Flaky([tap(1, 111, "approve:1")])).approve_close(REQ) is True
