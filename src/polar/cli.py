"""Command line: `polar check <config>` validates a config, `polar replay <config> <candles.csv>` runs it on history."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from . import __version__
from .factory import build_engine, build_runner, load_config
from .replay import main as replay_main

ENV_FILE = Path(os.environ.get("POLAR_ENV_FILE", "~/.config/polar/env")).expanduser()


def load_env_file(path: Path = ENV_FILE) -> None:
    """Read KEY=VALUE lines from a private file outside the repo; real environment variables win."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


USAGE = "usage: polar {run <config.toml> | check <config.toml> | replay <config.toml> <candles.csv> [--telegram] | backtest <config.toml> [options] | version}"


def check(path: str) -> int:
    cfg = load_config(path)
    engine = build_engine(cfg)
    print(f"ok: mode={cfg.get('engine', {}).get('mode', 'paper')}, cores={[c.name for c in engine.cores]}, "
          f"rules={[r.name for r in engine.rules.rules]}, guardians={[g.name for g in engine.guardians]}, "
          f"telegram={'on' if cfg.get('telegram', {}).get('enabled') else 'off'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    load_env_file()
    try:
        if argv[:1] == ["version"]:
            print(__version__)
            return 0
        if argv[:1] == ["check"] and len(argv) == 2:
            return check(argv[1])
        if argv[:1] == ["run"] and len(argv) == 2:
            build_runner(load_config(argv[1])).run_forever()
            return 0
        if argv[:1] == ["backtest"]:
            from .backtest import main as bt_main
            return bt_main(argv[1:])
        if argv[:1] == ["replay"]:
            return replay_main(argv[1:])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
