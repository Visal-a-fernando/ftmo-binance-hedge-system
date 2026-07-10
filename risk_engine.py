"""
risk_engine.py — Hedge-Ratio Math & Lot-Sizing Engine
FTMO $10,000 2-Step Swing Challenge (MT5) + Binance Mirror System
=================================================================
April 2026 — €89 fee, AUD/USD 0.717

Key formulas
────────────
1. MT5 lot-size (risk-based, strict 1:1 leverage cap):
       dollar_risk       = account_equity × risk_pct
       sl_distance       = atr × atr_sl_mult
       tick_risk_per_lot = sl_distance × contract_size
       raw_lots          = dollar_risk / tick_risk_per_lot

       # Hard 1:1 notional cap — notional MUST NOT exceed account equity
       max_lots_by_leverage = floor_to_step(account_equity / (contract_size × price))
       lots = clamp(floor_to_step(raw_lots), min_lot, min(max_lot, max_lots_by_leverage))

2. Binance notional (€89 fee, AUD/USD 0.717):
       target_gain_aud  = 146.00 AUD   (€89 / 0.61 AUD/EUR)
       target_gain_usd  = 146.00 / 0.717              ≈ $203.63 USD
       gross_target_usd = 203.63 / (1 − 0.10)         ≈ $226.25 USD
       hedge_ratio      = 226.25 / 1,000               ≈  0.2263 (~22.6% notional)
       binance_notional = mt5_notional_usd × hedge_ratio

3. Binance quantity + stealth variance:
       qty = (binance_notional × variance_factor) / current_price
       variance_factor ∈ [1.01, 1.03]  — fresh random on every order
"""

from __future__ import annotations

import math
import random
import logging
from dataclasses import dataclass, field
from typing import Optional

