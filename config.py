"""
config.py — Centralized Configuration & Credentials
FTMO $10,000 2-Step Swing Challenge (MT5) + Binance Mirror System
=================================================================
Challenge specs  (April 2026)
──────────────────────────────
  Balance          : $10,000 USD
  Phase 1 target   : $1,000  (10%)
  Phase 2 target   : $500    (5%)
  Daily loss limit : $500    (5%)   ← FTMO hard rule
  Circuit breaker  : $400    (4%)   ← internal stop ($100 safety buffer)
  Max total loss   : $1,000  (10%)
  Leverage         : 1:1 crypto swing
  Max open pos.    : 2       ← reduced from 3; prevents margin errors at 1:1
  Min trading days : 4 (per phase — filler-trade logic enforces this)

Hedge target  (April 2026)
───────────────────────────
  Challenge fee    : €89 EUR
  AUD/EUR rate     : ~0.61  →  €89 / 0.61 = $145.90 ≈ $146.00 AUD
  AUD/USD spot     : 0.717  (April 2026 — used for USDT sizing)
  target_gain_aud  : $146.00 AUD

SECURITY: All credentials load from environment variables.
Never commit real values to version control.
"""

import os
from dataclasses import dataclass, field
from typing import Dict, List
from zoneinfo import ZoneInfo

# ─────────────────────────────────────────────
# TIMEZONES
# ─────────────────────────────────────────────
PRAGUE_TZ = ZoneInfo("Europe/Prague")   # CET/CEST — FTMO's reference clock
SYDNEY_TZ = ZoneInfo("Australia/Sydney")
UTC_TZ    = ZoneInfo("UTC")

# ─────────────────────────────────────────────
# MT5 / FTMO PRIMARY ACCOUNT
# ─────────────────────────────────────────────
@dataclass
class MT5Config:
    login:    int = int(os.getenv("MT5_LOGIN",   "0"))
    password: str = os.getenv("MT5_PASSWORD",    "CHANGE_ME")
    server:   str = os.getenv("MT5_SERVER",      "FTMO-Server3")
    timeout:  int = 10_000   # ms

MT5 = MT5Config()

# ─────────────────────────────────────────────
# BINANCE SECONDARY (MIRROR) ACCOUNT
# ─────────────────────────────────────────────
@dataclass
class BinanceConfig:
    api_key:    str  = os.getenv("BINANCE_API_KEY",    "CHANGE_ME")
    api_secret: str  = os.getenv("BINANCE_SECRET_KEY", "CHANGE_ME")
    testnet:    bool = os.getenv("BINANCE_TESTNET", "false").lower() == "true"
    base_url:   str  = field(init=False)

    def __post_init__(self):
        self.base_url = (
            "https://testnet.binance.vision"
            if self.testnet
            else "https://api.binance.com"
        )

BINANCE = BinanceConfig()

# ─────────────────────────────────────────────
# INSTRUMENT UNIVERSE
# ─────────────────────────────────────────────
SYMBOL_MAP: Dict[str, str] = {
    "BTCUSD":  "BTCUSDT",
    "ETHUSD":  "ETHUSDT",
    "XRPUSD":  "XRPUSDT",
    "LNKUSD":  "LINKUSDT",
    "ADAUSD":  "ADAUSDT",
}
ACTIVE_INSTRUMENTS: List[str] = list(SYMBOL_MAP.keys())

# ─────────────────────────────────────────────
# MT5 CONTRACT SPECIFICATIONS
# 1:1 leverage — lot sizing is notional-capped accordingly.
# 1 lot = N coins; verify in MT5 → Symbol Properties.
# ─────────────────────────────────────────────
MT5_CONTRACT_SIZE: Dict[str, float] = {
    "BTCUSD":  1.0,        # 1 lot = 1 BTC
    "ETHUSD":  10.0,       # 1 lot = 10 ETH
    "XRPUSD":  10_000.0,   # 1 lot = 10,000 XRP
    "LNKUSD":  1_000.0,    # 1 lot = 1,000 LINK
    "ADAUSD":  100_000.0,  # 1 lot = 100,000 ADA
}

MT5_MIN_LOT: Dict[str, float] = {s: 0.01 for s in SYMBOL_MAP}
MT5_MAX_LOT: Dict[str, float] = {
    "BTCUSD":  5.0,
    "ETHUSD":  5.0,
    "XRPUSD":  5.0,
    "LNKUSD":  1.0,
    "ADAUSD":  5.0,
}
MT5_LOT_STEP: Dict[str, float] = {s: 0.01 for s in SYMBOL_MAP}

# 1:1 leverage hard cap: notional (lots × contract_size × price) ≤ account_equity
# MT5PositionSizer enforces this strictly before every order.
MT5_LEVERAGE: float = 1.0

