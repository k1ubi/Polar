"""Beta calibration for unmatched (one-legged) positions.

Model (logistic regression on log-transformed prices, a.k.a. beta
calibration):

    ln[p_s / (1 − p_s)] = α + β·ln(q_s) − γ·ln(1 − q_s)

q_s is the raw probability estimate (the token's market price) and p_s the
calibrated fair probability. α = 0, β = γ = 1 is the identity (p_s = q_s),
which is where the fit starts.

Training data comes from resolved BTC Up/Down markets: for each market and
each token (Up and Down) we read the price `offset` seconds before the end
and label it 1 if that token won, 0 otherwise.

Decision rule for a held leg: if p_s > current close price (best bid), the
leg is worth more than we can sell it for → keep (part of) it; otherwise
reduce / close.
"""
from __future__ import annotations

import json
import logging
import os
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

import numpy as np

from .client import BinaryMarket, PolymarketClient

log = logging.getLogger(__name__)

EPS = 1e-4
DEFAULT_OFFSETS = (600, 420, 300, 180, 120, 60)  # seconds before market end
DEFAULT_PATH = Path(__file__).parent / "data" / "calibration.json"


def _design(q: np.ndarray) -> np.ndarray:
    q = np.clip(np.asarray(q, dtype=float), EPS, 1 - EPS)
    # columns: [1, ln q, −ln(1−q)] → coefficients [α, β, γ]
    return np.column_stack([np.ones_like(q), np.log(q), -np.log1p(-q)])


def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -50, 50)))


@dataclass
class BetaCalibration:
    alpha: float = 0.0
    beta: float = 1.0
    gamma: float = 1.0
    n_samples: int = 0
    log_loss: float | None = None
    log_loss_raw: float | None = None  # same data, uncalibrated q (for comparison)
    brier: float | None = None
    fitted_at: str | None = None
    meta: dict = field(default_factory=dict)

    @property
    def coef(self) -> np.ndarray:
        return np.array([self.alpha, self.beta, self.gamma])

    def predict(self, q: float | Sequence[float] | np.ndarray) -> float | np.ndarray:
        p = _sigmoid(_design(np.atleast_1d(q)) @ self.coef)
        return float(p[0]) if np.ndim(q) == 0 else p

    # ── persistence ───────────────────────────────────────────────────────

    def save(self, path: Path | str = DEFAULT_PATH) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path | str = DEFAULT_PATH) -> "BetaCalibration":
        return cls(**json.loads(Path(path).read_text()))

    @classmethod
    def identity(cls) -> "BetaCalibration":
        return cls()


