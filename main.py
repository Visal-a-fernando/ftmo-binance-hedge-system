"""
main.py — Central Async Trading Loop
FTMO $10,000 2-Step Swing Challenge (MT5) + Binance Mirror System
=================================================================
April 2026 — €89 fee, AUD/USD 0.717, max_open_positions=2

Execution flow
──────────────
  1.  Startup: connect MT5 + Binance, build risk engine, restore daily state.
  2.  Heartbeat (60 s):
        a. WeekendGuard.check()           — neutralise on weekend / MT5 down
        b. CET midnight reset             — new daily window + state persist
        c. DailyLossGuard.update()        — trip circuit breaker at $400 loss
        d. Total drawdown soft alert      — warn at $800 loss
        e. _process_bars()                — signal pipeline + filler logic
  3.  Per new 1h bar (each instrument):
        i.   Fetch 100-bar OHLCV from MT5
        ii.  Compute EMA/ADX/RSI/ATR
        iii. Filler check — if profit target hit AND phase_days < 4 AND
             current CET hour ≥ 10 AND not yet traded today:
               → open 0.01-lot BTCUSD filler
               → immediately close it (market order)
               → record day as traded; NO Binance mirror
        iv.  If real signal AND profit target not yet hit: size → MT5 → mirror
  4.  Persist daily_state.json on every trade and midnight reset.
  5.  Log everything to logs/trading_system.log (10 MB rotating, 5 backups).

Key changes vs previous version
─────────────────────────────────
  • Filler trade now executes at 10:00 CET (not on the first bar after midnight)
    to ensure a predictable, liquid execution time.
  • Filler is opened AND immediately closed in _execute_filler_open_and_close()
    to lock in the day-count while minimising P&L risk on the locked-in profit.
  • max_open_positions reduced to 2 (config.py) — this file honours that cap.
  • All imports reference standard filenames (config, risk_engine, etc.).

pip install MetaTrader5 python-binance pandas pandas_ta
"""

from __future__ import annotations

# Load .env credentials before any config module is imported
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv not installed — rely on environment variables being set manually

import asyncio
import json
import logging
import os
import signal
import sys

# Fix Unicode output on Windows console (cp1252 → utf-8)
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import pandas as pd

# ── Internal modules — standard filenames ─────────────────────────────────────
from config import (
    MT5 as MT5_CFG,
    BINANCE as BINANCE_CFG,
    FTMO,
    MIRROR,
    STRATEGY,
    SYMBOL_MAP,
    ACTIVE_INSTRUMENTS,
    OPS,
    PRAGUE_TZ,
)
from risk_engine import (
    build_risk_engine,
    MT5PositionSizer,
    BinanceMirrorSizer,
    HedgeRatioCalculator,
    DailyLossGuard,
    FillerTradeChecker,
)
from indicator_lib import IndicatorEngine, SignalResult
from execution import (
    MT5Executor,
    BinanceExecutor,
    MirrorOrchestrator,
    WeekendGuard,
    MT5OrderResult,
    BinanceOrderResult,
)

try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None              # type: ignore[assignment]
    MT5_AVAILABLE = False


# ─────────────────────────────────────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────────────────────────────────────