# ─────────────────────────────────────────────
# FTMO CHALLENGE PARAMETERS  ($10,000 account)
# ─────────────────────────────────────────────
@dataclass
class FTMOConfig:
    account_balance:            float = 10_000.00

    # Phase 1
    phase1_profit_target:       float = 1_000.00    # 10%
    phase1_max_daily_loss:      float =   500.00    # 5%
    phase1_max_total_loss:      float = 1_000.00    # 10%
    phase1_min_trading_days:    int   = 4

    # Phase 2
    phase2_profit_target:       float =   500.00    # 5%
    phase2_max_daily_loss:      float =   500.00    # 5%
    phase2_max_total_loss:      float = 1_000.00    # 10%
    phase2_min_trading_days:    int   = 4

    # Active phase toggle  (1 or 2)
    active_phase:               int   = 1

    # Internal circuit breaker — $100 buffer before the FTMO $500 hard limit
    daily_loss_circuit_breaker: float = 400.00

    # Soft alert: warn when total drawdown reaches $800 ($200 before $1,000 max)
    total_loss_alert_threshold: float = 800.00

    # ── Filler-trade enforcement ──────────────────────────────────────────────
    # 0.01-lot BTCUSD filler placed at 10:00 CET when target is hit before
    # the 4-day minimum.  The position is immediately closed to lock in the
    # day-count with negligible P&L impact.
    filler_lot_size:            float = 0.01
    filler_symbol:              str   = "BTCUSD"
    filler_hour_cet:            int   = 10  # execute filler at 10:00 CET

    @property
    def current_profit_target(self) -> float:
        return self.phase1_profit_target if self.active_phase == 1 else self.phase2_profit_target

    @property
    def current_max_daily_loss(self) -> float:
        return self.phase1_max_daily_loss if self.active_phase == 1 else self.phase2_max_daily_loss

    @property
    def current_max_total_loss(self) -> float:
        return self.phase1_max_total_loss if self.active_phase == 1 else self.phase2_max_total_loss

    @property
    def current_min_trading_days(self) -> int:
        return self.phase1_min_trading_days if self.active_phase == 1 else self.phase2_min_trading_days

FTMO = FTMOConfig()

# ─────────────────────────────────────────────
# BINANCE MIRROR ACCOUNT PARAMETERS
# ─────────────────────────────────────────────
@dataclass
class MirrorConfig:
    """
    Hedge sizing rationale  ($10,000 account, €89 fee → $146 AUD target)
    ───────────────────────────────────────────────────────────────────────
    Fee conversion (April 2026):
      €89 EUR  ×  (1 / 0.61 AUD/EUR)  =  $145.90 ≈ $146.00 AUD

    USDT sizing derivation at AUD/USD 0.717:
      target_gain_usd  = 146.00 / 0.717           ≈  $203.63 USD
      gross_target_usd = 203.63 / (1 − 0.10)      ≈  $226.25 USD
      hedge_ratio      = 226.25 / 1,000            ≈   0.2263  (~22.6% notional)

    For every $1 of MT5 notional the mirror opens $0.2263 of inverse
    Binance notional.  If MT5 hits max drawdown ($1,000) the inverse
    position gains ≈$226 gross → ~$204 net → ~$146 AUD.

    (All computed at runtime in risk_engine.py → HedgeRatioCalculator)
    """
    binance_balance_aud:       float = 1_850.00   # AUD — update to actual balance

    # €89 fee at AUD/EUR ~0.61  →  $146.00 AUD
    target_gain_aud:           float =   146.00

    slippage_buffer_pct:       float =     0.10   # 10% gross-up for fees/slippage

    # MT5 drawdown level that triggers the full hedge recovery
    mt5_trigger_drawdown_usd:  float = 1_000.00

    # April 2026 AUD/USD spot rate — update when live FX feed is available
    audusd_fallback:           float =     0.717

    # Stealth variance applied to every Binance order (+1% to +3%)
    variance_min_pct:          float =     0.01
    variance_max_pct:          float =     0.03

    # Random execution delay between MT5 fill and Binance mirror
    exec_delay_min_s:          float =    10.0
    exec_delay_max_s:          float =    60.0

MIRROR = MirrorConfig()

# ─────────────────────────────────────────────
# STRATEGY / SIGNAL PARAMETERS
# ─────────────────────────────────────────────
@dataclass
class StrategyConfig:
    timeframe:           str   = "1h"

    ema_fast:            int   = 20
    ema_slow:            int   = 50

    adx_period:          int   = 14
    adx_threshold:       float = 25.0

    rsi_period:          int   = 14
    rsi_ob:              float = 65.0
    rsi_os:              float = 35.0

    atr_period:          int   = 14
    atr_sl_mult:         float = 1.5
    atr_tp_mult:         float = 1.5

    # ── CHANGED: 3 → 2  ──────────────────────────────────────────────────────
    # With 1:1 leverage on a $10K account, two high-notional crypto positions
    # (e.g. BTC + ETH) can consume most of the available margin.  Keeping the
    # cap at 2 prevents "Insufficient Margin" rejections on MT5 and ensures
    # there is always headroom for a filler trade if required.
    max_open_positions:  int   = 2

    risk_per_trade_pct:  float = 0.01   # 1% of equity per trade

STRATEGY = StrategyConfig()

# ─────────────────────────────────────────────
# LOGGING & OPERATIONAL
# ─────────────────────────────────────────────
@dataclass
class OpsConfig:
    log_level:           str = "INFO"
    log_file:            str = "logs/trading_system.log"
    heartbeat_interval:  int = 60     # seconds
    state_file:          str = "state/daily_state.json"
    db_path:             str = "db/trades.sqlite"

OPS = OpsConfig()

# ─────────────────────────────────────────────
# WEEKEND / MAINTENANCE GUARD
# ─────────────────────────────────────────────
WEEKEND_NEUTRALISE_GRACE_SECONDS: int      = 120
MAINTENANCE_WEEKDAYS:             List[int] = [6, 7]   # Saturday, Sunday
