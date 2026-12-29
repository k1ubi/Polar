import sys

from .replay import main

if len(sys.argv) >= 2 and sys.argv[1] == "replay":
    raise SystemExit(main(sys.argv[2:]))
print("usage: python -m polar replay <config.toml> <candles.csv>", file=sys.stderr)
raise SystemExit(2)
