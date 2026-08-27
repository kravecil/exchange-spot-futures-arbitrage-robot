"""Абстрактный интерфейс биржи.

Чтобы добавить новую биржу — реализуйте этот протокол в новом модуле
(exchange/<name>.py) и зарегистрируйте его в exchange/__init__.py::get_exchange_gateway.
Стратегия и остальной код работают только через этот интерфейс и ничего
не знают о конкретной бирже.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable

from arbitrage_bot.models import (
    FuturesSettings,
    LegSide,
    MarketType,
    OpenOrderInfo,
    OrderFill,
    OrderSizeLimits,
    PositionInfo,
    Ticker,
    TradeRecord,
)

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

    async def load_markets(self) -> None:
        """Загрузить/обновить справочник рынков (шаги лота, лимиты объёма и суммы).

        Реализация по умолчанию — «данных уже достаточно» (например, тестовый шлюз,
        который держит лимиты локально). Реальные шлюзы переопределяют её походом к бирже.
        """
        return

    @abstractmethod
    async def create_limit_order(
        self,
        symbol: str,
        market: MarketType,
        side: LegSide,
        amount: float,
        price: float,
        reduce_only: bool = False,
    ) -> str:
        """Выставить лимитный ордер (post-only, если поддерживается биржей). Возвращает order_id.

        amount — количество БАЗОВОГО актива, кратное шагу рынка (см. order_size_limits).
        reduce_only — для фьючерсов: ордер может только уменьшить позицию, но не открыть
        обратную (страховка от «переворота» шорта в лонг при закрытии ноги).
        """

    @abstractmethod
    async def create_market_order(
        self,
        symbol: str,
        market: MarketType,
        side: LegSide,
        amount: float,
        reduce_only: bool = False,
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
    async def fetch_position(self, symbol: str, market: MarketType) -> PositionInfo | None:
        """Реальная позиция по инструменту так, как её видит биржа (REST, приватный запрос).

        Это единственный источник истины о состоянии робота: никакая локальная база
        не хранится, поэтому после рестарта позиции восстанавливаются отсюда.
        Возвращает None, если позиции нет.
        """

    @abstractmethod
    async def fetch_open_orders(self, symbol: str, market: MarketType) -> list[OpenOrderInfo]:
        """Список активных (неисполненных) ордеров по инструменту.

        Нужен, чтобы обнаружить «осиротевшие» chase-ордеры, оставшиеся после падения
        прошлого процесса, и по настройке конфига отменить их при старте.
        """

    @abstractmethod
    async def fetch_my_trades(
        self, symbol: str, market: MarketType, since_ms: int | None = None
    ) -> list[TradeRecord]:
        """Приватная история исполнений по инструменту (для средней цены входа и суточного лимита)."""

    @abstractmethod
    async def price_to_precision(self, symbol: str, market: MarketType, price: float) -> float:
        """Округлить цену до тикового шага инструмента."""

    @abstractmethod
    async def amount_to_precision(self, symbol: str, market: MarketType, amount: float) -> float:
        """Округлить объём до шага лота инструмента."""

    @abstractmethod
    async def tick_size(self, symbol: str, market: MarketType) -> float:
        """Минимальный шаг цены инструмента (используется для отступа в chase-ордере)."""

    @abstractmethod
    async def order_size_limits(self, symbol: str, market: MarketType) -> OrderSizeLimits:
        """Шаг лота и минимумы объёма инструмента — фундамент симметричных ног.

        Обязателен к реализации на любой бирже: без знания кванта объёма невозможно
        выставить одинаковое количество актива на споте и на фьючерсе (см. strategy/sizing.py).
        """

    async def floor_amount(self, symbol: str, market: MarketType, amount: float) -> float:
        """Округляет объём ВНИЗ до шага лота, не бросая исключений (в отличие от ccxt).

        ccxt.amount_to_precision при объёме меньше кванта кидает InvalidOrder — здесь
        такой случай просто даёт 0.0, и вызывающий код понимает, что нога не встанет.
        Исключение может дать только сам запрос лимитов рынка (биржа недоступна).
        """
        if amount <= 0:
            return 0.0
        limits = await self.order_size_limits(symbol, market)
        return limits.floor(amount)

    # ------------------------------------------- настройки фьючерсов (по умолчанию не применяются)

    async def fetch_futures_settings(self, symbol: str) -> FuturesSettings | None:
        """Фактические плечо/маржа/режим позиции по фьючерсному символу (запрос к бирже).

        Биржа всегда что-то подставляет по умолчанию (например, Bybit — 10x), поэтому
        без этого запроса «странные суммы» на фьючерсе невозможно ни объяснить, ни проверить.
        Реализация по умолчанию — «биржа не даёт таких данных».
        """
        return None

    async def apply_futures_settings(
        self,
        symbol: str,
        leverage: float | None,
        margin_mode: str | None,
        position_mode: str | None,
    ) -> FuturesSettings | None:
        """Выставляет заданные в конфиге плечо/маржу/режим позиции; None — если биржа не поддерживает.

        Вызывается один раз при старте. Ошибки не фатальны: например, Bybit не даёт менять
        плечо, пока по символу есть открытая позиция, — тогда бот продолжает работать с тем,
        что уже установлено, и обязательно сообщает об этом в логе.
        """
        return None

    async def usable_collateral_usd(self, symbol: str, market: MarketType) -> float | None:
        """Свободный обеспечительный остаток (USDT) для этой ноги; None, если биржа не ответила.

        Нужен, чтобы не пытаться открыть фьючерсную ногу, под которую не хватит маржи:
        иначе спот купится, а шорт не встанет — позиция останется без хеджа.
        """
        return None


__all__ = ["ExchangeGateway", "TickerCallback"]
