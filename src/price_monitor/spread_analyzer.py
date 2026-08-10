"""Анализ спреда между спотом и фьючерсом."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.client.base_client import BaseExchangeClient


@dataclass
class SpreadData:
    """Данные о спреде."""

    symbol: str
    spot_price: float
    future_price: float
    spread_percent: float
    timestamp: str


class SpreadAnalyzer:
    """Анализатор спреда между спотом и фьючерсом."""

    def __init__(self, exchange_client: BaseExchangeClient) -> None:
        """Инициализировать анализатор."""
        self._exchange = exchange_client

    async def fetch_spread(self, symbol: str) -> SpreadData | None:
        """Получить данные о спреде для символа."""
        try:
            spot_price = await self._exchange.fetch_spot_price(symbol)
            future_price = await self._exchange.fetch_future_price(symbol)

            if spot_price <= 0 or future_price <= 0:
                return None

            # Расчет спреда в процентах
            spread_percent = ((future_price - spot_price) / spot_price) * 100

            from datetime import datetime, timezone
            timestamp = datetime.now(timezone.utc).isoformat()

            return SpreadData(
                symbol=symbol,
                spot_price=spot_price,
                future_price=future_price,
                spread_percent=spread_percent,
                timestamp=timestamp,
            )
        except Exception:
            return None

    def calculate_threshold_met(self, spread_percent: float, threshold: float) -> bool:
        """Проверить, превышен ли порог спреда."""
        return abs(spread_percent) >= threshold