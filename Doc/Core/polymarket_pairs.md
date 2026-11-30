# polymarket_pairs

Pair trading on Polymarket BTC Up/Down binary markets. Code: `Core/polymarket_pairs/`.

## Modules

| file | role |
|---|---|
| `client.py` | Gamma (`/markets`) + CLOB (`/book`, `/prices-history`) client, fee model, `PaperExecutor`, `LiveExecutor` (py-clob-client) |
| `pair_scanner.py` | `Y_pair = 1/(c_up + f(c_up) + c_down + f(c_down)) − 1`, opens only if `Y ≥ 2%`; walks both books for size |
| `beta_calibration.py` | `ln[p/(1−p)] = α + β·ln q − γ·ln(1−q)`, fit by IRLS on resolved markets |
| `position_manager.py` | opens pairs, completes or trims unmatched legs, settles resolved markets |
| `__main__.py` | CLI |

## Fees

Taker fee per share = `rate × p × (1 − p)` (USDC), read from the market's `feeSchedule`
when Gamma reports it, otherwise `--default-fee-rate` (0.05, the listed BTC 5m/15m rate).
Fees matter: 0.46 + 0.51 is 3.09% gross but ≈ 0.5% after fees at rate 0.05.

## Unmatched legs

Up and Down are bought separately (pricier leg first), so the second leg can fill short.
Each step, for the excess side:
1. buy the missing side if the completed pair still clears `min_yield`;
2. otherwise `q` = held token mid, `p_s` = calibrated probability, close = best bid.
   `keep_fraction = clip((p_s − bid) / full_keep_edge, 0, 1)` of the excess size at the
   time the leg became unmatched; the rest is sold (down to `bid − 0.02`).

## Calibration data

For each resolved market in the lookback, both tokens' prices are sampled at
600/420/300/180/120/60 s before end and labelled 1 if that token won.
Without a saved calibration the manager uses the identity (`p_s = q_s`).

## Usage

```
pip install pytest                      # tests
pip install py-clob-client              # only for --live
python -m Core.polymarket_pairs scan
python -m Core.polymarket_pairs calibrate --lookback-days 7
python -m Core.polymarket_pairs run --interval 30            # paper
python -m Core.polymarket_pairs run --live --budget 200      # real orders
python -m Core.polymarket_pairs status
```

Live env: `POLYMARKET_PRIVATE_KEY`, optional `POLYMARKET_FUNDER`, `POLYMARKET_SIGNATURE_TYPE` (0/1/2).
State: `Core/polymarket_pairs/data/state.json` (paper) or `state_live.json`.
