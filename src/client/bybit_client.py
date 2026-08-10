"""Клиент Bybit через CCXT."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.client.base_client import BaseExchangeClient

if TYPE_CHECKING:
    from ccxt.async_support.bybit import bybit


class BybitClient(BaseExchangeClient):
    """Клиент Bybit для арбитража."""

    async def _create_exchange(self) -> bybit:
        """Создать экземпляр CCXT Bybit exchange."""
        import ccxt.async_support.bybit as bybit_module

        return bybit_module()

    def _get_future_symbol(self, spot_symbol: str) -> str:
        """Получить символ фьючерса по спот символу для Bybit."""
        # Bybit использует другой формат для фьючерсов
        # BTC/USDT -> BTC/USDT:USDT (для перпетуити) или BTC/USDT:USDT-250124 (для датированных)
        if "/" in spot_symbol:
            base, quote = spot_symbol.split("/")
            # Используем перпетуити фьючерс по умолчанию
            return f"{base}/{quote}:{quote}"
        return spot_symbol