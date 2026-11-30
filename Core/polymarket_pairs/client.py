"""Polymarket API client — Gamma (market metadata) + CLOB (books, history).

Read-only HTTP calls go through `PolymarketClient` (plain `requests`, no auth
needed). Order placement is split out into executors:

* `PaperExecutor` — fills against the live order book, never touches money.
* `LiveExecutor`  — signs and posts orders through `py-clob-client`
  (optional dependency, imported lazily, only when `--live` is used).

API shapes used (public docs, docs.polymarket.com):

* Gamma `GET /markets` → list of market objects. `outcomes`, `outcomePrices`
  and `clobTokenIds` are JSON-encoded strings. `feesEnabled` and
  `feeSchedule {rate, exponent, takerOnly, rebateRate}` describe fees.
* CLOB `GET /book?token_id=` → `{bids:[{price,size}], asks:[{price,size}]}`
  (strings; sort order not guaranteed, so we sort ourselves).
* CLOB `GET /prices-history?market=<token_id>&startTs&endTs&fidelity`
  → `{history:[{t, p}]}`.

Taker fee (docs.polymarket.com/trading/fees):
    fee_usdc = shares × rate × (p × (1 − p)) ** exponent
Makers pay no fee. BTC 5m/15m up/down markets are listed at rate 0.05.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Protocol

import requests

log = logging.getLogger(__name__)

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"

# Default question/slug filter for BTC Up/Down markets
# ("Bitcoin Up or Down - November 30, 10:00AM-10:15AM ET", slug "btc-updown-15m-…").
BTC_UPDOWN_PATTERN = r"(bitcoin up or down|btc-updown)"

MIN_ORDER_SHARES = 5.0  # Polymarket's usual minimum order size


def floor_shares(x: float) -> float:
    """Round share size down to 2 decimals, tolerant of float noise."""
    return math.floor(x * 100 + 1e-6) / 100


# ─── Fees ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FeeSchedule:
    """Taker fee curve: fee per share = rate × (p(1−p))**exponent (USDC)."""

    rate: float = 0.0
    exponent: float = 1.0

    def per_share(self, price: float) -> float:
        if self.rate <= 0:
            return 0.0
        p = min(max(price, 0.0), 1.0)
        return self.rate * (p * (1.0 - p)) ** self.exponent

    def fee(self, shares: float, price: float) -> float:
        if shares <= 0 or self.rate <= 0:
            return 0.0
        raw = shares * self.per_share(price)
        return max(round(raw, 5), 0.00001) if raw > 0 else 0.0


# Conservative fallback when a market doesn't report its schedule.
DEFAULT_FEES = FeeSchedule(rate=0.05, exponent=1.0)


# ─── Market / book models ────────────────────────────────────────────────────


@dataclass(frozen=True)
class BinaryMarket:
    market_id: str
    condition_id: str
    question: str
    slug: str
    end_date: datetime | None
    up_token: str
    down_token: str
    active: bool
    closed: bool
    accepting_orders: bool
    fees: FeeSchedule
    resolved_up: bool | None = None  # set when closed and settled

    def token_for(self, outcome: str) -> str:
        return self.up_token if outcome == "Up" else self.down_token

    def seconds_to_expiry(self, now: datetime | None = None) -> float | None:
        if self.end_date is None:
            return None
        now = now or datetime.now(timezone.utc)
        return (self.end_date - now).total_seconds()


@dataclass
class OrderBook:
    token_id: str
    bids: list[tuple[float, float]] = field(default_factory=list)  # price desc
    asks: list[tuple[float, float]] = field(default_factory=list)  # price asc

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is None or self.best_ask is None:
            return self.best_ask if self.best_bid is None else self.best_bid
        return (self.best_bid + self.best_ask) / 2.0


def walk_book(
    levels: Iterable[tuple[float, float]],
    shares: float,
    limit_price: float | None,
    side: str,
    fees: FeeSchedule,
) -> tuple[float, float, float, float]:
    """Simulate a taker order across book levels.

    Returns (filled_shares, notional_usdc, fee_usdc, worst_price).
    `side` is "buy" (walk asks, stop above limit) or "sell" (walk bids,
    stop below limit).
    """
    filled = notional = fee = 0.0
    worst = 0.0
    for price, size in levels:
        if shares - filled <= 1e-9:
            break
        if limit_price is not None:
            if side == "buy" and price > limit_price + 1e-12:
                break
            if side == "sell" and price < limit_price - 1e-12:
                break
        q = min(size, shares - filled)
        filled += q
        notional += q * price
        fee += fees.fee(q, price)
        worst = price
    return filled, notional, fee, worst


def _json_list(value: Any) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        out = json.loads(value)
        return out if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_fee_schedule(raw: dict, default: FeeSchedule = DEFAULT_FEES) -> FeeSchedule:
    if raw.get("feesEnabled") is False:
        return FeeSchedule(rate=0.0)
    sched = raw.get("feeSchedule")
    if isinstance(sched, dict) and sched.get("rate") is not None:
        try:
            return FeeSchedule(
                rate=float(sched["rate"]),
                exponent=float(sched.get("exponent", 1.0) or 1.0),
            )
        except (TypeError, ValueError):
            pass
    return default


def parse_market(raw: dict, default_fees: FeeSchedule = DEFAULT_FEES) -> BinaryMarket | None:
    """Gamma market dict → BinaryMarket, or None if it isn't an Up/Down pair."""
    outcomes = [str(o).strip().lower() for o in _json_list(raw.get("outcomes"))]
    tokens = [str(t) for t in _json_list(raw.get("clobTokenIds"))]
    if len(outcomes) != 2 or len(tokens) != 2 or set(outcomes) != {"up", "down"}:
        return None
    up_i = outcomes.index("up")
    down_i = 1 - up_i

    closed = bool(raw.get("closed", False))
    resolved_up: bool | None = None
    if closed:
        prices = _json_list(raw.get("outcomePrices"))
        try:
            p_up = float(prices[up_i])
            p_down = float(prices[down_i])
            if p_up >= 0.99 and p_down <= 0.01:
                resolved_up = True
            elif p_down >= 0.99 and p_up <= 0.01:
                resolved_up = False
        except (IndexError, TypeError, ValueError):
            pass

    return BinaryMarket(
        market_id=str(raw.get("id", "")),
        condition_id=str(raw.get("conditionId", "")),
        question=str(raw.get("question", "")),
        slug=str(raw.get("slug", "")),
        end_date=_parse_dt(raw.get("endDate")),
        up_token=tokens[up_i],
        down_token=tokens[down_i],
        active=bool(raw.get("active", True)),
        closed=closed,
        accepting_orders=bool(raw.get("acceptingOrders", not closed)),
        fees=parse_fee_schedule(raw, default_fees),
        resolved_up=resolved_up,
    )


