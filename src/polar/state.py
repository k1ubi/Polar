"""Persist the paper account and the operator controls, so a restart or reboot does not silently reset everything."""
from __future__ import annotations

import json
import os
from pathlib import Path

VERSION = 1


def dump(engine, seen: dict[str, str]) -> str:
    broker = engine.broker.to_dict() if hasattr(engine.broker, "to_dict") else None
    return json.dumps({"version": VERSION, "broker": broker, "engine": engine.export_state(), "seen": seen}, sort_keys=True)


def save(path: str | Path, text: str) -> None:
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)                                            # atomic: a crash never leaves half a file


def load(path: str | Path, engine) -> dict[str, str]:
    """Restore into `engine`; returns the {symbol: last processed bar ts} map (empty if there is no state)."""
    path = Path(path).expanduser()
    if not path.exists():
        return {}
    d = json.loads(path.read_text())
    if d.get("version") != VERSION:
        raise ValueError(f"state file {path} has an unknown version {d.get('version')}")
    if d.get("broker") is not None and hasattr(engine.broker, "load_dict"):
        engine.broker.load_dict(d["broker"])
    engine.import_state(d.get("engine", {}))
    return dict(d.get("seen", {}))
