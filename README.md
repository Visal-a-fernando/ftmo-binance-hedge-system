# FTMO + Binance Hedge System

An async dual-platform trading system built around an **FTMO $10,000 2-Step
Swing Challenge** (executed on MetaTrader 5) with a **Binance mirror/hedge** leg.
It pairs a live signal pipeline with a strict, FTMO-aware risk engine.

> **Research / educational only. Not financial advice.** This is an earlier
> dual-platform *experiment*. A later project
> ([`ftmo-validated-bot`](../ftmo-validated-bot)) concludes that hedging across a
> mirror account is net-negative and against FTMO's terms, and instead trades a
> single account cleanly. Read both to see how the thinking evolved.

## Architecture

A single async heartbeat (60s) drives the whole system:

```
main.py            # central async loop: heartbeat, per-bar signal pipeline
config.py          # instruments, fees, thresholds, account params
indicator_lib.py   # EMA / ADX / RSI / ATR
risk_engine.py     # DailyLossGuard, WeekendGuard, drawdown circuit breakers
execution.py       # MT5 + Binance order placement
dashboard.py       # terminal status view
```

Risk engine highlights:

- **Daily-loss circuit breaker** trips *before* the FTMO hard limit.
- **Total-drawdown soft alert** warns ahead of the challenge cap.
- **WeekendGuard** neutralises exposure on weekends / when MT5 is unreachable.
- **CET midnight reset** rolls the daily window and persists state.

## Setup

```bash
pip install -r requirements.txt   # MetaTrader5, python-binance, etc.
cp .env.example .env              # then fill in your MT5 + Binance testnet keys
python main.py
```

All credentials come from `.env` (git-ignored). Exchange keys must be
**trade-only with withdrawals disabled**; the config defaults to Binance
**testnet**.

## Note on scope

This repository documents an architecture and risk framework. It expects a live
MT5 terminal and exchange connectivity to run end to end; it is published as a
portfolio/reference piece, not a turnkey money-maker.

## License

MIT - see `LICENSE`.
