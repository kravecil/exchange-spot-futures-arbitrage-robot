"""Chase Limit Order — лимитный ордер, который "следует" за лучшей ценой стакана.

Идея: вместо маркет-ордера (комиссия тейкера) выставляем лимитный post-only
ордер у лучшей цены (мейкер, комиссия ниже/нулевая/отрицательная). Пока
инструмент двигается и наш ордер перестаёт быть лучшим — переставляем
(cancel + replace) на новую лучшую цену. Если объём не удалось набрать за
отведённое число попыток — по конфигу можно добить остаток маркет-ордером,
чтобы вторая нога арбитража не осталась "голой" (без хеджа).
"""

from __future__ import annotations

import asyncio

from arbitrage_bot.config import ChaseOrderConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import Leg, LegSide, MarketType, Ticker

logger = get_logger("orders.chase")


class ChaseLimitOrderExecutor:
    def __init__(self, gateway: ExchangeGateway, cfg: ChaseOrderConfig) -> None:
        self._gateway = gateway
        self._cfg = cfg

    def _desired_price(self, ticker: Ticker, side: LegSide, tick: float) -> float:
        offset = self._cfg.price_offset_ticks * tick
        if side == LegSide.BUY:
            price = ticker.bid + offset
            return min(price, ticker.ask - tick) if tick > 0 else min(price, ticker.ask)
        price = ticker.ask - offset
        return max(price, ticker.bid + tick) if tick > 0 else max(price, ticker.bid)

    async def execute(
        self,
        symbol: str,
        market: MarketType,
        side: LegSide,
        amount_base: float,
        ref_price: float | None = None,
        reduce_only: bool = False,
    ) -> Leg:
        """Набирает ЗАРАНЕЕ СОГЛАСОВАННЫЙ объём `amount_base` (в базовом активе) chase-серией ордеров.

        Объём передаётся уже согласованным между ногами (см. strategy/sizing.py): нога
        больше никогда не считает «сколько монет влезет в N долларов» сама — именно это
        ранее и расходило спот и фьючерс по количеству, оставляя часть позиции голой.
        ref_price нужен только чтобы показать сумму ноги в логах/статистике.
        """
        ticker = self._gateway.get_last_ticker(symbol, market)
        if ticker is None:
            raise RuntimeError(
                f"Нет данных стакана для {symbol} ({market.value}) — подписка WS ещё не получила снапшот"
            )

        price_ref = ref_price if ref_price and ref_price > 0 else (
            ticker.ask if side == LegSide.BUY else ticker.bid
        )
        total_amount = await self._gateway.floor_amount(symbol, market, amount_base)
        if total_amount <= 0:
            limits = await self._gateway.order_size_limits(symbol, market)
            raise RuntimeError(
                f"{symbol} ({market.value}): объём {amount_base:.8f} меньше шага лота "
                f"{limits.step:g} — нога не может быть выставлена"
            )
        if total_amount < amount_base:
            logger.warning(
                f"[chase] {symbol} ({market.value}): объём {amount_base:.8f} приведён к шагу лота "
                f"→ {total_amount:.8f} (ноги разойдутся, если на втором рынке шаг другой)"
            )
        tick = await self._gateway.tick_size(symbol, market)

        leg = Leg(
            market=market,
            symbol=symbol,
            side=side,
            target_usd=total_amount * price_ref,
            target_amount=total_amount,
        )

        order_id: str | None = None
        current_price: float | None = None
        filled_so_far = 0.0
        weighted_price_sum = 0.0
        fee_total = 0.0

        for attempt in range(1, self._cfg.max_reprice_attempts + 1):
            remaining = await self._round_remaining(symbol, market, total_amount - filled_so_far)
            if remaining <= 0:
                break

            latest = self._gateway.get_last_ticker(symbol, market) or ticker
            desired_price = await self._gateway.price_to_precision(
                symbol, market, self._desired_price(latest, side, tick)
            )

            if order_id is None or desired_price != current_price:
                if order_id is not None:
                    await self._gateway.cancel_order(order_id, symbol, market)
                    filled_so_far, weighted_price_sum, fee_total = await self._absorb_fill(
                        order_id, symbol, market, side, filled_so_far, weighted_price_sum, fee_total
                    )
                    remaining = await self._round_remaining(symbol, market, total_amount - filled_so_far)
                    if remaining <= 0:
                        break

                order_id = await self._gateway.create_limit_order(
                    symbol, market, side, remaining, desired_price, reduce_only=reduce_only
                )
                current_price = desired_price
                logger.debug(
                    f"[chase] {symbol} {side.value} попытка {attempt}/{self._cfg.max_reprice_attempts}: "
                    f"ордер {order_id} @ {desired_price}, объём {remaining:.8f}"
                )

            await asyncio.sleep(self._cfg.reprice_interval_sec)

            filled_so_far, weighted_price_sum, fee_total = await self._absorb_fill(
                order_id, symbol, market, side, filled_so_far, weighted_price_sum, fee_total
            )
            remaining = await self._round_remaining(symbol, market, total_amount - filled_so_far)
            if remaining <= 0:
                break

        remaining = await self._round_remaining(symbol, market, total_amount - filled_so_far)
        if remaining > 0:
            if order_id is not None:
                await self._gateway.cancel_order(order_id, symbol, market)
                filled_so_far, weighted_price_sum, fee_total = await self._absorb_fill(
                    order_id, symbol, market, side, filled_so_far, weighted_price_sum, fee_total
                )
                remaining = await self._round_remaining(symbol, market, total_amount - filled_so_far)

            if remaining > 0 and self._cfg.fallback_to_market:
                logger.warning(
                    f"[chase] {symbol} {side.value}: не набрали объём за "
                    f"{self._cfg.max_reprice_attempts} попыток, добиваем маркет-ордером {remaining:.8f}"
                )
                market_fill = await self._gateway.create_market_order(
                    symbol, market, side, remaining, reduce_only=reduce_only
                )
                weighted_price_sum += market_fill.amount * market_fill.price
                fee_total += market_fill.fee
                filled_so_far += market_fill.amount

        leg.filled_amount = filled_so_far
        leg.avg_price = (weighted_price_sum / filled_so_far) if filled_so_far > 0 else 0.0
        leg.fee_paid_usd = fee_total
        leg.order_id = order_id
        leg.done = filled_so_far > 0
        return leg

    async def _round_remaining(self, symbol: str, market: MarketType, remaining: float) -> float:
        """Округляет остаток объёма до шага лота инструмента.

        Из-за накопления погрешности float при суммировании частичных исполнений
        может остаться микроскопическая "пыль" (меньше минимального шага биржи) —
        такую пыль нельзя выставить отдельным ордером, поэтому она округляется до 0
        и нога считается полностью набранной.
        """
        if remaining <= 0:
            return 0.0
        rounded = await self._gateway.amount_to_precision(symbol, market, remaining)
        return rounded if rounded > 0 else 0.0


    async def _absorb_fill(
        self,
        order_id: str,
        symbol: str,
        market: MarketType,
        side: LegSide,
        filled_so_far: float,
        weighted_price_sum: float,
        fee_total: float,
    ) -> tuple[float, float, float]:
        """Подтягивает актуальный статус ордера и учитывает новый (дельта) объём исполнения."""
        fill = await self._gateway.fetch_order_status(order_id, symbol, market, side)
        new_amount = fill.amount - filled_so_far
        if new_amount > 0:
            weighted_price_sum += new_amount * fill.price
            fee_total += fill.fee
            filled_so_far = fill.amount
        return filled_so_far, weighted_price_sum, fee_total
