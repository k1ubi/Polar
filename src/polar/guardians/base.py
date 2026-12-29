"""Guardians: independent watchers that check the strategies and the system are working.

A guardian can alert, pause one core, or halt ALL new entries. It can never close a position:
closing needs explicit approval (see engine.Engine.request_close).
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum

from ..types import Context


class Action(str, Enum):
    ALERT = "alert"                # tell the operator, change nothing
    PAUSE_CORE = "pause_core"      # stop one core from proposing
    HALT_ENTRIES = "halt_entries"  # no new entries from any core until a human resumes


@dataclass(frozen=True)
class Event:
    guardian: str
    action: Action
    message: str
    target: str | None = None      # core name for PAUSE_CORE


class Guardian(ABC):
    name: str = "guardian"

    @abstractmethod
    def check(self, ctx: Context) -> list[Event]:
        ...
