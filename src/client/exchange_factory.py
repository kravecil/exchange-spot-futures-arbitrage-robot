"""Фабрика для создания клиентов бирж."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.client.bybit_client import BybitClient

if TYPE_CHECKING:
    from src.client.base_client import BaseExchangeClient


class ExchangeFactory:
    """Фабрика для создания клиентов бирж."""

    EXCHANGE_MAPPING: dict[str, type[BaseExchangeClient]] = {
        "bybit": BybitClient,
        # Можно добавить другие биржи: "binance": BinanceClient, "okx": OKXClient
    }

    @classmethod
    def create_exchange(
        cls,
        name: str,
        api_key: str | None,
        api_secret: str | None,
        test_mode: bool = True,
    ) -> BaseExchangeClient:
        """Создать клиент биржи по названию."""
        exchange_class = cls.EXCHANGE_MAPPING.get(name.lower())

        if exchange_class is None:
            raise ValueError(f"Не поддерживаемая биржа: {name}")

        return exchange_class(api_key, api_secret, test_mode)