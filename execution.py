"""
execution.py — Platform Execution Layer
FTMO $10,000 2-Step Swing Challenge (MT5) + Binance Mirror System
=================================================================

Classes
───────
  MT5Executor          — async wrapper around MetaTrader5 library calls
  BinanceExecutor      — async wrapper around python-binance Futures calls
  MirrorOrchestrator   — fires inverse Binance order after 10–60 s random delay
  WeekendGuard         — neutralises Binance if MT5 goes offline / weekend

All MT5 and Binance calls are dispatched via run_in_executor so they never
block the asyncio event loop in main.py.

pip install MetaTrader5 python-binance
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from binance.client import Client as BinanceClient

# ── Third-party (graceful stub if missing in CI) ──────────────────────────────
try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None                          # type: ignore[assignment]
    MT5_AVAILABLE = False

try:
    from binance.client import Client as BinanceClient
    from binance.exceptions import BinanceAPIException, BinanceRequestException
    BINANCE_AVAILABLE = True
except ImportError:
    BinanceAPIException    = Exception  # type: ignore[assignment]
    BinanceRequestException = Exception # type: ignore[assignment]
    BINANCE_AVAILABLE = False

from config import (
    MT5 as MT5_CFG,
    BINANCE as BINANCE_CFG,
    MIRROR,
    SYMBOL_MAP,
    WEEKEND_NEUTRALISE_GRACE_SECONDS,
    MAINTENANCE_WEEKDAYS,
    PRAGUE_TZ,
)
from risk_engine import MT5SizingResult, BinanceSizingResult

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# RESULT DATA CLASSES
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class MT5OrderResult:
    success:    bool
    ticket:     Optional[int]      = None
    symbol:     str                = ""
    lots:       float              = 0.0
    open_price: float              = 0.0
    sl:         float              = 0.0
    tp:         float              = 0.0
    direction:  str                = ""
    comment:    str                = ""
    error_code: Optional[int]      = None
    error_msg:  str                = ""
    timestamp:  datetime           = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class BinanceOrderResult:
    success:   bool
    order_id:  Optional[str]       = None
    symbol:    str                 = ""
    side:      str                 = ""
    quantity:  float               = 0.0
    avg_price: float               = 0.0
    notional:  float               = 0.0
    delay_s:   float               = 0.0
    error_msg: str                 = ""
    timestamp: datetime            = field(default_factory=lambda: datetime.now(timezone.utc))


# ─────────────────────────────────────────────────────────────────────────────
# MT5 EXECUTOR
# ─────────────────────────────────────────────────────────────────────────────

class MT5Executor:
    """Async wrapper around the MetaTrader5 blocking library."""

    def __init__(self):
        self._connected: bool = False

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def connect(self) -> bool:
        if not MT5_AVAILABLE:
            logger.error("MT5Executor | MetaTrader5 package not installed")
            return False
        loop   = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, self._blocking_connect)
        self._connected = result
        return result

    def _blocking_connect(self) -> bool:
        if not mt5.initialize(
            login    = MT5_CFG.login,
            password = MT5_CFG.password,
            server   = MT5_CFG.server,
            timeout  = MT5_CFG.timeout,
        ):
            err = mt5.last_error()
            logger.error("MT5 init failed | code=%s | msg=%s", err[0], err[1])
            return False
        info = mt5.account_info()
        logger.info(
            "MT5 connected | login=%d | server=%s | balance=%.2f | equity=%.2f",
            info.login, info.server, info.balance, info.equity,
        )
        return True

    async def disconnect(self) -> None:
        if MT5_AVAILABLE and self._connected:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, mt5.shutdown)
            self._connected = False
            logger.info("MT5 disconnected")

    async def is_connected(self) -> bool:
        if not MT5_AVAILABLE or not self._connected:
            return False
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: mt5.account_info() is not None)

    # ── Account ───────────────────────────────────────────────────────────────

    async def get_equity(self) -> float:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, lambda: float(mt5.account_info().equity)
        )

    async def get_balance(self) -> float:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, lambda: float(mt5.account_info().balance)
        )

    # ── Market data ───────────────────────────────────────────────────────────

    async def get_current_price(self, symbol: str) -> tuple[float, float]:
        """Returns (bid, ask)."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._blocking_price, symbol)

    def _blocking_price(self, symbol: str) -> tuple[float, float]:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"No tick data for {symbol}")
        return tick.bid, tick.ask

    # ── Order placement ───────────────────────────────────────────────────────

    async def place_market_order(
        self,
        sizing:    MT5SizingResult,
        direction: str,
        comment:   str = "FTMO10K_EMA",
    ) -> MT5OrderResult:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, self._blocking_place_order, sizing, direction, comment
        )

    def _blocking_place_order(
        self,
        sizing:    MT5SizingResult,
        direction: str,
        comment:   str,
    ) -> MT5OrderResult:
        symbol = sizing.symbol

        if not mt5.symbol_select(symbol, True):
            err = mt5.last_error()
            return MT5OrderResult(
                success=False, symbol=symbol,
                error_code=err[0], error_msg=f"symbol_select failed: {err[1]}",
            )

        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return MT5OrderResult(success=False, symbol=symbol,
                                  error_msg="No tick data at order time")

        order_type = mt5.ORDER_TYPE_BUY  if direction == "long" else mt5.ORDER_TYPE_SELL
        price      = tick.ask            if direction == "long" else tick.bid

        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       symbol,
            "volume":       sizing.lots,
            "type":         order_type,
            "price":        price,
            "sl":           sizing.sl_price,
            "tp":           sizing.tp_price,
            "deviation":    20,
            "magic":        20260101,
            "comment":      comment[:31],
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)

        if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
            ec  = result.retcode  if result else -1
            msg = result.comment  if result else "order_send returned None"
            logger.error(
                "MT5 order FAILED | %s | dir=%s | lots=%.2f | retcode=%d | %s",
                symbol, direction, sizing.lots, ec, msg,
            )
            return MT5OrderResult(
                success=False, symbol=symbol, lots=sizing.lots,
                direction=direction, error_code=ec, error_msg=msg,
            )

        logger.info(
            "MT5 order FILLED | %s | dir=%s | ticket=%d | lots=%.2f | "
            "price=%.5f | SL=%.5f | TP=%.5f",
            symbol, direction, result.order, sizing.lots,
            result.price, sizing.sl_price, sizing.tp_price,
        )
        return MT5OrderResult(
            success=True, ticket=result.order, symbol=symbol,
            lots=sizing.lots, open_price=result.price,
            sl=sizing.sl_price, tp=sizing.tp_price,
            direction=direction, comment=comment,
        )

    # ── Positions ─────────────────────────────────────────────────────────────

    async def get_open_positions(self, symbol: Optional[str] = None) -> list[dict]:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._blocking_positions, symbol)

    def _blocking_positions(self, symbol: Optional[str]) -> list[dict]:
        pos = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
        return [p._asdict() for p in pos] if pos else []

    async def count_open_positions(self) -> int:
        return len(await self.get_open_positions())

    async def close_position_by_ticket(self, ticket: int) -> bool:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._blocking_close_ticket, ticket)

    def _blocking_close_ticket(self, ticket: int) -> bool:
        pos = mt5.positions_get(ticket=ticket)
        if not pos:
            logger.warning("MT5 close: ticket %d not found", ticket)
            return False
        p          = pos[0]
        close_type = mt5.ORDER_TYPE_SELL if p.type == mt5.ORDER_TYPE_BUY \
                     else mt5.ORDER_TYPE_BUY
        tick       = mt5.symbol_info_tick(p.symbol)
        price      = tick.bid if close_type == mt5.ORDER_TYPE_SELL else tick.ask
        request    = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       p.symbol,
            "volume":       p.volume,
            "type":         close_type,
            "position":     ticket,
            "price":        price,
            "deviation":    20,
            "magic":        20260101,
            "comment":      "CLOSE",
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        ok     = result is not None and result.retcode == mt5.TRADE_RETCODE_DONE
        if ok:
            logger.info("MT5 closed ticket=%d | price=%.5f", ticket, result.price)
        else:
            code = result.retcode if result else -1
            msg  = result.comment if result else "None"
            logger.error("MT5 close FAILED | ticket=%d | retcode=%d | %s", ticket, code, msg)
        return ok


