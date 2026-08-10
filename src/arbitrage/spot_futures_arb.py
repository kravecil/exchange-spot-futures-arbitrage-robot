"""Основная логика арбитража между спотом и фьючерсом."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.client.base_client import BaseExchangeClient
    from src.db.position_store import PositionStore
    from src.order_manager.order_executor import OrderExecutor
    from src.price_monitor.spread_analyzer import SpreadAnalyzer
    from src.price_monitor.spread_analyzer import SpreadData
    from src.utils.logger import Logger


class SpotFuturesArbitrage:
    """Арбитраж между спотом и фьючерсом."""

    def __init__(
        self,
        exchange_client: BaseExchangeClient,
        order_executor: OrderExecutor,
        spread_analyzer: SpreadAnalyzer,
        position_store: PositionStore,
        logger: Logger,
        threshold: float = 0.35,
        daily_limit: float = 100.0,
        check_interval: float = 1.0,
    ) -> None:
        """Инициализировать арбитраж."""
        self._exchange = exchange_client
        self._order_executor = order_executor
        self._spread_analyzer = spread_analyzer
        self._position_store = position_store
        self._logger = logger
        self._threshold = threshold
        self._daily_limit = daily_limit
        self._check_interval = check_interval

        self._running = False

    async def run(self, symbols: list[str], stop_event: asyncio.Event | None = None) -> None:
        """Запустить арбитраж для списка символов."""
        self._running = True
        self._logger.info(f"Запуск арбитража для символов: {symbols}")
        self._logger.info(f"Порог входа: {self._threshold}%")

        while self._running and (stop_event is None or not stop_event.is_set()):
            try:
                for symbol in symbols:
                    if stop_event and stop_event.is_set():
                        break
                    await self._check_arbitrage_opportunity(symbol)
                if stop_event and stop_event.is_set():
                    break
                await asyncio.sleep(self._check_interval)
            except asyncio.CancelledError:
                self._logger.info("Арбитраж остановлен")
                break
            except Exception as e:
                self._logger.error(f"Ошибка в основном цикле: {e}")
                await asyncio.sleep(self._check_interval)

    async def _check_arbitrage_opportunity(self, symbol: str) -> None:
        """Проверить возможность арбитража для символа."""
        spread_data = await self._spread_analyzer.fetch_spread(symbol)

        if spread_data is None:
            return

        # Проверить порог
        if self._spread_analyzer.calculate_threshold_met(
            spread_data.spread_percent,
            self._threshold,
        ):
            # Проверить дневной лимит
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            daily_used = self._position_store.get_daily_limit(today)

            if daily_used < self._daily_limit:
                await self._open_position(symbol, spread_data)
            else:
                self._logger.warning(
                    f"Дневной лимит превышен для {symbol}: {daily_used:.2f}/${self._daily_limit:.2f}",
                )

    async def _open_position(
        self,
        symbol: str,
        spread_data: SpreadData,
    ) -> None:
        """Открыть позицию (покупка спот + продажа фьючерс)."""
        spot_price = spread_data.spot_price
        future_price = spread_data.future_price

        # Рассчитать количество (например, $100 на ногу)
        amount = 100.0 / spot_price

        try:
            # Создать ордера
            spot_order = await self._order_executor.create_limit_order(
                symbol=symbol,
                side="buy",
                amount=amount,
                price=spot_price,
            )
            _ = spot_order  # Используем переменную для подавления предупреждения

            future_symbol = self._exchange._get_future_symbol(symbol)
            future_order = await self._order_executor.create_limit_order(
                symbol=future_symbol,
                side="sell",
                amount=amount,
                price=future_price,
            )
            _ = future_order  # Используем переменную для подавления предупреждения

            # Сохранить в базу
            position_id = self._position_store.create_position(
                symbol=symbol,
                spot_order_id=spot_order.order_id,
                future_order_id=future_order.order_id,
                entry_spot_price=spot_price,
                entry_future_price=future_price,
            )
            _ = position_id  # Используем переменную для подавления предупреждения

            self._position_store.update_daily_limit(
                datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                100.0,
            )

            self._logger.info(
                f"Открыта позиция для {symbol}: спот={spot_price:.2f}, фьючерс={future_price:.2f}, "
                f"спред={spread_data.spread_percent:.2f}%",
            )
        except Exception as e:
            self._logger.error(f"Ошибка открытия позиции для {symbol}: {e}")

    async def _check_close_position(self, symbol: str) -> None:
        """Проверить, можно ли закрыть позицию."""
        position = self._position_store.get_open_position(symbol)

        if position is None:
            return

        # position_id, symbol, spot_order_id, future_order_id, entry_time, entry_spot_price, entry_future_price, status
        position_id, _, _, _, _, entry_spot_price, entry_future_price, _ = position

        # Получить текущие цены
        spread_data = await self._spread_analyzer.fetch_spread(symbol)

        if spread_data is None:
            return

        current_spread = spread_data.spread_percent
        entry_spread = ((entry_future_price - entry_spot_price) / entry_spot_price) * 100

        # Закрыть, если спред сшелся (разница между входом и текущим близка к 0)
        if current_spread <= entry_spread * 0.5:  # Сpread уменьшился на 50%
            await self._close_position(symbol, position_id, spread_data)

    async def _close_position(
        self,
        symbol: str,
        position_id: int,
        spread_data: SpreadData,
    ) -> None:
        """Закрыть позицию (продажа спот + покупка фьючерс)."""
        spot_price = spread_data.spot_price
        future_price = spread_data.future_price

        try:
            # Закрыть ордера
            spot_order = await self._order_executor.create_limit_order(
                symbol=symbol,
                side="sell",
                amount=100.0 / spot_price,
                price=spot_price,
            )
            _ = spot_order  # Используем переменную для подавления предупреждения

            future_symbol = self._exchange._get_future_symbol(symbol)
            future_order = await self._order_executor.create_limit_order(
                symbol=future_symbol,
                side="buy",
                amount=100.0 / spot_price,
                price=future_price,
            )
            _ = future_order  # Используем переменную для подавления предупреждения

            # Рассчитать прибыль
            profit = (spread_data.spread_percent / 100) * 100.0

            # Закрыть в базе
            self._position_store.close_position(
                position_id=position_id,
                exit_spot_price=spot_price,
                exit_future_price=future_price,
                profit=profit,
            )

            self._logger.info(
                f"Закрыта позиция для {symbol}: спот={spot_price:.2f}, фьючерс={future_price:.2f}, "
                f"спред={spread_data.spread_percent:.2f}%, прибыль=${profit:.2f}",
            )
        except Exception as e:
            self._logger.error(f"Ошибка закрытия позиции для {symbol}: {e}")

    async def stop(self) -> None:
        """Остановить арбитраж."""
        self._logger.info("Остановка арбитража...")
        self._running = False
        await self._exchange.close()
