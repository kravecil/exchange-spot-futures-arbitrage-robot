"""Исполнение ордеров через REST API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.client.base_client import BaseExchangeClient


@dataclass
class OrderResult:
    """Результат исполнения ордера."""

    order_id: str
    symbol: str
    side: str
    price: float
    amount: float
    timestamp: str
    status: str = "created"


class OrderExecutor:
    """Исполнитель ордеров через REST API."""

    def __init__(self, exchange_client: BaseExchangeClient) -> None:
        """Инициализировать исполнитель."""
        self._exchange = exchange_client

    async def create_limit_order(
        self,
        symbol: str,
        side: str,
        amount: float,
        price: float,
    ) -> OrderResult:
        """Создать лимитный ордер."""
        result = await self._exchange.create_limit_order(symbol, side, amount, price)

        order_id = result.get("id", "")
        status = result.get("status", "created")

        timestamp = datetime.now(timezone.utc).isoformat()

        return OrderResult(
            order_id=order_id,
            symbol=symbol,
            side=side,
            price=price,
            amount=amount,
            timestamp=timestamp,
            status=status,
        )

    async def create_market_order(
        self,
        symbol: str,
        side: str,
        amount: float,
    ) -> OrderResult:
        """Создать рыночный ордер."""
        result = await self._exchange.create_market_order(symbol, side, amount)

        order_id = result.get("id", "")
        status = result.get("status", "created")

        timestamp = datetime.now(timezone.utc).isoformat()

        return OrderResult(
            order_id=order_id,
            symbol=symbol,
            side=side,
            price=result.get("price", 0.0),
            amount=amount,
            timestamp=timestamp,
            status=status,
        )

    async def cancel_order(self, order_id: str, symbol: str) -> OrderResult:
        """Отменить ордер."""
        result = await self._exchange.cancel_order(order_id, symbol)
        _ = result  # Используем переменную для подавления предупреждения

        timestamp = datetime.now(timezone.utc).isoformat()

        return OrderResult(
            order_id=order_id,
            symbol=symbol,
            side="",
            price=0.0,
            amount=0.0,
            timestamp=timestamp,
            status="cancelled",
        )

    async def fetch_order_status(self, order_id: str, symbol: str) -> str:
        """Получить статус ордера."""
        result = await self._exchange.fetch_order(order_id, symbol)
        return result.get("status", "unknown")