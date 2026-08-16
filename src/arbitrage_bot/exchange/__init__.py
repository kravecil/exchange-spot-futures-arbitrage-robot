"""Фабрика бирж: биржа выбирается строкой в config.yaml (exchange.name).

Чтобы добавить новую биржу — реализовать ExchangeGateway в новом модуле
и добавить её сюда, в словарь _GATEWAYS.
"""

from __future__ import annotations

from arbitrage_bot.config import AppConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.exchange.bybit import BybitGateway

_GATEWAYS: dict[str, type[ExchangeGateway]] = {
    "bybit": BybitGateway,
}


def get_exchange_gateway(config: AppConfig) -> ExchangeGateway:
    name = config.exchange.name.lower()
    gateway_cls = _GATEWAYS.get(name)
    if gateway_cls is None:
        supported = ", ".join(sorted(_GATEWAYS))
        raise ValueError(f"Биржа '{name}' не поддерживается. Доступные: {supported}")

    if gateway_cls is BybitGateway:
        return BybitGateway(
            api_key=config.api_key,
            api_secret=config.api_secret,
            testnet=config.exchange.testnet,
        )
    raise NotImplementedError(name)


__all__ = ["ExchangeGateway", "get_exchange_gateway"]