def _setup_logging() -> logging.Logger:
    log_path = Path(OPS.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(
        fmt     = "%(asctime)s | %(levelname)-8s | %(name)-22s | %(message)s",
        datefmt = "%Y-%m-%d %H:%M:%S",
    )
    root = logging.getLogger()
    root.setLevel(getattr(logging, OPS.log_level.upper(), logging.INFO))

    fh = RotatingFileHandler(
        log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    root.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)
    return logging.getLogger("main")

logger = _setup_logging()


# ─────────────────────────────────────────────────────────────────────────────
# DAILY STATE
# ─────────────────────────────────────────────────────────────────────────────

class DailyState:
    """
    Persists per-session and per-phase data to state/daily_state.json.

    Fields
    ──────
    date_cet                    : today's CET date string (YYYY-MM-DD)
    session_open_equity         : equity at start of this CET day (daily-loss baseline)
    daily_trade_count           : number of orders placed today
    traded_today                : True if ≥ 1 trade placed today
    trading_days_with_activity  : list of distinct CET dates with ≥ 1 trade (phase-wide)
    cumulative_pnl              : phase-wide realised P&L in USD
    last_bar_time               : ISO timestamp of last processed 1h bar (bar-clock)

    Reset behaviour
    ───────────────
    At CET midnight:  date_cet, session_open_equity, daily_trade_count,
                      traded_today, and last_bar_time are reset.
    Cross-day fields (trading_days_with_activity, cumulative_pnl) are
    preserved across midnight resets and only reset when the phase changes.
    """

    def __init__(self):
        self.path = Path(OPS.state_file)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        self.date_cet:                   str            = ""
        self.session_open_equity:        float          = 0.0
        self.daily_trade_count:          int            = 0
        self.traded_today:               bool           = False
        self.trading_days_with_activity: list[str]      = []
        self.cumulative_pnl:             float          = 0.0
        self.last_bar_time:              dict[str, str] = {}

    # ── Persistence ───────────────────────────────────────────────────────────

    def load(self, current_equity: float) -> None:
        today = datetime.now(PRAGUE_TZ).strftime("%Y-%m-%d")
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text())
                if data.get("date_cet") == today:
                    self.date_cet                   = data["date_cet"]
                    self.session_open_equity        = data["session_open_equity"]
                    self.daily_trade_count          = data.get("daily_trade_count", 0)
                    self.traded_today               = data.get("traded_today", False)
                    self.trading_days_with_activity = data.get("trading_days_with_activity", [])
                    self.cumulative_pnl             = data.get("cumulative_pnl", 0.0)
                    lbt = data.get("last_bar_time", {})
                    self.last_bar_time = lbt if isinstance(lbt, dict) else {}
                    logger.info(
                        "DailyState | Restored | date=%s | equity=%.2f | "
                        "trades=%d | pnl=%.2f | phase_days=%d",
                        today, self.session_open_equity,
                        self.daily_trade_count, self.cumulative_pnl,
                        len(self.trading_days_with_activity),
                    )
                    return
            except (json.JSONDecodeError, KeyError) as exc:
                logger.warning("DailyState | Corrupt state file — resetting | %s", exc)
        self._full_reset(today, current_equity)

    def reset(self, current_equity: float) -> None:
        """Call at CET midnight: resets intra-day fields, preserves phase-wide counters."""
        today = datetime.now(PRAGUE_TZ).strftime("%Y-%m-%d")
        self.date_cet            = today
        self.session_open_equity = current_equity
        self.daily_trade_count   = 0
        self.traded_today        = False
        self.last_bar_time       = {}
        # trading_days_with_activity and cumulative_pnl carry forward
        self.save()
        logger.info(
            "DailyState | Daily reset | date=%s | equity=%.2f | "
            "phase_days=%d | cumulative_pnl=%.2f",
            today, current_equity,
            len(self.trading_days_with_activity), self.cumulative_pnl,
        )

    def _full_reset(self, today: str, equity: float) -> None:
        """Phase-start reset — clears all fields including cross-day counters."""
        self.date_cet                   = today
        self.session_open_equity        = equity
        self.daily_trade_count          = 0
        self.traded_today               = False
        self.trading_days_with_activity = []
        self.cumulative_pnl             = 0.0
        self.last_bar_time              = {}
        self.save()
        logger.info("DailyState | Phase reset | date=%s | equity=%.2f", today, equity)

    def save(self) -> None:
        self.path.write_text(json.dumps({
            "date_cet":                   self.date_cet,
            "session_open_equity":        self.session_open_equity,
            "daily_trade_count":          self.daily_trade_count,
            "traded_today":               self.traded_today,
            "trading_days_with_activity": self.trading_days_with_activity,
            "cumulative_pnl":             self.cumulative_pnl,
            "last_bar_time":              self.last_bar_time,
        }, indent=2))

    # ── Mutators ──────────────────────────────────────────────────────────────

    def record_trade(self, pnl_usd: float = 0.0) -> None:
        """Call once per confirmed MT5 order fill."""
        self.daily_trade_count += 1
        self.traded_today       = True
        self.cumulative_pnl    += pnl_usd
        today = datetime.now(PRAGUE_TZ).strftime("%Y-%m-%d")
        if today not in self.trading_days_with_activity:
            self.trading_days_with_activity.append(today)
        self.save()

    def update_last_bar(self, symbol: str, bar_time: str) -> None:
        self.last_bar_time[symbol] = bar_time
        self.save()

    @property
    def phase_trading_days(self) -> int:
        return len(self.trading_days_with_activity)