def parse_book(token_id: str, raw: dict) -> OrderBook:
    def levels(key: str) -> list[tuple[float, float]]:
        out = []
        for lvl in raw.get(key) or []:
            try:
                p, s = float(lvl["price"]), float(lvl["size"])
            except (KeyError, TypeError, ValueError):
                continue
            if s > 0 and 0 < p < 1:
                out.append((p, s))
        return out

    return OrderBook(
        token_id=token_id,
        bids=sorted(levels("bids"), key=lambda x: -x[0]),
        asks=sorted(levels("asks"), key=lambda x: x[0]),
    )


# ─── HTTP client ─────────────────────────────────────────────────────────────


class PolymarketClient:
    """Read-only Gamma + CLOB client."""

    def __init__(
        self,
        gamma_url: str = GAMMA_URL,
        clob_url: str = CLOB_URL,
        timeout: float = 10.0,
        retries: int = 3,
        default_fees: FeeSchedule = DEFAULT_FEES,
        session: requests.Session | None = None,
    ):
        self.gamma_url = gamma_url.rstrip("/")
        self.clob_url = clob_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.default_fees = default_fees
        self.session = session or requests.Session()

    def _get(self, base: str, path: str, params: dict | None = None) -> Any:
        url = f"{base}{path}"
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    raise requests.HTTPError(f"{r.status_code} from {url}")
                r.raise_for_status()
                return r.json()
            except (requests.RequestException, ValueError) as e:
                last = e
                time.sleep(0.5 * 2**attempt)
        raise RuntimeError(f"GET {url} failed after {self.retries} attempts: {last}")

    # ── Gamma ────────────────────────────────────────────────────────────

    def list_markets(self, params: dict, page_size: int = 500, max_pages: int = 20) -> list[dict]:
        out: list[dict] = []
        for page in range(max_pages):
            batch = self._get(
                self.gamma_url,
                "/markets",
                {**params, "limit": page_size, "offset": page * page_size},
            )
            if not isinstance(batch, list) or not batch:
                break
            out.extend(batch)
            if len(batch) < page_size:
                break
        return out

    def _filter_updown(self, raws: list[dict], pattern: str) -> list[BinaryMarket]:
        rx = re.compile(pattern, re.IGNORECASE)
        out = []
        for raw in raws:
            text = f"{raw.get('question', '')} {raw.get('slug', '')}"
            if not rx.search(text):
                continue
            m = parse_market(raw, self.default_fees)
            if m is not None:
                out.append(m)
        return out

    def active_updown_markets(
        self,
        horizon: timedelta = timedelta(hours=6),
        pattern: str = BTC_UPDOWN_PATTERN,
        now: datetime | None = None,
    ) -> list[BinaryMarket]:
        """Open BTC Up/Down markets expiring within `horizon`."""
        now = now or datetime.now(timezone.utc)
        raws = self.list_markets(
            {
                "active": "true",
                "closed": "false",
                "end_date_min": now.isoformat(),
                "end_date_max": (now + horizon).isoformat(),
                "order": "endDate",
                "ascending": "true",
            }
        )
        return [m for m in self._filter_updown(raws, pattern) if not m.closed]

    def resolved_updown_markets(
        self,
        since: datetime,
        until: datetime | None = None,
        pattern: str = BTC_UPDOWN_PATTERN,
        max_pages: int = 20,
    ) -> list[BinaryMarket]:
        until = until or datetime.now(timezone.utc)
        raws = self.list_markets(
            {
                "closed": "true",
                "end_date_min": since.isoformat(),
                "end_date_max": until.isoformat(),
                "order": "endDate",
                "ascending": "false",
            },
            max_pages=max_pages,
        )
        return [m for m in self._filter_updown(raws, pattern) if m.resolved_up is not None]

    def market(self, market_id: str) -> BinaryMarket | None:
        raw = self._get(self.gamma_url, f"/markets/{market_id}")
        return parse_market(raw, self.default_fees) if isinstance(raw, dict) else None

    # ── CLOB ─────────────────────────────────────────────────────────────

    def order_book(self, token_id: str) -> OrderBook:
        return parse_book(token_id, self._get(self.clob_url, "/book", {"token_id": token_id}))

    def price_history(
        self, token_id: str, start_ts: int, end_ts: int, fidelity_min: int = 1
    ) -> list[tuple[int, float]]:
        raw = self._get(
            self.clob_url,
            "/prices-history",
            {"market": token_id, "startTs": start_ts, "endTs": end_ts, "fidelity": fidelity_min},
        )
        hist = raw.get("history", []) if isinstance(raw, dict) else []
        out = []
        for pt in hist:
            try:
                out.append((int(pt["t"]), float(pt["p"])))
            except (KeyError, TypeError, ValueError):
                continue
        return sorted(out)