# ─────────────────────────────────────────────────────────────────────────────
# BINANCE EXECUTOR
# ─────────────────────────────────────────────────────────────────────────────

class BinanceExecutor:
    """Async wrapper around python-binance USDT-M Futures."""

    def __init__(self):
        self._client: Optional[BinanceClient] = None

    def connect(self) -> None:
        if not BINANCE_AVAILABLE:
            logger.error("BinanceExecutor | python-binance not installed")
            return
        self._client = BinanceClient(
            api_key    = BINANCE_CFG.api_key,
            api_secret = BINANCE_CFG.api_secret,
            testnet    = BINANCE_CFG.testnet,
        )
        try:
            acct    = self._client.futures_account()
            balance = float(acct.get("totalWalletBalance", 0))
            logger.info(
                "Binance Futures connected | testnet=%s | walletBalance=%.4f USDT",
                BINANCE_CFG.testnet, balance,
            )
        except (BinanceAPIException, BinanceRequestException) as exc:
            logger.error("Binance ping failed | %s", exc)

    # ── Account ───────────────────────────────────────────────────────────────

    async def get_usdt_balance(self) -> float:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, lambda: float(self._client.futures_account().get("availableBalance", 0))
        )

    async def get_open_positions(self, symbol: Optional[str] = None) -> list[dict]:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._blocking_positions, symbol)

    def _blocking_positions(self, symbol: Optional[str]) -> list[dict]:
        positions = (self._client.futures_position_information(symbol=symbol)
                     if symbol else self._client.futures_position_information())
        return [p for p in positions if float(p.get("positionAmt", 0)) != 0.0]

    # ── Orders ────────────────────────────────────────────────────────────────

    async def place_market_order(self, sizing: BinanceSizingResult) -> BinanceOrderResult:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._blocking_place_order, sizing)

    def _blocking_place_order(self, sizing: BinanceSizingResult) -> BinanceOrderResult:
        try:
            resp      = self._client.futures_create_order(
                symbol           = sizing.symbol,
                side             = sizing.side,
                type             = "MARKET",
                quantity         = sizing.quantity,
                newOrderRespType = "RESULT",
            )
            avg_price  = float(resp.get("avgPrice", 0))
            filled_qty = float(resp.get("executedQty", sizing.quantity))
            notional   = avg_price * filled_qty
            logger.info(
                "Binance order FILLED | %s | side=%s | qty=%.6f | "
                "avgPrice=%.4f | notional=%.4f USDT | orderId=%s",
                sizing.symbol, sizing.side, filled_qty,
                avg_price, notional, resp.get("orderId"),
            )
            return BinanceOrderResult(
                success=True, order_id=str(resp.get("orderId")),
                symbol=sizing.symbol, side=sizing.side,
                quantity=filled_qty, avg_price=avg_price, notional=notional,
            )
        except (BinanceAPIException, BinanceRequestException) as exc:
            logger.error(
                "Binance order FAILED | %s | side=%s | qty=%.6f | error=%s",
                sizing.symbol, sizing.side, sizing.quantity, exc,
            )
            return BinanceOrderResult(
                success=False, symbol=sizing.symbol,
                side=sizing.side, quantity=sizing.quantity, error_msg=str(exc),
            )

    # ── Position management ───────────────────────────────────────────────────

    async def close_all_positions(self) -> list[BinanceOrderResult]:
        """Flatten every open Futures position — used by WeekendGuard."""
        open_pos = await self.get_open_positions()
        results: list[BinanceOrderResult] = []
        for pos in open_pos:
            symbol = pos["symbol"]
            amt    = float(pos["positionAmt"])
            if amt == 0:
                continue
            close_side = "SELL" if amt > 0 else "BUY"
            fake = BinanceSizingResult(
                symbol=symbol, side=close_side, quantity=abs(amt),
                notional_usdt=0.0, variance_factor=1.0, raw_notional=0.0,
                notes=["emergency_close"],
            )
            results.append(await self.place_market_order(fake))
        return results

    async def close_position_for_symbol(self, symbol: str) -> Optional[BinanceOrderResult]:
        positions = await self.get_open_positions(symbol=symbol)
        if not positions:
            return None
        pos  = positions[0]
        amt  = float(pos["positionAmt"])
        side = "SELL" if amt > 0 else "BUY"
        fake = BinanceSizingResult(
            symbol=symbol, side=side, quantity=abs(amt),
            notional_usdt=0.0, variance_factor=1.0, raw_notional=0.0,
            notes=["close_for_symbol"],
        )
        return await self.place_market_order(fake)