# ─────────────────────────────────────────────────────────────────────────────
# OHLCV FETCHER
# ─────────────────────────────────────────────────────────────────────────────

class OHLCVFetcher:
    TF_MAP = {"1h": 16385}   # mt5.TIMEFRAME_H1

    def fetch(self, symbol: str, n_bars: int = 100) -> Optional[pd.DataFrame]:
        if not MT5_AVAILABLE:
            logger.error("OHLCVFetcher | MetaTrader5 not available")
            return None
        tf    = self.TF_MAP.get(STRATEGY.timeframe, 16385)
        rates = mt5.copy_rates_from_pos(symbol, tf, 0, n_bars)
        if rates is None or len(rates) == 0:
            logger.error("OHLCVFetcher | No data for %s | %s", symbol, mt5.last_error())
            return None
        df = pd.DataFrame(rates)
        df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
        df.set_index("time", inplace=True)
        df.rename(columns={"tick_volume": "volume"}, inplace=True)
        return df[["open", "high", "low", "close", "volume"]].astype(float)

    def latest_bar_time(self, symbol: str) -> Optional[str]:
        """Return timestamp of the most recently CLOSED 1h bar."""
        df = self.fetch(symbol, n_bars=2)
        if df is None or len(df) < 2:
            return None
        return str(df.index[-2])


# ─────────────────────────────────────────────────────────────────────────────
# TRADING SYSTEM
# ─────────────────────────────────────────────────────────────────────────────

