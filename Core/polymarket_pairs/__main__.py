"""CLI entry point.

    python -m Core.polymarket_pairs scan
    python -m Core.polymarket_pairs calibrate --lookback-days 7
    python -m Core.polymarket_pairs run --interval 30          # paper (default)
    python -m Core.polymarket_pairs run --live --interval 30   # real orders
    python -m Core.polymarket_pairs status
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import timedelta
from pathlib import Path

from .beta_calibration import DEFAULT_OFFSETS, DEFAULT_PATH, BetaCalibration, calibrate_from_api
from .client import BTC_UPDOWN_PATTERN, FeeSchedule, LiveExecutor, PaperExecutor, PolymarketClient
from .pair_scanner import PairScanner
from .position_manager import DEFAULT_STATE, ManagerConfig, PositionManager, StateStore

log = logging.getLogger("polymarket_pairs")


def _client(args) -> PolymarketClient:
    return PolymarketClient(default_fees=FeeSchedule(rate=args.default_fee_rate, exponent=1.0))


def cmd_scan(args) -> int:
    client = _client(args)
    markets = client.active_updown_markets(horizon=timedelta(hours=args.horizon_hours), pattern=args.pattern)
    scanner = PairScanner(client, min_yield=args.min_yield, max_shares=args.max_shares)
    quotes = scanner.scan(markets, include_rejected=True)
    print(f"{len(markets)} markets, {sum(scanner.is_tradeable(q) for q in quotes)} tradeable pairs\n")
    print(f"{'market':<48} {'up':>6} {'down':>6} {'fee/pr':>7} {'yield':>7} {'depth':>8}  ok")
    for q in quotes:
        m = q.market
        fee = m.fees.per_share(q.up_ask) + m.fees.per_share(q.down_ask)
        name = (m.slug or m.question)[:48]
        ok = "✓" if scanner.is_tradeable(q) else ""
        print(f"{name:<48} {q.up_ask:>6.3f} {q.down_ask:>6.3f} {fee:>7.4f} {q.top_yield:>7.2%} {q.shares:>8.1f}  {ok}")
    return 0


def cmd_calibrate(args) -> int:
    client = _client(args)
    offsets = tuple(int(x) for x in args.offsets.split(",")) if args.offsets else DEFAULT_OFFSETS
    cal = calibrate_from_api(
        client, lookback=timedelta(days=args.lookback_days), offsets=offsets, max_markets=args.max_markets
    )
    cal.save(args.calibration)
    print(json.dumps({k: v for k, v in cal.__dict__.items()}, indent=2))
    print(f"\nsaved → {args.calibration}")
    return 0


def _load_cal(path: Path) -> BetaCalibration | None:
    try:
        return BetaCalibration.load(path)
    except FileNotFoundError:
        return None


def cmd_run(args) -> int:
    client = _client(args)
    executor = LiveExecutor() if args.live else PaperExecutor(client)
    cfg = ManagerConfig(
        min_yield=args.min_yield,
        shares_per_pair=args.shares_per_pair,
        max_open_pairs=args.max_open_pairs,
        budget_usdc=args.budget,
        full_keep_edge=args.full_keep_edge,
    )
    state = args.state if not args.live else args.state.with_name("state_live.json")
    mgr = PositionManager(client, executor, _load_cal(args.calibration), cfg, StateStore(state))
    log.info("mode=%s state=%s", "LIVE" if args.live else "paper", state)
    while True:
        try:
            markets = client.active_updown_markets(horizon=timedelta(hours=args.horizon_hours), pattern=args.pattern)
            mgr.step(markets)
            log.info("summary %s", json.dumps(mgr.summary()))
        except Exception as e:
            log.exception("step failed: %s", e)
        if args.once:
            return 0
        time.sleep(args.interval)


def cmd_status(args) -> int:
    positions = StateStore(args.state).load()
    for p in positions:
        side, ex = p.excess
        print(
            f"{p.status:<6} {(p.slug or p.question)[:48]:<48} up {p.up.shares:>8.2f} down {p.down.shares:>8.2f} "
            f"cost {p.cost:>8.2f} pnl {p.realized_pnl:>+8.2f} {('unmatched ' + side + f' {ex:.2f}') if side else ''}"
        )
    print(f"\nrealized pnl: {sum(p.realized_pnl for p in positions):+.2f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="polymarket_pairs", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--default-fee-rate", type=float, default=0.05, help="taker fee rate when a market reports none")
    ap.add_argument("--pattern", default=BTC_UPDOWN_PATTERN, help="regex on question/slug")
    ap.add_argument("--horizon-hours", type=float, default=6.0, help="only markets ending within this window")
    ap.add_argument("--calibration", type=Path, default=DEFAULT_PATH)
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="print pair yields for active markets")
    s.add_argument("--min-yield", type=float, default=0.02)
    s.add_argument("--max-shares", type=float, default=1000.0)

    c = sub.add_parser("calibrate", help="fit α, β, γ on resolved markets")
    c.add_argument("--lookback-days", type=float, default=7.0)
    c.add_argument("--max-markets", type=int, default=500)
    c.add_argument("--offsets", default="", help="seconds before end to sample, comma list")

    r = sub.add_parser("run", help="run the bot loop")
    r.add_argument("--live", action="store_true", help="place real orders (needs POLYMARKET_PRIVATE_KEY)")
    r.add_argument("--once", action="store_true")
    r.add_argument("--interval", type=float, default=30.0)
    r.add_argument("--min-yield", type=float, default=0.02)
    r.add_argument("--shares-per-pair", type=float, default=50.0)
    r.add_argument("--max-open-pairs", type=int, default=5)
    r.add_argument("--budget", type=float, default=500.0, help="max USDC in open positions")
    r.add_argument("--full-keep-edge", type=float, default=0.05)

    sub.add_parser("status", help="show positions from the state file")

    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return {"scan": cmd_scan, "calibrate": cmd_calibrate, "run": cmd_run, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
