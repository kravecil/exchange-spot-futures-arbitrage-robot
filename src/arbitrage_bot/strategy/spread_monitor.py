"""Мониторинг спреда между спотом и бессрочным фьючерсом по каждой сконфигурированной паре.

Цены обновляются в реальном времени через WebSocket (см. exchange/*.py), а сам
спред пересчитывается по таймеру trading.spread_check_interval_sec — это и есть
"тайминг проверки спреда" из конфига: реже, чем частота тиков WS, но достаточно
часто, чтобы не пропустить момент входа/выхода. Значение по умолчанию (1 секунда)
— компромисс между отзывчивостью и нагрузкой на CPU/лог.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from arbitrage_bot.config import TradingPairConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import LegSide, MarketType, SpreadSnapshot, Ticker

logger = get_logger("strategy.spread_monitor")

SpreadCallback = Callable[[SpreadSnapshot], Awaitable[None]]


class SpreadMonitor:
    def __init__(
        self,
        gateway: ExchangeGateway,
        pairs: list[TradingPairConfig],
        check_interval_sec: float,
    ) -> None:
        self._gateway = gateway
        self._pairs = pairs
        self._interval = check_interval_sec
        self._running = False

    async def start_feeds(self) -> None:
        """Подписывается на WS-потоки цен для всех пар (спот + фьючерс)."""
        for pair in self._pairs:
            await self._gateway.subscribe_ticker(pair.spot_symbol, MarketType.SPOT, self._noop)
            await self._gateway.subscribe_ticker(pair.futures_symbol, MarketType.FUTURES, self._noop)
        logger.info(f"Подписка на цены оформлена для {len(self._pairs)} пар(ы)")

    @staticmethod
    async def _noop(_: Ticker) -> None:
        # Котировки и так кэшируются в gateway; здесь просто нужен факт подписки.
        return

    def current_snapshot(self, pair: TradingPairConfig) -> SpreadSnapshot | None:
        spot = self._gateway.get_last_ticker(pair.spot_symbol, MarketType.SPOT)
        futures = self._gateway.get_last_ticker(pair.futures_symbol, MarketType.FUTURES)
        if spot is None or futures is None:
            return None
        spread_pct = (futures.mid - spot.mid) / spot.mid * 100
        direction = LegSide.BUY if spread_pct > 0 else LegSide.SELL
        return SpreadSnapshot(
            pair_name=pair.symbol,
            spot=spot,
            futures=futures,
            spread_pct=spread_pct,
            direction=direction,
        )

    async def run(self, on_snapshot: SpreadCallback) -> None:
        """Бесконечный цикл: раз в check_interval_sec отдаёт снапшот спреда по каждой паре."""
        self._running = True
        while self._running:
            for pair in self._pairs:
                snapshot = self.current_snapshot(pair)
                if snapshot is not None:
                    await on_snapshot(snapshot)
            await asyncio.sleep(self._interval)

    def stop(self) -> None:
        self._running = False