class TradingSystem:

    def __init__(self):
        self.mt5_exec      = MT5Executor()
        self.bn_exec       = BinanceExecutor()
        self.orchestrator  = MirrorOrchestrator(self.bn_exec)
        self.weekend_guard = WeekendGuard(self.mt5_exec, self.bn_exec)
        self.indicator_eng = IndicatorEngine()
        self.ohlcv_fetcher = OHLCVFetcher()
        self.daily_state   = DailyState()

        self.mt5_sizer:   Optional[MT5PositionSizer]     = None
        self.bn_sizer:    Optional[BinanceMirrorSizer]   = None
        self.hedge_calc:  Optional[HedgeRatioCalculator] = None
        self.daily_guard: Optional[DailyLossGuard]       = None
        self.filler:      Optional[FillerTradeChecker]   = None

        self._running      = False
        self._shutdown_evt = asyncio.Event()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def startup(self) -> bool:
        logger.info("=" * 72)
        logger.info("FTMO $10,000 Swing System | STARTUP | Phase=%d", FTMO.active_phase)
        logger.info("  Balance           : $%.2f", FTMO.account_balance)
        logger.info("  Circuit breaker   : $%.2f daily loss", FTMO.daily_loss_circuit_breaker)
        logger.info("  Max open positions: %d", STRATEGY.max_open_positions)
        logger.info("  Hedge target      : $%.2f AUD (€89 fee) | AUD/USD %.3f",
                    MIRROR.target_gain_aud, MIRROR.audusd_fallback)
        logger.info("  Hedge trigger     : $%.2f USD drawdown",
                    MIRROR.mt5_trigger_drawdown_usd)
        logger.info("  Instruments       : %s", ", ".join(ACTIVE_INSTRUMENTS))
        logger.info("  Filler hour (CET) : %02d:00", FTMO.filler_hour_cet)
        logger.info("=" * 72)

        mt5_ok = await self.mt5_exec.connect()
        if not mt5_ok:
            logger.critical("STARTUP FAILED | Cannot connect to MT5")
            return False
        self.bn_exec.connect()

        (self.mt5_sizer, self.bn_sizer,
         self.hedge_calc, self.daily_guard, self.filler) = build_risk_engine(
            audusd_rate=MIRROR.audusd_fallback
        )

        equity = await self.mt5_exec.get_equity()
        self.daily_state.load(current_equity=equity)

        logger.info(
            "STARTUP complete | equity=%.2f | daily_budget=%.2f | "
            "phase_days=%d | cumulative_pnl=%.2f",
            equity, self.daily_guard.remaining_budget,
            self.daily_state.phase_trading_days,
            self.daily_state.cumulative_pnl,
        )
        self._running = True
        return True

    async def shutdown(self, reason: str = "clean_shutdown") -> None:
        logger.info("SHUTDOWN | reason=%s", reason)
        self._running = False
        self._shutdown_evt.set()
        await self.mt5_exec.disconnect()
        self.daily_state.save()
        logger.info("SHUTDOWN complete")

    # ── Main loop ─────────────────────────────────────────────────────────────

    async def run(self) -> None:
        if not await self.startup():
            return
        logger.info("Heartbeat loop | interval=%ds", OPS.heartbeat_interval)
        while self._running and not self._shutdown_evt.is_set():
            try:
                await self._heartbeat()
            except DailyLossGuard.CircuitBreakerTriggered as exc:
                logger.critical("CIRCUIT BREAKER | %s | Waiting for CET midnight reset.", exc)
            except Exception as exc:
                logger.exception("Unhandled exception in heartbeat: %s", exc)
            try:
                await asyncio.wait_for(
                    self._shutdown_evt.wait(),
                    timeout=float(OPS.heartbeat_interval),
                )
                break
            except asyncio.TimeoutError:
                pass
        await self.shutdown()

    # ── Heartbeat ─────────────────────────────────────────────────────────────

    async def _heartbeat(self) -> None:
        now_prague = datetime.now(PRAGUE_TZ)
        today_cet  = now_prague.strftime("%Y-%m-%d")

        # 1. Weekend / MT5 connectivity guard
        system_ok = await self.weekend_guard.check()
        if not system_ok:
            logger.info("Heartbeat | WeekendGuard active — skipping bar logic")
            return

        # 2. CET midnight daily reset
        if today_cet != self.daily_state.date_cet:
            equity = await self.mt5_exec.get_equity()
            self.daily_state.reset(equity)
            self.daily_guard.reset()
            logger.info("CET midnight reset | date=%s | equity=%.2f", today_cet, equity)

        # 3. DailyLossGuard — may raise CircuitBreakerTriggered
        equity = await self.mt5_exec.get_equity()
        self.daily_guard.update(
            current_equity      = equity,
            session_open_equity = self.daily_state.session_open_equity,
        )

        # 4. Heartbeat log
        open_count = await self.mt5_exec.count_open_positions()

        # 4b. Close orphaned Binance mirrors for MT5 positions that have closed.
        # MT5 closes positions automatically when TP or SL is hit; the mirror
        # side has no equivalent trigger, so we must detect and close it here.
        mt5_open_positions = await self.mt5_exec.get_open_positions()
        mt5_open_symbols   = {p["symbol"] for p in mt5_open_positions}
        for mt5_sym in ACTIVE_INSTRUMENTS:
            bn_sym      = SYMBOL_MAP[mt5_sym]
            bn_open     = await self.bn_exec.get_open_positions(symbol=bn_sym)
            if bn_open and mt5_sym not in mt5_open_symbols:
                logger.info(
                    "Mirror sync | %s closed on MT5 → closing orphaned Binance mirror %s",
                    mt5_sym, bn_sym,
                )
                asyncio.create_task(
                    self.orchestrator.close_mirror_for_symbol(mt5_sym),
                    name=f"mirror_close_{mt5_sym}",
                )

        # 4a. Update cumulative PnL from live equity when no positions are open.
        # record_trade() is called at order open with pnl_usd=0; we derive the
        # true realized PnL here so phase-target and filler logic stay accurate.
        if open_count == 0:
            realized_pnl = equity - FTMO.account_balance
            if abs(realized_pnl - self.daily_state.cumulative_pnl) > 0.01:
                self.daily_state.cumulative_pnl = realized_pnl
                self.daily_state.save()
                logger.info("PnL sync | cumulative_pnl=%.2f", realized_pnl)

        logger.info(
            "Heartbeat | equity=%.2f | daily_loss=%.2f | budget_left=%.2f | "
            "open_pos=%d | phase=%d | phase_days=%d | cumulative_pnl=%.2f | "
            "cet_hour=%02d",
            equity, self.daily_guard.current_loss, self.daily_guard.remaining_budget,
            open_count, FTMO.active_phase,
            self.daily_state.phase_trading_days, self.daily_state.cumulative_pnl,
            now_prague.hour,
        )

        # 5. Total drawdown soft alert
        balance    = await self.mt5_exec.get_balance()
        total_loss = max(0.0, FTMO.account_balance - balance)
        if total_loss >= FTMO.total_loss_alert_threshold:
            logger.warning(
                "TOTAL DRAWDOWN ALERT | total_loss=%.2f | limit=%.2f",
                total_loss, FTMO.current_max_total_loss,
            )

        # 6. Bar processing
        if self.daily_guard.is_tripped:
            logger.info("Heartbeat | Circuit breaker tripped — skipping bars")
            return
        await self._process_bars(now_prague)

    # ── Bar Processing ─────────────────────────────────────────────────────────

    async def _process_bars(self, now_prague: datetime) -> None:
        open_count = await self.mt5_exec.count_open_positions()

        # ── Filler-trade gate (time-of-day aware) ──────────────────────────────
        # Only attempt filler at or after filler_hour_cet (10:00 CET).
        # This prevents spurious early-morning triggers and ensures execution
        # during a liquid trading window.
        at_or_after_filler_hour = now_prague.hour >= FTMO.filler_hour_cet
        if at_or_after_filler_hour:
            await self._check_filler_trade()

        for symbol in ACTIVE_INSTRUMENTS:
            # New bar detection — per symbol
            bar_time = self.ohlcv_fetcher.latest_bar_time(symbol)
            if bar_time is None:
                continue
            if bar_time == self.daily_state.last_bar_time.get(symbol):
                logger.debug("Bar | %s | no new bar", symbol)
                continue

            # Position cap (max 2 open positions)
            if open_count >= STRATEGY.max_open_positions:
                logger.info(
                    "Bar | %s | max_open_positions=%d reached — skipping",
                    symbol, STRATEGY.max_open_positions,
                )
                continue

            # Skip if symbol already has an open position
            if await self.mt5_exec.get_open_positions(symbol=symbol):
                logger.debug("Bar | %s | already open — skipping", symbol)
                continue

            # Pause signal-based trades once profit target is locked in
            if self.daily_state.cumulative_pnl >= FTMO.current_profit_target:
                logger.info(
                    "Bar | %s | profit target reached (%.2f ≥ %.2f) — "
                    "signal trades paused; filler logic handles day-count",
                    symbol, self.daily_state.cumulative_pnl, FTMO.current_profit_target,
                )
                continue

            # Fetch OHLCV
            loop = asyncio.get_event_loop()
            df   = await loop.run_in_executor(None, self.ohlcv_fetcher.fetch, symbol, 100)
            if df is None or len(df) < IndicatorEngine.MIN_BARS:
                logger.warning("Bar | %s | insufficient OHLCV data", symbol)
                continue

            # Compute indicators
            sig = self.indicator_eng.compute(df, symbol)
            if not sig.is_tradeable:
                logger.info("Bar | %s | signal=none — no trade", symbol)
                continue

            logger.info(
                "Bar | %s | SIGNAL=%s | ATR=%.6f | ADX=%.2f | RSI=%.2f",
                symbol, sig.signal.upper(), sig.atr, sig.adx, sig.rsi,
            )
            await self._execute_trade(sig)
            open_count += 1

        # Advance the bar clock — per symbol
        for symbol in ACTIVE_INSTRUMENTS:
            ref_bar = self.ohlcv_fetcher.latest_bar_time(symbol)
            if ref_bar:
                self.daily_state.update_last_bar(symbol, ref_bar)

    # ── Filler Trade — Open + Immediate Close ─────────────────────────────────

    async def _check_filler_trade(self) -> None:
        """
        Evaluates whether a filler trade is needed and, if so, executes it.

        Enhanced logic vs previous version
        ────────────────────────────────────
        The previous version opened the filler and left it running (it would
        eventually hit SL or TP).  This version opens AND immediately closes
        the filler in the same heartbeat tick:

          open  → record day-count → close (market order) → log P&L

        This approach:
          • Guarantees the day counts regardless of how the market moves
          • Eliminates overnight exposure on the filler position
          • Keeps the realised P&L impact to bid/ask spread only (~$5–$15)
          • Is safer when profit is already locked in and risk must be minimised

        The time-of-day gate (≥ FTMO.filler_hour_cet = 10:00 CET) is applied
        in _process_bars() before this method is called.
        """
        if not self.filler.needs_filler(
            total_pnl_usd        = self.daily_state.cumulative_pnl,
            trading_days_count   = self.daily_state.phase_trading_days,
            already_traded_today = self.daily_state.traded_today,
        ):
            return

        logger.info(
            "FILLER TRADE | Preparing open+close sequence | "
            "phase_days=%d/%d | pnl=%.2f/%.2f",
            self.daily_state.phase_trading_days, FTMO.current_min_trading_days,
            self.daily_state.cumulative_pnl, FTMO.current_profit_target,
        )

        await self._execute_filler_open_and_close()

    async def _execute_filler_open_and_close(self) -> None:
        """
        1. Fetch BTCUSD OHLCV to get current price and ATR.
        2. Size a 0.01-lot filler order.
        3. Open the position on MT5.
        4. Record the day as traded (day-count satisfied).
        5. Immediately close the position (market order in opposite direction).
        6. Log the full audit trail.

        No Binance mirror is placed at any point.
        """
        loop = asyncio.get_event_loop()
        df   = await loop.run_in_executor(
            None, self.ohlcv_fetcher.fetch, FTMO.filler_symbol, 60
        )
        if df is None or len(df) < IndicatorEngine.MIN_BARS:
            logger.warning(
                "FILLER TRADE | Cannot fetch OHLCV for %s — skipping",
                FTMO.filler_symbol,
            )
            return

        sig       = self.indicator_eng.compute(df, FTMO.filler_symbol)
        direction = "long" if sig.ema_fast >= sig.ema_slow else "short"
        sizing    = self.filler.filler_sizing(sig.close, sig.atr, direction)

        logger.info(
            "FILLER TRADE | OPEN | %s | dir=%s | lots=%.2f | entry~%.4f | "
            "SL=%.4f | TP=%.4f | phase_days=%d/%d",
            sizing.symbol, direction, sizing.lots, sig.close,
            sizing.sl_price, sizing.tp_price,
            self.daily_state.phase_trading_days, FTMO.current_min_trading_days,
        )

        # ── Step 3: Open the filler position ─────────────────────────────────
        open_result = await self.mt5_exec.place_market_order(
            sizing    = sizing,
            direction = direction,
            comment   = "FILLER_OPEN",
        )

        if not open_result.success:
            logger.error(
                "FILLER TRADE | OPEN FAILED | %s", open_result.error_msg
            )
            return

        logger.info(
            "FILLER TRADE | OPEN FILLED | ticket=%d | price=%.4f",
            open_result.ticket or 0, open_result.open_price,
        )

        # ── Step 4: Record the day as traded immediately after the open ───────
        # We record here (not after close) so that even if the close fails,
        # the day-count is still satisfied — the open IS the qualifying trade.
        self.daily_state.record_trade(pnl_usd=0.0)
        logger.info(
            "FILLER TRADE | Day-count recorded | phase_days now=%d",
            self.daily_state.phase_trading_days,
        )

        # ── Step 5: Immediately close the position ────────────────────────────
        # Small delay (1 second) to ensure the position registers in MT5's
        # internal state before we attempt to close it.
        await asyncio.sleep(1.0)

        if open_result.ticket is not None:
            close_ok = await self.mt5_exec.close_position_by_ticket(open_result.ticket)
            if close_ok:
                logger.info(
                    "FILLER TRADE | CLOSED | ticket=%d | "
                    "Spread cost only — profit target remains protected.",
                    open_result.ticket,
                )
            else:
                logger.warning(
                    "FILLER TRADE | CLOSE FAILED for ticket=%d | "
                    "Position remains open — monitor manually.",
                    open_result.ticket,
                )
        else:
            logger.warning(
                "FILLER TRADE | No ticket returned from open — cannot close. "
                "Check MT5 positions manually."
            )

        # ── Step 6: Audit log ─────────────────────────────────────────────────
        logger.info(
            "FILLER_AUDIT | symbol=%s | direction=%s | lots=%.2f | "
            "open_price=%.4f | ticket=%s | phase_days=%d/%d | "
            "cumulative_pnl=%.2f",
            sizing.symbol, direction, sizing.lots,
            open_result.open_price, str(open_result.ticket),
            self.daily_state.phase_trading_days, FTMO.current_min_trading_days,
            self.daily_state.cumulative_pnl,
        )

    # ── Full Signal Trade Pipeline ─────────────────────────────────────────────

    async def _execute_trade(self, sig: SignalResult) -> None:
        symbol = sig.symbol
        equity = await self.mt5_exec.get_equity()

        # Size MT5 order
        try:
            mt5_sizing = self.mt5_sizer.calculate(
                symbol         = symbol,
                entry_price    = sig.close,
                atr            = sig.atr,
                direction      = sig.signal,
                account_equity = equity,
            )
        except (ValueError, ZeroDivisionError) as exc:
            logger.error("MT5 sizing failed | %s | %s", symbol, exc)
            return

        logger.info(
            "Sizing | %s | lots=%.2f | notional=$%.2f | risk=$%.2f | "
            "SL=%.5f | TP=%.5f",
            symbol, mt5_sizing.lots, mt5_sizing.notional_usd,
            mt5_sizing.risk_usd, mt5_sizing.sl_price, mt5_sizing.tp_price,
        )

        # Size Binance mirror
        binance_symbol = SYMBOL_MAP[symbol]
        bn_sizing = self.bn_sizer.calculate(
            mt5_result    = mt5_sizing,
            mt5_direction = sig.signal,
            binance_price = sig.close,
        )
        logger.info(
            "Mirror sizing | %s | side=%s | qty=%.6f | notional=$%.4f | variance=%.4fx",
            binance_symbol, bn_sizing.side, bn_sizing.quantity,
            bn_sizing.notional_usdt, bn_sizing.variance_factor,
        )

        # Place MT5 master order
        mt5_result = await self.mt5_exec.place_market_order(
            sizing    = mt5_sizing,
            direction = sig.signal,
            comment   = f"EMA_{FTMO.active_phase}P",
        )
        if not mt5_result.success:
            logger.error(
                "MT5 order FAILED | %s | code=%s | %s",
                symbol, mt5_result.error_code, mt5_result.error_msg,
            )
            return

        logger.info(
            "MT5 FILLED | %s | ticket=%d | price=%.5f | lots=%.2f",
            symbol, mt5_result.ticket or 0, mt5_result.open_price, mt5_result.lots,
        )
        self.daily_state.record_trade(pnl_usd=0.0)

        # Fire Binance mirror (background, 10–60 s random delay)
        logger.info(
            "Mirror | Queuing inverse %s %s — fires in 10–60 s",
            bn_sizing.side, binance_symbol,
        )
        asyncio.create_task(
            self.orchestrator.mirror(
                mt5_result     = mt5_result,
                mt5_direction  = sig.signal,
                binance_sizing = bn_sizing,
            ),
            name=f"mirror_{symbol}_{mt5_result.ticket}",
        )

        # Structured audit log
        self._log_trade_audit(sig, mt5_result, mt5_sizing, bn_sizing)

    # ── Logging helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _log_trade_audit(sig, mt5_result, mt5_sizing, bn_sizing) -> None:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        logger.info(
            "TRADE_AUDIT | ts=%s | symbol=%s | direction=%s | "
            "mt5_ticket=%s | mt5_lots=%.2f | mt5_price=%.5f | "
            "mt5_sl=%.5f | mt5_tp=%.5f | mt5_risk=$%.2f | "
            "bn_symbol=%s | bn_side=%s | bn_qty=%.6f | "
            "bn_notional=$%.4f | variance=%.4f | "
            "atr=%.6f | adx=%.4f | rsi=%.4f",
            now, sig.symbol, sig.signal,
            mt5_result.ticket, mt5_sizing.lots, mt5_result.open_price,
            mt5_sizing.sl_price, mt5_sizing.tp_price, mt5_sizing.risk_usd,
            bn_sizing.symbol, bn_sizing.side, bn_sizing.quantity,
            bn_sizing.notional_usdt, bn_sizing.variance_factor,
            sig.atr, sig.adx, sig.rsi,
        )


# ─────────────────────────────────────────────────────────────────────────────
# OS SIGNAL HANDLERS + ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def _install_signal_handlers(system: TradingSystem, loop: asyncio.AbstractEventLoop) -> None:
    def _handle(sig_name: str):
        logger.info("OS signal %s — shutting down", sig_name)
        loop.create_task(system.shutdown(reason=sig_name))

    for sig_name in ("SIGINT", "SIGTERM"):
        try:
            loop.add_signal_handler(
                getattr(signal, sig_name),
                lambda s=sig_name: _handle(s),
            )
        except (NotImplementedError, AttributeError):
            pass   # Windows does not support loop.add_signal_handler


async def _main() -> None:
    system = TradingSystem()
    loop   = asyncio.get_event_loop()
    _install_signal_handlers(system, loop)
    try:
        await system.run()
    except KeyboardInterrupt:
        await system.shutdown(reason="KeyboardInterrupt")


if __name__ == "__main__":
    for directory in ("logs", "state", "db"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    asyncio.run(_main())
