# Polar

A general-purpose trading system built from four swappable parts.

| Part | Job | Lives in |
|---|---|---|
| **Cores** | The strategies. They only *propose* a trade (entry, stop, target). They cannot size, place or close anything. | `src/polar/cores/` |
| **Rules** | Everything a trade must satisfy: stop required, minimum risk:reward, risk-based sizing, position limits, daily loss limit, drawdown breaker. Every proposal passes all of them, in order. | `src/polar/rules/` |
| **Guardians** | Independent watchers that make sure the strategies and the system are working: stale data, drift against the broker, a failing core. They alert, pause one core, or halt new entries. They can never close a position. | `src/polar/guardians/` |
| **Connectors** | Everything that touches the outside world: brokers, data, Telegram (notifications and the approval gate). | `src/polar/connectors/` |

```
core.on_bar() -> TradeIntent -> RuleSet (reject / resize / approve) -> Broker.open()
                                          ^                                 |
          Guardians watch data, broker state and cores; they can halt entries or pause a core
```

## Safety invariants (tested)
- A core cannot choose its own size past the rules.
- No position is closed by hand without explicit approval. Without an approver, every close request is denied. Telegram approval accepts only the configured chat, and silence, error or timeout mean no. Resting stop/target orders placed with the entry are not discretionary closes.
- A crashing guardian halts entries; a crashing core is isolated and then paused.
- Only `mode = "paper"` exists. Live broker connectors are not implemented yet, and the config refuses anything else.
- Secrets come from the environment (`POLAR_TELEGRAM_TOKEN`, `POLAR_TELEGRAM_CHAT_ID`), never from the repo or the config file.

## Install and use
```bash
pipx install .                      # puts `polar` on PATH (no dependencies, stdlib only)
mkdir -p ~/.config/polar && cp config/polar.example.toml ~/.config/polar/polar.toml
polar check ~/.config/polar/polar.toml
polar replay ~/.config/polar/polar.toml candles.csv   # ts,symbol,open,high,low,close,volume
```
Development: `pip install -e .[dev] && pytest`. Paper mode only; there is no live trading and no daemon yet.

## Add a part
- **Core**: subclass `Core`, return `TradeIntent`s from `on_bar`, register it in `factory.CORES`.
- **Rule**: subclass `Rule`, return approve / resize / reject, register it in `factory.RULES`.
- **Guardian**: subclass `Guardian`, return events, register it in `factory.GUARDIANS`.
- **Broker**: implement `connectors.base.Broker` (the stop and target must be placed together with the entry).

The previous strategy-specific code (VPA, Weekend Hunter, Bitget) is on the `archive/legacy` branch.
