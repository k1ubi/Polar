import csv
import math
from pathlib import Path

import pytest

from polar.factory import build_engine, load_config
from polar.replay import main

ROOT = Path(__file__).resolve().parents[1]


def test_example_config_builds_and_is_paper_only():
    e = build_engine(load_config(ROOT / "config/polar.example.toml"))
    assert [c.name for c in e.cores] == ["ma_cross"] and len(e.rules.rules) == 7 and len(e.guardians) == 3


def test_live_mode_is_refused():
    with pytest.raises(ValueError, match="not implemented"):
        build_engine({"engine": {"mode": "live"}})


def test_unknown_names_are_refused():
    with pytest.raises(ValueError):
        build_engine({"cores": [{"type": "nope"}]})


def test_telegram_needs_env_secrets_not_config():
    with pytest.raises(ValueError, match="POLAR_TELEGRAM_TOKEN"):
        build_engine({"telegram": {"enabled": True}}, env={})


def test_replay_runs_end_to_end(tmp_path, capsys):
    p = tmp_path / "c.csv"
    with open(p, "w", newline="") as fh:
        w = csv.writer(fh); w.writerow(["ts", "symbol", "open", "high", "low", "close", "volume"])
        for i in range(200):
            price = 100 + 10 * math.sin(i / 8)
            w.writerow([f"2026-01-{1 + i // 24:02d}T{i % 24:02d}:00:00", "BTCUSDT", price, price + 1, price - 1, price, 1])
    assert main([str(ROOT / "config/polar.example.toml"), str(p)]) == 0
    out = capsys.readouterr().out
    assert "opened" in out and "equity" in out


def test_cli_check_and_usage(tmp_path, capsys):
    from polar.cli import main
    assert main(["check", "config/polar.example.toml"]) == 0
    assert "mode=paper" in capsys.readouterr().out
    bad = tmp_path / "live.toml"
    bad.write_text('[engine]\nmode = "live"\n')
    assert main(["check", str(bad)]) == 1                     # live is refused
    assert main([]) == 2


def test_env_file_loaded_but_real_env_wins(tmp_path, monkeypatch):
    from polar.cli import load_env_file
    f = tmp_path / "env"
    f.write_text("# c\nPOLAR_T1=file\nPOLAR_T2='quoted'\n")
    monkeypatch.setenv("POLAR_T1", "real")
    monkeypatch.delenv("POLAR_T2", raising=False)
    load_env_file(f)
    import os
    assert os.environ["POLAR_T1"] == "real" and os.environ["POLAR_T2"] == "quoted"
    monkeypatch.delenv("POLAR_T2")