def log_loss(p: np.ndarray, y: np.ndarray) -> float:
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def fit_beta_calibration(
    q: Sequence[float],
    y: Sequence[int],
    l2: float = 1e-3,
    max_iter: int = 100,
    tol: float = 1e-9,
) -> BetaCalibration:
    """Fit α, β, γ by Newton–Raphson (IRLS) logistic regression.

    `l2` is a small ridge penalty pulling β, γ toward 1 (identity) — keeps
    the fit stable on small or separable samples. α is unpenalised.
    """
    q = np.asarray(q, dtype=float)
    y = np.asarray(y, dtype=float)
    if q.shape != y.shape or q.size == 0:
        raise ValueError("q and y must be non-empty and the same length")
    X = _design(q)
    prior = np.array([0.0, 1.0, 1.0])
    P = np.diag([0.0, l2, l2]) * len(q)
    w = prior.copy()
    for _ in range(max_iter):
        p = _sigmoid(X @ w)
        grad = X.T @ (p - y) + P @ (w - prior)
        H = (X * (p * (1 - p))[:, None]).T @ X + P + 1e-9 * np.eye(3)
        step = np.linalg.solve(H, grad)
        w -= step
        if np.max(np.abs(step)) < tol:
            break

    p = _sigmoid(X @ w)
    return BetaCalibration(
        alpha=float(w[0]),
        beta=float(w[1]),
        gamma=float(w[2]),
        n_samples=int(q.size),
        log_loss=log_loss(p, y),
        log_loss_raw=log_loss(np.clip(q, EPS, 1 - EPS), y),
        brier=float(np.mean((p - y) ** 2)),
        fitted_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


# ─── Dataset from resolved markets ───────────────────────────────────────────


def price_at(history: list[tuple[int, float]], ts: int) -> float | None:
    """Last observed price at or before `ts`."""
    if not history:
        return None
    i = bisect_right([t for t, _ in history], ts) - 1
    return history[i][1] if i >= 0 else None


def build_samples(
    client: PolymarketClient,
    markets: list[BinaryMarket],
    offsets: Sequence[int] = DEFAULT_OFFSETS,
    fidelity_min: int = 1,
) -> tuple[np.ndarray, np.ndarray]:
    """(q, y) samples: each token's price `offset` s before end, labelled by outcome."""
    qs: list[float] = []
    ys: list[int] = []
    for m in markets:
        if m.resolved_up is None or m.end_date is None:
            continue
        end_ts = int(m.end_date.timestamp())
        start_ts = end_ts - max(offsets) - 120
        for token, won in ((m.up_token, m.resolved_up), (m.down_token, not m.resolved_up)):
            try:
                hist = client.price_history(token, start_ts, end_ts, fidelity_min)
            except Exception as e:
                log.warning("history failed for %s: %s", m.slug or m.market_id, e)
                continue
            for off in offsets:
                p = price_at(hist, end_ts - off)
                if p is None or not (0.0 < p < 1.0):
                    continue
                qs.append(p)
                ys.append(int(won))
    return np.array(qs), np.array(ys)


def calibrate_from_api(
    client: PolymarketClient,
    lookback: timedelta = timedelta(days=7),
    offsets: Sequence[int] = DEFAULT_OFFSETS,
    max_markets: int = 500,
    l2: float = 1e-3,
) -> BetaCalibration:
    now = datetime.now(timezone.utc)
    markets = client.resolved_updown_markets(since=now - lookback, until=now)[:max_markets]
    log.info("calibrating on %d resolved markets", len(markets))
    q, y = build_samples(client, markets, offsets)
    if q.size < 30:
        raise RuntimeError(f"only {q.size} samples — widen --lookback-days")
    cal = fit_beta_calibration(q, y, l2=l2)
    cal.meta = {
        "markets": len(markets),
        "lookback_days": lookback.total_seconds() / 86400,
        "offsets_s": list(offsets),
    }
    return cal


# ─── Decision rule ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LegDecision:
    q: float  # raw estimate (market mid)
    p_fair: float  # calibrated probability
    close_price: float  # price we could sell at now (best bid)
    keep_fraction: float  # 0 = close all, 1 = keep all

    @property
    def edge(self) -> float:
        return self.p_fair - self.close_price

    @property
    def action(self) -> str:
        if self.keep_fraction >= 1.0:
            return "keep"
        return "close" if self.keep_fraction <= 0.0 else "reduce"


def decide_leg(
    cal: BetaCalibration,
    q: float,
    close_price: float,
    full_keep_edge: float = 0.05,
) -> LegDecision:
    """Keep if p_s > close price, scaled by the edge.

    keep_fraction = clip((p_s − close) / full_keep_edge, 0, 1): an edge of
    `full_keep_edge` (default 5 points) or more keeps the whole leg; a
    smaller positive edge keeps a proportional part; no edge closes it.
    """
    p = float(cal.predict(q))
    edge = p - close_price
    if edge <= 0:
        k = 0.0
    elif full_keep_edge <= 0:
        k = 1.0
    else:
        k = min(1.0, edge / full_keep_edge)
    return LegDecision(q=q, p_fair=p, close_price=close_price, keep_fraction=k)