# ─── Execution ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fill:
    token_id: str
    side: str  # "buy" | "sell"
    shares: float
    avg_price: float
    fee: float

    @property
    def notional(self) -> float:
        return self.shares * self.avg_price


class Executor(Protocol):
    def buy(self, token_id: str, shares: float, limit_price: float, fees: FeeSchedule) -> Fill | None: ...

    def sell(self, token_id: str, shares: float, limit_price: float, fees: FeeSchedule) -> Fill | None: ...


class PaperExecutor:
    """Immediate-or-cancel fills simulated against the current CLOB book."""

    def __init__(self, client: PolymarketClient):
        self.client = client

    def _fill(self, side: str, token_id: str, shares: float, limit: float, fees: FeeSchedule) -> Fill | None:
        book = self.client.order_book(token_id)
        levels = book.asks if side == "buy" else book.bids
        filled, notional, fee, _ = walk_book(levels, shares, limit, side, fees)
        filled = floor_shares(filled)
        if filled <= 0:
            return None
        return Fill(token_id, side, filled, notional / max(filled, 1e-12), fee)

    def buy(self, token_id, shares, limit_price, fees):
        return self._fill("buy", token_id, shares, limit_price, fees)

    def sell(self, token_id, shares, limit_price, fees):
        return self._fill("sell", token_id, shares, limit_price, fees)


