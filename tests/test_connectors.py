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
        self.updates, self.sent = list(updates), []

    def __call__(self, method, payload):
        if method == "sendMessage":
            self.sent.append(payload["text"]); return {"ok": True}
        batch, self.updates = self.updates, []
        return {"result": batch}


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