from config import (
    FTMO,
    MIRROR,
    STRATEGY,
    MT5_CONTRACT_SIZE,
    MT5_MIN_LOT,
    MT5_MAX_LOT,
    MT5_LOT_STEP,
    MT5_LEVERAGE,
    SYMBOL_MAP,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# RESULT DATA CLASSES
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class MT5SizingResult:
    symbol:       str
    lots:         float
    notional_usd: float   # lots × contract_size × price  (≤ account_equity guaranteed)
    sl_price:     float
    tp_price:     float
    sl_distance:  float
    tp_distance:  float
    atr:          float
    risk_usd:     float
    notes:        list[str] = field(default_factory=list)


@dataclass
class BinanceSizingResult:
    symbol:          str
    side:            str       # "BUY" or "SELL" — inverse of MT5 direction
    quantity:        float
    notional_usdt:   float
    variance_factor: float
    raw_notional:    float
    notes:           list[str] = field(default_factory=list)


@dataclass
class HedgeParameters:
    audusd_rate:      float
    target_gain_usd:  float   # target_gain_aud / audusd_rate
    gross_target_usd: float   # target_gain_usd / (1 - slippage_buffer)
    hedge_ratio:      float   # gross_target_usd / mt5_trigger_drawdown_usd
    slippage_buffer:  float = MIRROR.slippage_buffer_pct


# ─────────────────────────────────────────────────────────────────────────────
# HEDGE RATIO CALCULATOR
# ─────────────────────────────────────────────────────────────────────────────

class HedgeRatioCalculator:
    """
    Derives the hedge_ratio scalar for the $10,000 account / €89 fee target.

    April 2026 derivation
    ─────────────────────
    Fee: €89 EUR
    AUD/EUR ≈ 0.61  →  €89 / 0.61 = $145.90 ≈ $146.00 AUD  (target_gain_aud)

    Step 1 — Convert to USD at spot 0.717:
        target_gain_usd  = $146.00 / 0.717  ≈  $203.63 USD

    Step 2 — Gross up for 10% slippage/fees:
        gross_target_usd = $203.63 / 0.90   ≈  $226.25 USD

    Step 3 — Derive hedge_ratio:
        hedge_ratio = $226.25 / $1,000      ≈   0.2263  (~22.6% notional)

    Interpretation: for every $1 of MT5 notional opened, the Binance mirror
    holds $0.2263 of inverse notional.  If MT5 loses the full $1,000 drawdown,
    the inverse position gains ~$226 gross → ~$204 net → ~$146 AUD recovered.
    """

    def __init__(self, audusd_rate: Optional[float] = None):
        self.audusd_rate = audusd_rate or MIRROR.audusd_fallback
        self._params: Optional[HedgeParameters] = None

    def compute(self) -> HedgeParameters:
        rate             = self.audusd_rate
        target_gain_usd  = MIRROR.target_gain_aud / rate
        gross_target_usd = target_gain_usd / (1.0 - MIRROR.slippage_buffer_pct)
        hedge_ratio      = gross_target_usd / MIRROR.mt5_trigger_drawdown_usd

        params = HedgeParameters(
            audusd_rate      = rate,
            target_gain_usd  = round(target_gain_usd,  4),
            gross_target_usd = round(gross_target_usd, 4),
            hedge_ratio      = round(hedge_ratio,       6),
            slippage_buffer  = MIRROR.slippage_buffer_pct,
        )
        logger.info(
            "HedgeRatioCalculator | AUD/USD=%.4f | "
            "target_aud=$%.2f | target_usd=$%.4f | "
            "gross_usd=$%.4f (+10%% buffer) | "
            "hedge_ratio=%.6f (~%.2f%% notional coverage)",
            rate,
            MIRROR.target_gain_aud, params.target_gain_usd,
            params.gross_target_usd,
            params.hedge_ratio, params.hedge_ratio * 100,
        )
        self._params = params
        return params

    @property
    def params(self) -> HedgeParameters:
        if self._params is None:
            return self.compute()
        return self._params

    def refresh_rate(self, new_audusd: float) -> HedgeParameters:
        """Re-derive ratio when a live FX feed provides an updated AUD/USD rate."""
        self.audusd_rate = new_audusd
        self._params     = None
        return self.compute()


# ─────────────────────────────────────────────────────────────────────────────
# MT5 POSITION SIZER  (strict 1:1 leverage cap)
# ─────────────────────────────────────────────────────────────────────────────

class MT5PositionSizer:
    """
    ATR-based lot sizing with a STRICT 1:1 leverage notional cap.

    The 1:1 cap means:
        lots × contract_size × entry_price  ≤  account_equity

    Implementation detail
    ─────────────────────
    The cap is applied as a floor-rounded lot count so the final notional
    is always a clean multiple of lot_step and provably ≤ account_equity.
    This prevents any floating-point drift that could push the notional
    fractionally over equity and cause an MT5 margin rejection.

    Two-position scenario
    ─────────────────────
    With max_open_positions=2, the worst case is two concurrent positions
    each consuming up to 100% of equity notional.  In practice the 1%
    risk-based sizing keeps individual notionals well below the cap:
      BTC @$65K, ATR=1,200, 1% risk=$100 → 0.05 lots = $3,250 notional
    So dual positions total ~$6,500 — 65% of the $10K account, leaving
    comfortable margin headroom.
    """

    def calculate(
        self,
        symbol:         str,
        entry_price:    float,
        atr:            float,
        direction:      str,       # "long" | "short"
        account_equity: float,
        risk_pct:       Optional[float] = None,
    ) -> MT5SizingResult:

        if symbol not in MT5_CONTRACT_SIZE:
            raise ValueError(f"Unknown MT5 symbol: {symbol}")
        if atr <= 0:
            raise ValueError(f"ATR must be > 0, got {atr}")
        if entry_price <= 0:
            raise ValueError(f"entry_price must be > 0, got {entry_price}")

        rp            = risk_pct if risk_pct is not None else STRATEGY.risk_per_trade_pct
        contract_size = MT5_CONTRACT_SIZE[symbol]
        step          = MT5_LOT_STEP[symbol]

        # ── Risk-based raw lots ───────────────────────────────────────────────
        sl_distance       = atr * STRATEGY.atr_sl_mult
        tp_distance       = atr * STRATEGY.atr_tp_mult
        dollar_risk       = account_equity * rp
        tick_risk_per_lot = sl_distance * contract_size

        if tick_risk_per_lot == 0:
            raise ZeroDivisionError(
                f"tick_risk_per_lot is zero for {symbol} "
                f"— check ATR ({atr}) and contract_size ({contract_size})"
            )

        raw_lots = dollar_risk / tick_risk_per_lot

        # ── Strict 1:1 leverage cap ───────────────────────────────────────────
        # Floor to lot_step so that lots × contract_size × price ≤ account_equity
        # without any floating-point overshoot.
        max_notional_lots = account_equity / (contract_size * entry_price * MT5_LEVERAGE)
        max_lots_leverage = self._round_to_step(max_notional_lots, step)
        # Guard: if floor rounds to zero, allow minimum lot (broker will reject
        # if truly underfunded, but we shouldn't silently zero out the position)
        if max_lots_leverage <= 0:
            max_lots_leverage = MT5_MIN_LOT[symbol]

        effective_max = min(MT5_MAX_LOT[symbol], max_lots_leverage)
        lots          = self._round_to_step(raw_lots, step)
        lots          = self._clamp(lots, MT5_MIN_LOT[symbol], effective_max)

        # ── Verify the notional cap is not breached ───────────────────────────
        notional_usd = lots * contract_size * entry_price
        assert notional_usd <= account_equity * 1.001, (
            f"BUG: notional ${notional_usd:.2f} exceeds equity ${account_equity:.2f} "
            f"for {symbol} — review lot-step rounding"
        )

        # ── SL / TP levels ────────────────────────────────────────────────────
        if direction == "long":
            sl_price = entry_price - sl_distance
            tp_price = entry_price + tp_distance
        else:
            sl_price = entry_price + sl_distance
            tp_price = entry_price - tp_distance

        actual_risk = lots * tick_risk_per_lot
        notes: list[str] = []
        if raw_lots > effective_max:
            notes.append(
                f"1:1 leverage cap applied: raw={raw_lots:.4f} lots → {lots:.2f} lots "
                f"(notional=${notional_usd:,.2f} ≤ equity=${account_equity:,.2f})"
            )

        result = MT5SizingResult(
            symbol       = symbol,
            lots         = lots,
            notional_usd = round(notional_usd, 2),
            sl_price     = round(sl_price,     8),
            tp_price     = round(tp_price,     8),
            sl_distance  = round(sl_distance,  8),
            tp_distance  = round(tp_distance,  8),
            atr          = round(atr,          8),
            risk_usd     = round(actual_risk,  2),
            notes        = notes,
        )
        logger.info(
            "MT5Sizer | %s | dir=%s | entry=%.4f | lots=%.2f | "
            "notional=$%.2f (cap=$%.2f) | risk=$%.2f | SL=%.4f | TP=%.4f%s",
            symbol, direction, entry_price,
            lots, notional_usd, account_equity,
            actual_risk, sl_price, tp_price,
            f" | CAP: {notes[0]}" if notes else "",
        )
        return result

    @staticmethod
    def _round_to_step(value: float, step: float) -> float:
        """Floor-round value to the nearest lot step."""
        if step <= 0:
            return value
        precision = max(0, round(-math.log10(step)))
        return round(math.floor(round(value / step, precision + 6)) * step, precision)

    @staticmethod
    def _clamp(value: float, lo: float, hi: float) -> float:
        return max(lo, min(hi, value))


# ─────────────────────────────────────────────────────────────────────────────
# BINANCE MIRROR SIZER
# ─────────────────────────────────────────────────────────────────────────────

class BinanceMirrorSizer:
    """
    Converts an MT5SizingResult into an inverse Binance Futures order.

    Direction inversion:
        MT5 LONG  → Binance SHORT (SELL)
        MT5 SHORT → Binance LONG  (BUY)

    Stealth variance:
        Every order size is randomised by +1% to +3% so the Binance account
        never mirrors the MT5 account with identical notional — reducing the
        risk of platform latency-flag detection.
    """

    # Conservative step sizes; override at runtime from Binance exchangeInfo.
    QTY_STEP_SIZE: dict[str, float] = {
        "BTCUSDT":  0.00001,
        "ETHUSDT":  0.0001,
        "XRPUSDT":  0.1,
        "LINKUSDT": 0.01,
        "ADAUSDT":  0.1,
    }

    def __init__(self, hedge_calculator: HedgeRatioCalculator):
        self.hedge_calc = hedge_calculator

    def calculate(
        self,
        mt5_result:        MT5SizingResult,
        mt5_direction:     str,
        binance_price:     float,
        qty_step_override: Optional[float] = None,
    ) -> BinanceSizingResult:

        binance_symbol = SYMBOL_MAP.get(mt5_result.symbol)
        if binance_symbol is None:
            raise ValueError(f"No Binance mapping for MT5 symbol: {mt5_result.symbol}")
        if binance_price <= 0:
            raise ValueError(f"binance_price must be > 0, got {binance_price}")

        mirror_side  = "SELL" if mt5_direction == "long" else "BUY"
        params       = self.hedge_calc.params
        raw_notional = mt5_result.notional_usd * params.hedge_ratio

        # Apply stealth variance
        variance_factor = self._sample_variance()
        notional_varied = raw_notional * variance_factor

        step = qty_step_override or self.QTY_STEP_SIZE.get(binance_symbol, 0.001)
        qty  = self._round_to_step(notional_varied / binance_price, step)
        effective_notional = qty * binance_price

        notes: list[str] = []
        if effective_notional < 10.0:
            notes.append(
                f"Notional ${effective_notional:.2f} may be below Binance $10 minimum. "
                f"Consider raising risk_per_trade_pct."
            )

        result = BinanceSizingResult(
            symbol          = binance_symbol,
            side            = mirror_side,
            quantity        = qty,
            notional_usdt   = round(effective_notional, 4),
            variance_factor = round(variance_factor, 6),
            raw_notional    = round(raw_notional, 4),
            notes           = notes,
        )
        logger.info(
            "BinanceSizer | %s | side=%s | qty=%.6f | notional=$%.4f | "
            "variance=%.4fx | hedge_ratio=%.6f",
            binance_symbol, mirror_side, qty,
            effective_notional, variance_factor, params.hedge_ratio,
        )
        return result

    @staticmethod
    def _round_to_step(value: float, step: float) -> float:
        if step <= 0:
            return value
        precision = max(0, round(-math.log10(step)))
        return round(math.floor(round(value / step, precision + 6)) * step, precision)

    @staticmethod
    def _sample_variance() -> float:
        lo = 1.0 + MIRROR.variance_min_pct
        hi = 1.0 + MIRROR.variance_max_pct
        return random.uniform(lo, hi)


# ─────────────────────────────────────────────────────────────────────────────
# DAILY LOSS GUARD  ($400 circuit breaker)
# ─────────────────────────────────────────────────────────────────────────────

class DailyLossGuard:
    """
    Monitors intra-day drawdown against the $400 internal circuit breaker.
    FTMO's hard daily limit is $500; stopping at $400 preserves a $100 buffer.
    Resets at CET midnight to align with FTMO's daily loss window.
    """

    class CircuitBreakerTriggered(Exception):
        """Raised when daily loss reaches or exceeds $400."""

    def __init__(self):
        self._daily_loss_usd: float = 0.0
        self._threshold:      float = FTMO.daily_loss_circuit_breaker

    def update(self, current_equity: float, session_open_equity: float) -> None:
        """Call on every heartbeat with live equity."""
        self._daily_loss_usd = max(0.0, session_open_equity - current_equity)
        self._check()

    def add_realised_loss(self, loss_usd: float) -> None:
        """Call immediately when a position closes at a loss."""
        self._daily_loss_usd += abs(loss_usd)
        self._check()

    @property
    def current_loss(self) -> float:
        return self._daily_loss_usd

    @property
    def remaining_budget(self) -> float:
        return max(0.0, self._threshold - self._daily_loss_usd)

    @property
    def is_tripped(self) -> bool:
        return self._daily_loss_usd >= self._threshold

    def reset(self) -> None:
        logger.info("DailyLossGuard | Reset | prev_loss=%.2f", self._daily_loss_usd)
        self._daily_loss_usd = 0.0

    def _check(self) -> None:
        if self.is_tripped:
            logger.critical(
                "CIRCUIT BREAKER TRIGGERED | daily_loss=%.2f >= threshold=%.2f | "
                "FTMO hard limit=$%.2f | Halting new orders.",
                self._daily_loss_usd, self._threshold, FTMO.current_max_daily_loss,
            )
            raise DailyLossGuard.CircuitBreakerTriggered(
                f"Daily loss ${self._daily_loss_usd:.2f} hit ${self._threshold:.2f} "
                f"circuit breaker (FTMO limit ${FTMO.current_max_daily_loss:.2f})."
            )
        elif self._daily_loss_usd >= self._threshold * 0.80:
            logger.warning(
                "DailyLossGuard | 80%% of circuit breaker used | "
                "daily_loss=%.2f | remaining=%.2f",
                self._daily_loss_usd, self.remaining_budget,
            )


# ─────────────────────────────────────────────────────────────────────────────
# FILLER TRADE CHECKER
# ─────────────────────────────────────────────────────────────────────────────

class FillerTradeChecker:
    """
    Enforces the FTMO 4-day minimum trading-day requirement.

    Gate conditions (ALL must be true to return needs_filler=True):
      1. Profit target has been reached  (cumulative_pnl ≥ current_profit_target)
      2. Trading day count is below minimum  (phase_days < 4)
      3. No trade has been placed today yet  (not already_traded_today)
      4. Current CET hour is ≥ filler_hour_cet (default 10:00 CET)

    The time-of-day gate (condition 4) is new vs the previous version.
    It ensures filler trades execute at a predictable, liquid time of day
    (10:00 CET) rather than triggering on the first heartbeat after midnight.
    main.py checks the hour before calling needs_filler, so this class
    remains a pure condition evaluator — the hour check is an additional
    filter, not a sleep or delay.

    Filler trade behaviour:
      • Always 0.01 lots on BTCUSD (FTMO.filler_lot_size)
      • Direction follows current EMA alignment (no crossover required)
      • Full ATR-based SL and TP are set (FTMO requires all trades to have stops)
      • Position is closed immediately after fill to lock in the day-count
        with minimal P&L impact (see main.py → _execute_filler_open_and_close)
      • No Binance mirror is placed for filler trades
    """

    def needs_filler(
        self,
        total_pnl_usd:        float,
        trading_days_count:   int,
        already_traded_today: bool,
    ) -> bool:
        """
        Returns True if a filler trade should be placed.
        The caller (main.py) is responsible for the time-of-day gate.
        """
        target_hit = total_pnl_usd >= FTMO.current_profit_target
        days_short  = trading_days_count < FTMO.current_min_trading_days

        if target_hit and days_short and not already_traded_today:
            logger.info(
                "FillerTradeChecker | FILLER REQUIRED | "
                "pnl=%.2f (target=%.2f) | days=%d/%d",
                total_pnl_usd, FTMO.current_profit_target,
                trading_days_count, FTMO.current_min_trading_days,
            )
            return True
        return False

    def filler_sizing(
        self,
        entry_price: float,
        atr:         float,
        direction:   str = "long",
    ) -> MT5SizingResult:
        """
        Build the MT5SizingResult for the filler trade.
        Fixed at 0.01 lots; uses ATR-based SL/TP for rule compliance.
        """
        sl_distance   = atr * STRATEGY.atr_sl_mult
        tp_distance   = atr * STRATEGY.atr_tp_mult
        contract_size = MT5_CONTRACT_SIZE[FTMO.filler_symbol]

        if direction == "long":
            sl_price = entry_price - sl_distance
            tp_price = entry_price + tp_distance
        else:
            sl_price = entry_price + sl_distance
            tp_price = entry_price - tp_distance

        risk_usd = FTMO.filler_lot_size * sl_distance * contract_size
        notional  = FTMO.filler_lot_size * contract_size * entry_price

        logger.info(
            "FillerTrade sizing | %s | lots=%.2f | entry=%.4f | "
            "SL=%.4f | TP=%.4f | risk=$%.2f | notional=$%.2f",
            FTMO.filler_symbol, FTMO.filler_lot_size,
            entry_price, sl_price, tp_price, risk_usd, notional,
        )
        return MT5SizingResult(
            symbol       = FTMO.filler_symbol,
            lots         = FTMO.filler_lot_size,
            notional_usd = round(notional,    2),
            sl_price     = round(sl_price,    2),
            tp_price     = round(tp_price,    2),
            sl_distance  = round(sl_distance, 2),
            tp_distance  = round(tp_distance, 2),
            atr          = round(atr,         2),
            risk_usd     = round(risk_usd,    2),
            notes        = ["FILLER_TRADE — day-count compliance; close immediately"],
        )


# ─────────────────────────────────────────────────────────────────────────────
# CONVENIENCE FACTORY
# ─────────────────────────────────────────────────────────────────────────────

def build_risk_engine(
    audusd_rate: Optional[float] = None,
) -> tuple[MT5PositionSizer, BinanceMirrorSizer, HedgeRatioCalculator,
           DailyLossGuard, FillerTradeChecker]:
    """
    Instantiate and return all risk-engine components in one call.

    Usage (main.py startup):
        mt5_sizer, bn_sizer, hedge_calc, daily_guard, filler = build_risk_engine(
            audusd_rate=0.717
        )
    """
    hedge_calc    = HedgeRatioCalculator(audusd_rate=audusd_rate)
    hedge_calc.compute()
    mt5_sizer     = MT5PositionSizer()
    binance_sizer = BinanceMirrorSizer(hedge_calculator=hedge_calc)
    daily_guard   = DailyLossGuard()
    filler        = FillerTradeChecker()
    return mt5_sizer, binance_sizer, hedge_calc, daily_guard, filler


# ─────────────────────────────────────────────────────────────────────────────
# SELF-TEST  (python risk_engine.py)
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import logging as _log
    _log.basicConfig(level=_log.INFO, format="%(levelname)s | %(message)s")

    print("\n" + "=" * 72)
    print("RISK ENGINE SELF-TEST")
    print("  Account : $10,000 USD")
    print("  Fee     : €89  →  $146.00 AUD  (AUD/EUR 0.61)")
    print("  AUD/USD : 0.717  (April 2026 spot)")
    print("=" * 72)

    # ── 1. Hedge ratio ────────────────────────────────────────────────────────
    hc = HedgeRatioCalculator(audusd_rate=0.717)
    p  = hc.compute()
    print(f"\n[HedgeRatioCalculator]")
    print(f"  fee_aud          : €89 / 0.61 = $146.00 AUD")
    print(f"  AUD/USD          : {p.audusd_rate}")
    print(f"  target_gain_usd  : ${p.target_gain_usd:.4f} USD  ($146.00 / 0.717)")
    print(f"  gross_target_usd : ${p.gross_target_usd:.4f} USD  (+10% slippage)")
    print(f"  hedge_ratio      : {p.hedge_ratio:.6f}  ({p.hedge_ratio*100:.2f}% notional)")
    print(f"  trigger          : ${MIRROR.mt5_trigger_drawdown_usd:.0f} USD max drawdown")

    # ── 2. MT5 sizing — BTC at $65K, ATR = 1,200, 1:1 leverage ──────────────
    sizer = MT5PositionSizer()
    r1    = sizer.calculate("BTCUSD", 65_000.0, 1_200.0, "long", 10_000.0)
    print(f"\n[MT5PositionSizer — BTCUSD long @ $65,000]")
    print(f"  lots         : {r1.lots}")
    print(f"  notional     : ${r1.notional_usd:,.2f}  (cap=$10,000.00 — {'✓ OK' if r1.notional_usd <= 10_000 else '✗ BREACH'})")
    print(f"  risk_usd     : ${r1.risk_usd:.2f}  ({r1.risk_usd/10000*100:.2f}% of equity)")
    print(f"  SL           : {r1.sl_price:,.2f}  (−{r1.sl_distance:,.2f})")
    print(f"  TP           : {r1.tp_price:,.2f}  (+{r1.tp_distance:,.2f})")
    if r1.notes:
        print(f"  NOTE         : {r1.notes[0]}")

    # Edge case: ATR extremely low — leverage cap dominates
    r1b = sizer.calculate("BTCUSD", 65_000.0, 200.0, "long", 10_000.0)
    print(f"\n[MT5PositionSizer — low-ATR edge case (ATR=200)]")
    print(f"  lots         : {r1b.lots}  (leverage cap dominates over risk sizing)")
    print(f"  notional     : ${r1b.notional_usd:,.2f}  ≤ $10,000 {'✓' if r1b.notional_usd <= 10_000 else '✗'}")

    # ── 3. Binance mirror ─────────────────────────────────────────────────────
    bn = BinanceMirrorSizer(hedge_calculator=hc)
    r2 = bn.calculate(r1, "long", 64_900.0)
    print(f"\n[BinanceMirrorSizer — BTCUSDT SELL (inverse of long)]")
    print(f"  qty              : {r2.quantity:.5f} BTC")
    print(f"  notional_usdt    : ${r2.notional_usdt:.4f}")
    print(f"  variance_factor  : {r2.variance_factor:.6f}  (stealth +1–3%)")
    print(f"  raw_notional     : ${r2.raw_notional:.4f}  (pre-variance)")

    # ── 4. Filler trade ───────────────────────────────────────────────────────
    fc = FillerTradeChecker()
    print(f"\n[FillerTradeChecker — gate conditions]")
    cases = [
        (1_050.0, 2, False, True,  "target hit, 2/4 days, not yet traded"),
        (1_050.0, 2, True,  False, "target hit, 2/4 days, already traded today"),
        (  500.0, 2, False, False, "target NOT hit"),
        (1_050.0, 4, False, False, "4 days already done"),
    ]
    for pnl, days, traded, expected, label in cases:
        result = fc.needs_filler(pnl, days, traded)
        status = "✓" if result == expected else "✗ WRONG"
        print(f"  {status}  {label}  → needs_filler={result}")

    fs = fc.filler_sizing(65_000.0, 1_200.0, "long")
    print(f"\n  Filler sizing: lots={fs.lots} | risk=${fs.risk_usd:.2f} | "
          f"SL={fs.sl_price:.2f} | TP={fs.tp_price:.2f}")

    # ── 5. DailyLossGuard at $400 ─────────────────────────────────────────────
    g = DailyLossGuard()
    g.update(9_700.0, 10_000.0)   # $300 loss — ok
    print(f"\n[DailyLossGuard — $400 circuit breaker]")
    print(f"  $300 loss: tripped={g.is_tripped} | remaining=${g.remaining_budget:.2f}")
    try:
        g.update(9_580.0, 10_000.0)   # $420 loss — trips
    except DailyLossGuard.CircuitBreakerTriggered as exc:
        print(f"  $420 loss: circuit breaker correctly fired ✓")
        print(f"  Message: {exc}")

    print("\n" + "=" * 72)
    print("Self-test complete.")
    print("=" * 72 + "\n")