class LiveExecutor:
    """Real orders via py-clob-client (FAK limit orders = take what's there, cancel rest).

    Env: POLYMARKET_PRIVATE_KEY (required), POLYMARKET_FUNDER (proxy wallet
    address, optional), POLYMARKET_SIGNATURE_TYPE (0 EOA, 1 email/magic,
    2 browser proxy; default 0), POLYMARKET_CHAIN_ID (default 137).
    """

    def __init__(self, clob_url: str = CLOB_URL):
        try:
            from py_clob_client.client import ClobClient  # type: ignore
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("live mode needs `pip install py-clob-client`") from e

        key = os.environ.get("POLYMARKET_PRIVATE_KEY")
        if not key:
            raise RuntimeError("POLYMARKET_PRIVATE_KEY is not set")
        kwargs: dict[str, Any] = {
            "key": key,
            "chain_id": int(os.environ.get("POLYMARKET_CHAIN_ID", "137")),
            "signature_type": int(os.environ.get("POLYMARKET_SIGNATURE_TYPE", "0")),
        }
        if os.environ.get("POLYMARKET_FUNDER"):
            kwargs["funder"] = os.environ["POLYMARKET_FUNDER"]
        self._clob = ClobClient(clob_url, **kwargs)
        self._clob.set_api_creds(self._clob.create_or_derive_api_creds())

    def _order(self, side: str, token_id: str, shares: float, limit: float, fees: FeeSchedule) -> Fill | None:
        from py_clob_client.clob_types import OrderArgs, OrderType  # type: ignore
        from py_clob_client.order_builder.constants import BUY, SELL  # type: ignore

        size = floor_shares(shares)
        if size <= 0:
            return None
        args = OrderArgs(price=round(limit, 3), size=size, side=BUY if side == "buy" else SELL, token_id=token_id)
        resp = self._clob.post_order(self._clob.create_order(args), OrderType.FAK)
        if not resp or not resp.get("success", False):
            log.warning("order rejected: %s", resp)
            return None
        making = float(resp.get("makingAmount") or 0)
        taking = float(resp.get("takingAmount") or 0)
        # BUY: making = USDC paid, taking = shares got. SELL: the reverse.
        got_shares, usdc = (taking, making) if side == "buy" else (making, taking)
        if got_shares <= 0:
            return None
        px = usdc / got_shares
        return Fill(token_id, side, got_shares, px, fees.fee(got_shares, px))

    def buy(self, token_id, shares, limit_price, fees):
        return self._order("buy", token_id, shares, limit_price, fees)

    def sell(self, token_id, shares, limit_price, fees):
        return self._order("sell", token_id, shares, limit_price, fees)
