"""Базовый класс для клиентов бирж."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ccxt.async_support.base_exchange import BaseExchange


class BaseExchangeClient(ABC):
    """Базовый класс для работы с биржами через CCXT."""

    def __init__(self, api_key: str | None, api_secret: str | None, test_mode: bool = True) -> None:
        """Инициализировать клиент биржи."""
        self._api_key = api_key
        self._api_secret = api_secret
        self._test_mode = test_mode
        self._exchange: BaseExchange | None = None

    @property
    def exchange(self) -> BaseExchange:
        """Получить экземпляр CCXT exchange."""
        if self._exchange is None:
            raise RuntimeError("Exchange not initialized. Call initialize() first.")
        return self._exchange

    async def initialize(self) -> None:
        """Инициализировать соединение с биржей."""
        self._exchange = await self._create_exchange()
        await self._setup_exchange()

    @abstractmethod
    async def _create_exchange(self) -> BaseExchange:
        """Создать экземпляр CCXT exchange."""

    async def _setup_exchange(self) -> None:
        """Настроить exchange после создания."""
        if self._exchange is not None:
            if self._test_mode:
                self._exchange.set_sandbox_mode(True)
            if self._api_key:
                self._exchange.apiKey = self._api_key
            if self._api_secret:
                self._exchange.secret = self._api_secret

    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        """Получить тикер для символа."""
        return await self.exchange.fetch_ticker(symbol)

    async def fetch_spot_price(self, symbol: str) -> float:
        """Получить текущую цену спота."""
        ticker = await self.exchange.fetch_ticker(symbol)
        return ticker.get("last", 0.0)

    async def fetch_future_price(self, symbol: str) -> float:
        """Получить текущую цену фьючерса."""
        # Для Bybit используем Ticker фьючерса
        future_symbol = self._get_future_symbol(symbol)
        ticker = await self.exchange.fetch_ticker(future_symbol)
        return ticker.get("last", 0.0)

    def _get_future_symbol(self, spot_symbol: str) -> str:
        """Получить символ фьючерса по спот символу."""
        # По умолчанию: BTC/USDT -> BTC/USDT:USDT
        if "/" in spot_symbol:
            base, quote = spot_symbol.split("/")
            return f"{base}/{quote}:{quote}"
        return spot_symbol

    async def create_limit_order(
        self,
        symbol: str,
        side: str,
        amount: float,
        price: float,
    ) -> dict[str, Any]:
        """Создать лимитный ордер."""
        return await self.exchange.create_limit_order(symbol, side, amount, price)

    async def create_market_order(
        self,
        symbol: str,
        side: str,
        amount: float,
    ) -> dict[str, Any]:
        """Создать рыночный ордер."""
        return await self.exchange.create_market_order(symbol, side, amount)

    async def cancel_order(self, order_id: str, symbol: str) -> dict[str, Any]:
        """Отменить ордер."""
        return await self.exchange.cancel_order(order_id, symbol)

    async def fetch_order(self, order_id: str, symbol: str) -> dict[str, Any]:
        """Получить информацию об ордере."""
        return await self.exchange.fetch_order(order_id, symbol)

    async def fetch_balance(self) -> dict[str, Any]:
        """Получить баланс."""
        return await self.exchange.fetch_balance()

    async def close(self) -> None:
        """Закрыть соединение с биржей."""
        if self._exchange is not None:
            await self._exchange.close()