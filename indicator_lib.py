"""
indicator_lib.py — Signal Computation Library
FTMO $10,000 2-Step Swing Challenge (MT5) + Binance Mirror System
=================================================================
Uses pandas_ta for:
  EMA(20), EMA(50)   — crossover signal
  ADX(14) > 25       — trend-strength filter
  RSI(14)            — extreme-zone guard (avoid OB/OS entries)
  ATR(14)            — dynamic stop-loss / take-profit sizing

Minimum bars required: EMA(50) + 5 = 55 bars.
pip install pandas pandas_ta
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import pandas as pd

try:
    import pandas_ta as ta
    TA_AVAILABLE = True
except ImportError:
    ta = None           # type: ignore[assignment]
    TA_AVAILABLE = False

from config import STRATEGY

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# SIGNAL RESULT
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SignalResult:
    symbol:          str
    signal:          str      # "long" | "short" | "none"
    ema_fast:        float    # latest EMA(20)
    ema_slow:        float    # latest EMA(50)
    adx:             float    # latest ADX(14)
    rsi:             float    # latest RSI(14)
    atr:             float    # latest ATR(14) — passed to risk_engine
    close:           float    # most recent close price
    crossover:       str      # "bullish" | "bearish" | "none"
    adx_pass:        bool
    rsi_pass:        bool
    bars_available:  int

    @property
    def is_tradeable(self) -> bool:
        return self.signal in ("long", "short")


# ─────────────────────────────────────────────────────────────────────────────
# INDICATOR ENGINE
# ─────────────────────────────────────────────────────────────────────────────

class IndicatorEngine:
    """
    Stateless signal computer.  Accepts a standard OHLCV DataFrame
    and returns a fully populated SignalResult.

    Signal logic
    ────────────
    LONG  : EMA(20) crosses ABOVE EMA(50)  AND  ADX > 25  AND  RSI < 65
    SHORT : EMA(20) crosses BELOW EMA(50)  AND  ADX > 25  AND  RSI > 35
    NONE  : any filter fails, or no crossover on this bar
    """

    MIN_BARS: int = STRATEGY.ema_slow + 5   # 55

    def compute(self, df: pd.DataFrame, symbol: str) -> SignalResult:
        """
        Parameters
        ──────────
        df      OHLCV DataFrame — lowercase columns: open, high, low, close, volume
                DatetimeIndex (UTC preferred)
        symbol  MT5 symbol string (used only for logging)
        """
        if not TA_AVAILABLE:
            raise RuntimeError("pandas_ta is not installed — run: pip install pandas_ta")

        required = {"open", "high", "low", "close", "volume"}
        missing  = required - set(df.columns)
        if missing:
            raise ValueError(f"DataFrame missing columns: {missing}")

        n_bars = len(df)
        if n_bars < self.MIN_BARS:
            logger.warning(
                "IndicatorEngine | %s | only %d bars available (need %d) → no signal",
                symbol, n_bars, self.MIN_BARS,
            )
            return self._no_signal(symbol, n_bars, float(df["close"].iloc[-1]))

        # ── EMA ───────────────────────────────────────────────────────────────
        df = df.copy()
        df["ema_fast"] = ta.ema(df["close"], length=STRATEGY.ema_fast)
        df["ema_slow"] = ta.ema(df["close"], length=STRATEGY.ema_slow)

        # ── ADX ───────────────────────────────────────────────────────────────
        adx_df  = ta.adx(df["high"], df["low"], df["close"], length=STRATEGY.adx_period)
        adx_col = f"ADX_{STRATEGY.adx_period}"
        df["adx"] = adx_df[adx_col] if (adx_df is not None and adx_col in adx_df.columns) \
                    else float("nan")

        # ── RSI ───────────────────────────────────────────────────────────────
        df["rsi"] = ta.rsi(df["close"], length=STRATEGY.rsi_period)

        # ── ATR ───────────────────────────────────────────────────────────────
        atr_series = ta.atr(df["high"], df["low"], df["close"], length=STRATEGY.atr_period)
        df["atr"]  = atr_series if atr_series is not None else float("nan")

        # ── Current and previous bar values ───────────────────────────────────
        last = df.iloc[-1]
        prev = df.iloc[-2]

        ema_fast_now  = float(last["ema_fast"])
        ema_slow_now  = float(last["ema_slow"])
        ema_fast_prev = float(prev["ema_fast"])
        ema_slow_prev = float(prev["ema_slow"])
        adx_now       = float(last["adx"])
        rsi_now       = float(last["rsi"])
        atr_now       = float(last["atr"])
        close_now     = float(last["close"])

        # NaN guard
        for name, val in [
            ("ema_fast", ema_fast_now), ("ema_slow", ema_slow_now),
            ("adx",      adx_now),      ("rsi",     rsi_now),
            ("atr",      atr_now),
        ]:
            if pd.isna(val):
                logger.warning("IndicatorEngine | %s | NaN in %s → no signal", symbol, name)
                return self._no_signal(symbol, n_bars, close_now)

        # ── EMA crossover ─────────────────────────────────────────────────────
        bullish_cross = (ema_fast_prev <= ema_slow_prev) and (ema_fast_now > ema_slow_now)
        bearish_cross = (ema_fast_prev >= ema_slow_prev) and (ema_fast_now < ema_slow_now)
        crossover     = "bullish" if bullish_cross else ("bearish" if bearish_cross else "none")

        # ── Filter checks ─────────────────────────────────────────────────────
        adx_pass        = adx_now > STRATEGY.adx_threshold
        rsi_pass_long   = rsi_now < STRATEGY.rsi_ob   # not overbought
        rsi_pass_short  = rsi_now > STRATEGY.rsi_os   # not oversold

        # ── Final signal ──────────────────────────────────────────────────────
        signal   = "none"
        rsi_pass = False
        if crossover == "bullish" and adx_pass and rsi_pass_long:
            signal   = "long"
            rsi_pass = True
        elif crossover == "bearish" and adx_pass and rsi_pass_short:
            signal   = "short"
            rsi_pass = True
        elif adx_pass:
            rsi_pass = rsi_pass_long or rsi_pass_short

        result = SignalResult(
            symbol         = symbol,
            signal         = signal,
            ema_fast       = round(ema_fast_now, 6),
            ema_slow       = round(ema_slow_now, 6),
            adx            = round(adx_now, 4),
            rsi            = round(rsi_now, 4),
            atr            = round(atr_now, 6),
            close          = round(close_now, 6),
            crossover      = crossover,
            adx_pass       = adx_pass,
            rsi_pass       = rsi_pass,
            bars_available = n_bars,
        )
        logger.info(
            "Signal | %-8s | EMA20=%.4f EMA50=%.4f | ADX=%.2f [%s] | "
            "RSI=%.2f [%s] | ATR=%.6f | cross=%-8s → %s",
            symbol,
            ema_fast_now, ema_slow_now,
            adx_now, "PASS" if adx_pass else "FAIL",
            rsi_now, "PASS" if rsi_pass else "FAIL",
            atr_now, crossover, signal.upper(),
        )
        return result

    @staticmethod
    def _no_signal(symbol: str, n_bars: int, close: float) -> SignalResult:
        return SignalResult(
            symbol=symbol, signal="none",
            ema_fast=0.0, ema_slow=0.0, adx=0.0, rsi=50.0, atr=0.0,
            close=close, crossover="none", adx_pass=False, rsi_pass=False,
            bars_available=n_bars,
        )
