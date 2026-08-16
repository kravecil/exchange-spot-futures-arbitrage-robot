"""Абстрактный интерфейс биржи.

Чтобы добавить новую биржу — реализуйте этот протокол в новом модуле
(exchange/<name>.py) и зарегистрируйте его в exchange/__init__.py::get_exchange_gateway.
Стратегия и остальной код работают только через этот интерфейс и ничего
не знают о конкретной бирже.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from arbitrage_bot.models import LegSide, MarketType, OrderFill, Ticker

TickerCallback = Callable[[Ticker], Awaitable[None]]


class ExchangeGateway(ABC):
    """Комбинированный шлюз: WebSocket для цен (публичный стрим) + REST для ордеров (приватный, через ccxt)."""

    name: str

    @abstractmethod
    async def connect(self) -> None:
        """Инициализировать REST-клиент (ccxt) и открыть WebSocket-соединения."""

    @abstractmethod
    async def close(self) -> None:
        """Аккуратно закрыть все соединения."""

    @abstractmethod
    async def subscribe_ticker(
        self, symbol: str, market: MarketType, callback: TickerCallback
    ) -> None:
        """Подписаться на лучшие bid/ask по инструменту через WebSocket.

        callback вызывается на каждое обновление стакана верхнего уровня.
        """

    @abstractmethod
    def get_last_ticker(self, symbol: str, market: MarketType) -> Ticker | None:
        """Последняя известная котировка из кэша WS (без похода в сеть)."""

    @abstractmethod
    async def create_limit_order(
        self, symbol: str, market: MarketType, side: LegSide, amount: float, price: float
    ) -> str:
        """Выставить лимитный ордер (post-only, если поддерживается биржей). Возвращает order_id."""

    @abstractmethod
    async def create_market_order(
        self, symbol: str, market: MarketType, side: LegSide, amount: float
    ) -> OrderFill:
        """Выставить маркет-ордер (используется как fallback, если chase не успел исполниться)."""

    @abstractmethod
    async def cancel_order(self, order_id: str, symbol: str, market: MarketType) -> None:
        """Отменить ордер. Не должен бросать исключение, если ордер уже исполнен/отменён."""

    @abstractmethod
    async def fetch_order_status(
        self, order_id: str, symbol: str, market: MarketType, side: LegSide
    ) -> OrderFill:
        """Текущее состояние ордера: заполненный объём, средняя цена, комиссия.

        side передаётся явно (а не берётся из ответа биржи), т.к. некоторые биржи
        (в т.ч. Bybit) не всегда возвращают поле side в ответе на market/limit ордер.
        """

    @abstractmethod
    async def price_to_precision(self, symbol: str, market: MarketType, price: float) -> float:
        """Округлить цену до тикового шага инструмента."""

    @abstractmethod
    async def amount_to_precision(self, symbol: str, market: MarketType, amount: float) -> float:
        """Округлить объём до шага лота инструмента."""

    @abstractmethod
    async def min_notional(self, symbol: str, market: MarketType) -> float:
        """Минимальный размер ордера в котируемой валюте (USDT), если задан биржей."""

    @abstractmethod
    async def tick_size(self, symbol: str, market: MarketType) -> float:
        """Минимальный шаг цены инструмента (используется для отступа в chase-ордере)."""
