```
0xkyubi@lab:~/Polar $ whoami
──────────────────────────────────────────────────────────────────
modular algo-trading system — swappable strategy cores
driven by a shared engine. bitget USDT-M perpetuals.
no position closes without explicit telegram approval.
```

**`// architecture`**

```
scanner.py     (every 15 min)   → scans 20 perps, scores setups, places ENTRY limit orders
guardian.py    (every  5 min)   → watches open positions: cancel stale entries, place TP,
                                   trailing, send close-approval requests to Telegram
portfolio.py   (every 15 min)   → equity history, 10% drawdown circuit breaker,
                                   delta & BTC-correlation advisory
regime.py      (every  1 h)     → BTC 4h/1d trend + futures basis + options skew → regime.json
audit.py       (daily)          → cross-checks state files against broker; Sonnet explains issues

polar-bot.py                    → Telegram control bot (@owner_bot)
polar-user-bot.py               → customer copy-trading bot (@customer_bot)

lib/broker.py                   → ccxt Bitget USDT-M wrapper
lib/indicators.py               → pure-numpy RSI, EMA, ATR, z-score, rvol, correlation
lib/config.py                   → loads live/.env, exposes TG_TOKEN / TG_CHAT
```

The `live/` runtime folder is not part of this repository (it holds credentials and state and is backed up privately).

State is stored as JSON files in `live/state/`. Everything is append-only or atomic-replace — no database required.

---

`.: . . : <[ end of transmission ]> : . :.`