# ─────────────────────────────────────────────────────────────────────────────
# MIRROR ORCHESTRATOR
# ─────────────────────────────────────────────────────────────────────────────

class MirrorOrchestrator:
    """
    Fires an inverse Binance order after a randomised 10–60 s delay.

    The delay + the ±1–3% size variance (from BinanceMirrorSizer) ensure
    the accounts do not appear as synchronised clones to platform
    latency-detection systems.

    Call via asyncio.create_task() — never await directly in main loop.
    """

    def __init__(self, binance_executor: BinanceExecutor):
        self._bn = binance_executor

    async def mirror(
        self,
        mt5_result:     MT5OrderResult,
        mt5_direction:  str,
        binance_sizing: BinanceSizingResult,
    ) -> BinanceOrderResult:
        if not mt5_result.success:
            logger.warning(
                "MirrorOrchestrator | MT5 order failed — skipping mirror | %s",
                mt5_result.symbol,
            )
            return BinanceOrderResult(
                success=False, symbol=binance_sizing.symbol,
                error_msg="MT5 master order did not fill — mirror aborted",
            )

        delay = random.uniform(MIRROR.exec_delay_min_s, MIRROR.exec_delay_max_s)
        logger.info(
            "MirrorOrchestrator | MT5 ticket=%d (%s %s) | "
            "Binance mirror fires in %.1fs",
            mt5_result.ticket or 0, mt5_direction.upper(), mt5_result.symbol, delay,
        )
        await asyncio.sleep(delay)

        logger.info(
            "MirrorOrchestrator | Firing | %s | side=%s | qty=%.6f | variance=%.4fx",
            binance_sizing.symbol, binance_sizing.side,
            binance_sizing.quantity, binance_sizing.variance_factor,
        )
        bn_result         = await self._bn.place_market_order(binance_sizing)
        bn_result.delay_s = delay

        if bn_result.success:
            logger.info(
                "Mirror CONFIRMED | %s | orderId=%s | avgPrice=%.4f | "
                "notional=%.4f USDT | delay=%.1fs",
                bn_result.symbol, bn_result.order_id,
                bn_result.avg_price, bn_result.notional, delay,
            )
        else:
            logger.error(
                "Mirror FAILED | %s | error=%s", bn_result.symbol, bn_result.error_msg
            )
        return bn_result

    async def close_mirror_for_symbol(self, mt5_symbol: str) -> Optional[BinanceOrderResult]:
        """Close the Binance mirror when the MT5 master position closes."""
        bn_symbol = SYMBOL_MAP.get(mt5_symbol)
        if not bn_symbol:
            logger.error("close_mirror_for_symbol | no Binance mapping for %s", mt5_symbol)
            return None
        delay = random.uniform(MIRROR.exec_delay_min_s, MIRROR.exec_delay_max_s)
        logger.info(
            "MirrorOrchestrator | MT5 %s closed → Binance %s closing in %.1fs",
            mt5_symbol, bn_symbol, delay,
        )
        await asyncio.sleep(delay)
        return await self._bn.close_position_for_symbol(bn_symbol)


