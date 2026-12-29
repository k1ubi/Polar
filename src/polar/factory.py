"""Build an Engine from a TOML config. Secrets come from the environment, never from the config file."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

from .connectors.base import Approver, ConsoleNotifier, DenyAll, Notifier
from .connectors.paper import PaperBroker
from .connectors.telegram import TelegramApprover, TelegramNotifier, http_transport
from .cores.ma_cross import MaCross
from .engine import Engine
from .guardians.library import BrokerDrift, CoreHealth, DataFreshness
from .rules.base import RuleSet
from .rules.library import (DailyLossLimit, DrawdownBreaker, MaxOpenPositions, MinRiskReward, OnePositionPerSymbol,
                            RequireStop, RiskPerTrade)

CORES = {"ma_cross": MaCross}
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


def build_engine(cfg: dict, env: dict | None = None, transport=None) -> Engine:
    env = os.environ if env is None else env
    mode = cfg.get("engine", {}).get("mode", "paper")
    if mode != "paper":
        raise ValueError("only mode = \"paper\" exists so far: live broker connectors are not implemented")

    broker = PaperBroker(**cfg.get("broker", {}).get("paper", {}))
    notifier: Notifier = ConsoleNotifier()
    approver: Approver = DenyAll()
    tg = cfg.get("telegram", {})
    if tg.get("enabled"):
        token, chat = env.get("POLAR_TELEGRAM_TOKEN"), env.get("POLAR_TELEGRAM_CHAT_ID")
        if not token or not chat:
            raise ValueError("telegram.enabled needs POLAR_TELEGRAM_TOKEN and POLAR_TELEGRAM_CHAT_ID in the environment")
        transport = transport or http_transport(token)
        notifier = TelegramNotifier(chat, transport)
        approver = TelegramApprover(chat, transport, timeout_s=tg.get("approval_timeout_s", 300))

    return Engine(
        cores=[_make(CORES, c, "core") for c in cfg.get("cores", [])],
        rules=RuleSet([_make(RULES, r, "rule") for r in cfg.get("rules", [])]),
        guardians=[_make(GUARDIANS, g, "guardian") for g in cfg.get("guardians", [])],
        broker=broker, notifier=notifier, approver=approver,
    )
