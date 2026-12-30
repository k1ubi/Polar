"""Build an Engine from a TOML config. Secrets come from the environment, never from the config file."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

from .connectors.base import Approver, ConsoleNotifier, DenyAll, Notifier
from .connectors.paper import PaperBroker
from .bot import BotApprover, TelegramBot
from .connectors.bitget_feed import BitgetFeed
from .connectors.telegram import TelegramNotifier, http_transport
from .cores.ma_cross import MaCross
from .cores.vpa import Vpa
from .engine import Engine
from .guardians.library import BrokerDrift, CoreHealth, DataFreshness
from .rules.base import RuleSet
from .rules.library import (DailyLossLimit, DrawdownBreaker, MaxOpenPositions, MinRiskReward, OnePositionPerSymbol,
                            RequireStop, RiskPerTrade)

CORES = {"ma_cross": MaCross, "vpa": Vpa}
RULES = {c.name: c for c in (RequireStop, MinRiskReward, RiskPerTrade, MaxOpenPositions, OnePositionPerSymbol, DailyLossLimit, DrawdownBreaker)}
GUARDIANS = {c.name: c for c in (DataFreshness, BrokerDrift, CoreHealth)}


def _make(registry: dict, entry: dict, kind: str):
    params = dict(entry)
    kind_name = params.pop("type", None)
    if kind_name not in registry:
        raise ValueError(f"unknown {kind} {kind_name!r}; known: {sorted(registry)}")
    return registry[kind_name](**params)


def load_config(path: str | Path) -> dict:
    with open(path, "rb") as fh:
        return tomllib.load(fh)


def build_engine(cfg: dict, env: dict | None = None, transport=None, with_bot: bool = False) -> Engine:
    """`with_bot=True` (used by `polar run`) also creates the Telegram control panel and the button approver.
    Without it Telegram is notifications only, so nothing else competes for the bot's updates."""
    env = os.environ if env is None else env
    mode = cfg.get("engine", {}).get("mode", "paper")
    if mode != "paper":
        raise ValueError("only mode = \"paper\" exists so far: live broker connectors are not implemented")

    broker = PaperBroker(**cfg.get("broker", {}).get("paper", {}))
    notifier: Notifier = ConsoleNotifier()
    approver: Approver = DenyAll()
    bot = None
    tg = cfg.get("telegram", {})
    if tg.get("enabled"):
        token, chat = env.get("POLAR_TELEGRAM_TOKEN"), env.get("POLAR_TELEGRAM_CHAT_ID")
        if not token or not chat:
            raise ValueError("telegram.enabled needs POLAR_TELEGRAM_TOKEN and POLAR_TELEGRAM_CHAT_ID in the environment")
        if str(chat).startswith("-"):
            raise ValueError("POLAR_TELEGRAM_CHAT_ID is a group chat; use your private chat id so only you can control Polar")
        transport = transport or http_transport(token)
        notifier = TelegramNotifier(chat, transport)
        if with_bot:
            bot = TelegramBot(chat, transport)
            approver = BotApprover(bot, timeout_s=tg.get("approval_timeout_s", 300))

    engine = Engine(
        cores=[_make(CORES, c, "core") for c in cfg.get("cores", [])],
        rules=RuleSet([_make(RULES, r, "rule") for r in cfg.get("rules", [])]),
        guardians=[_make(GUARDIANS, g, "guardian") for g in cfg.get("guardians", [])],
        broker=broker, notifier=notifier, approver=approver,
    )
    engine.bot = bot
    if bot:
        bot.attach(engine)
    return engine


def symbols_of(cfg: dict) -> list[str]:
    seen: list[str] = []
    for c in cfg.get("cores", []):
        for s in c.get("symbols", []):
            if s not in seen:
                seen.append(s)
    return seen


def build_runner(cfg: dict, env: dict | None = None, transport=None, feed=None):
    from .runner import Runner
    engine = build_engine(cfg, env, transport, with_bot=True)
    symbols = symbols_of(cfg)
    if not symbols:
        raise ValueError("no symbols: give at least one core a `symbols` list")
    feed_cfg = cfg.get("feed", {})
    if feed is None:
        if feed_cfg.get("type", "bitget") != "bitget":
            raise ValueError("only feed.type = \"bitget\" (public candles) exists so far")
        feed = BitgetFeed(feed_cfg.get("granularity", "1h"))
    run_cfg = cfg.get("runner", {})
    return Runner(engine, feed, symbols, bot=engine.bot, state_path=run_cfg.get("state_file", "~/.local/state/polar/state.json"),
                  fetch_every_s=run_cfg.get("fetch_every_s", 30))