# ─────────────────────────────────────────────────────────────────────────────
# WEEKEND GUARD
# ─────────────────────────────────────────────────────────────────────────────

class WeekendGuard:
    """
    Monitors MT5 connectivity on Saturday / Sunday (Prague time).
    If MT5 goes offline or it's a weekend, all open Binance mirror
    positions are flattened within the configured grace window.
    """

    def __init__(self, mt5_executor: MT5Executor, binance_executor: BinanceExecutor):
        self._mt5         = mt5_executor
        self._bn          = binance_executor
        self._neutralised = False

    async def check(self) -> bool:
        """
        Call on every heartbeat.
        Returns True  → system is active and safe.
        Returns False → weekend / MT5 offline; Binance neutralised.
        """
        now_prague = datetime.now(PRAGUE_TZ)
        is_weekend = now_prague.isoweekday() in MAINTENANCE_WEEKDAYS

        if is_weekend:
            if not self._neutralised:
                logger.warning(
                    "WeekendGuard | Weekend (%s) — neutralising Binance positions",
                    now_prague.strftime("%A %Y-%m-%d %H:%M CET"),
                )
                await self._neutralise()
            return False

        mt5_alive = await self._mt5.is_connected()
        if not mt5_alive:
            if not self._neutralised:
                logger.critical(
                    "WeekendGuard | MT5 connection LOST on weekday — neutralising Binance"
                )
                await self._neutralise()
            return False

        if self._neutralised:
            logger.info("WeekendGuard | MT5 reconnected — resuming normal operation")
            self._neutralised = False
        return True

    async def _neutralise(self) -> None:
        logger.warning(
            "WeekendGuard | Closing all Binance positions | grace=%ds",
            WEEKEND_NEUTRALISE_GRACE_SECONDS,
        )
        try:
            async with asyncio.timeout(WEEKEND_NEUTRALISE_GRACE_SECONDS):
                results = await self._bn.close_all_positions()
        except TimeoutError:
            logger.error(
                "WeekendGuard | Neutralisation timed out after %ds",
                WEEKEND_NEUTRALISE_GRACE_SECONDS,
            )
            return
        closed = sum(1 for r in results if r.success)
        logger.info("WeekendGuard | Neutralised | closed=%d failed=%d",
                    closed, len(results) - closed)
        self._neutralised = True
