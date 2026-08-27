"""Общие модели данных: enum'ы состояний, дата-классы для тикеров, ног сделки и позиций."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum


class TradingMode(str, Enum):
    """Режим торговли, задаётся в config.yaml."""

    TEST = "test"
    REAL = "real"


class LegSide(str, Enum):
    """Сторона сделки на любом рынке (спот/фьючерс): покупка или продажа."""

    BUY = "buy"
    SELL = "sell"


class MarketType(str, Enum):
    SPOT = "spot"
    FUTURES = "futures"


class PositionStatus(str, Enum):
    OPENING = "opening"      # ноги выставляются / чейзятся
    OPEN = "open"             # обе ноги исполнены, ждём схождения спреда
    CLOSING = "closing"       # закрываем ноги
    CLOSED = "closed"         # успешно закрыта, прибыль зафиксирована
    FAILED = "failed"         # не удалось открыть/закрыть корректно, требует внимания


@dataclass(slots=True)
class Ticker:
    """Снимок лучшей цены bid/ask по инструменту, приходит из вебсокета."""

    symbol: str
    market: MarketType
    bid: float
    ask: float
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2


@dataclass(slots=True)
class SpreadSnapshot:
    """Текущее расхождение между спотом и фьючерсом по одной торговой паре."""

    pair_name: str
    spot: Ticker
    futures: Ticker
    spread_pct: float          # (futures.mid - spot.mid) / spot.mid * 100, со знаком;
                               # вход в позицию только при положительном спреде
                               # (однонаправленная стратегия спот -> фьючерс)


@dataclass(slots=True, frozen=True)
class OrderSizeLimits:
    """Лимиты объёма ордера по конкретному инструменту.

    Все объёмы — в БАЗОВОЙ валюте (BTC, ETH, ...), а не в контрактах и не в USD:
    ccxt унифицирует Bybit V5 именно так (contractSize == 1 для линейных перпетуалов).
    Шаг (`step`) — главная причина рассогласования ног: у спота он микроскопический
    (0.000001 BTC), а у бессрочного фьючерса грубый (0.001 BTC), поэтому объём,
    округленный независимо на каждом рынке, даёт разные ноги. См. strategy/sizing.py.
    """

    symbol: str
    market: MarketType
    step: float                 # квант изменения объёма (qtyStep / lotSize), 0.0 = неизвестен
    min_amount: float           # минимальный объём ордера
    max_amount: float           # 0.0 = не ограничено
    min_notional_usd: float     # 0.0 = биржа не задаёт минимальную сумму

    def floor(self, amount: float) -> float:
        """Объём, округлённый вниз до кванта (0.0, если меньше одного кванта)."""
        # импорт внутри метода: sizing.py сам работает с этим модулем (OrderSizeLimits)
        from arbitrage_bot.strategy.sizing import floor_to_step

        return floor_to_step(amount, self.step)

    def representable(self, amount: float) -> bool:
        """Можно ли выставить ровно такой объём на этом рынке (без потери хвоста)."""
        from arbitrage_bot.strategy.sizing import is_representable

        return is_representable(amount, self.step)


@dataclass(slots=True)
class FuturesSettings:
    """Настройки фьючерсного инструмента, которые бот применяет при старте.

    Плечо и режим маржи — то, что биржа «додумывает» сама, если бот ничего не задал:
    именно отсюда берётся ощущение «фьючерс как будто с 10-м плечом». Бот читает
    фактические значения с биржи и (по configure) выставляет заданные в конфиге.
    """

    symbol: str
    leverage: float | None = None
    margin_mode: str | None = None      # isolated | cross | portfolio | None = неизвестно
    position_mode: str | None = None    # one_way | hedge | None = неизвестно
    usable_collateral_usd: float | None = None  # свободный USDT под маржу
    notes: tuple[str, ...] = ()


@dataclass(slots=True)
class LegPlan:
    """План по одной ноге: каким объёмом и примерно на какую сумму она встанет."""

    symbol: str
    market: MarketType
    limits: OrderSizeLimits
    ref_price: float
    qty: float

    @property
    def notional_usd(self) -> float:
        return self.qty * self.ref_price


@dataclass(slots=True)
class SizePlan:
    """Итог согласования объёма двух ног. `feasible=False` — входить нельзя, см. `reason`."""

    requested_usd: float
    spot: LegPlan
    futures: LegPlan
    feasible: bool = True
    reason: str = ""
    #: Минимальный `position_size_usd`, при котором обе ноги проходят лимиты биржи.
    min_required_usd: float = 0.0

    @property
    def qty(self) -> float:
        """Единый объём в базовой валюте (то, что держит позицию дельта-нейтральной)."""
        return min(self.spot.qty, self.futures.qty)

    @property
    def divergence(self) -> float:
        """Разница объёмов ног (в идеале 0.0) в базовой валюте."""
        return abs(self.spot.qty - self.futures.qty)

    @property
    def spot_notional_usd(self) -> float:
        return self.spot.notional_usd

    @property
    def futures_notional_usd(self) -> float:
        return self.futures.notional_usd

    @property
    def effective_usd(self) -> float:
        """Фактическая сумма сделки (меньшая из двух ног) — для суточного лимита."""
        return min(self.spot.notional_usd, self.futures.notional_usd)

    @property
    def step(self) -> float:
        return max(self.spot.limits.step, self.futures.limits.step)

    def summary(self) -> str:
        return (
            f"объём {self.qty:.8f} (шаг {self.step:g}): "
            f"спот {self.spot.qty:.8f} ~${self.spot.notional_usd:.2f} @ {self.spot.ref_price:.4f}, "
            f"фьючерс {self.futures.qty:.8f} ~${self.futures.notional_usd:.2f} @ {self.futures.ref_price:.4f}"
        )


@dataclass(slots=True)
class PairSizingCheck:
    """Результат стартовой проверки «задумка в USD vs возможные объёмы» по одной паре."""

    pair_name: str
    plan: SizePlan | None
    futures: FuturesSettings | None = None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.plan is not None and self.plan.feasible and self.plan.spot.qty > 0


@dataclass(slots=True)
class OrderFill:
    """Результат исполнения (полного или частичного) одной ноги."""

    order_id: str
    symbol: str
    side: LegSide
    price: float
    amount: float
    fee: float = 0.0
    fee_currency: str = ""


@dataclass(slots=True)
class Leg:
    """Одна нога арбитражной сделки (спот либо фьючерс)."""

    market: MarketType
    symbol: str
    side: LegSide
    target_usd: float
    filled_amount: float = 0.0
    avg_price: float = 0.0
    fee_paid_usd: float = 0.0
    order_id: str | None = None
    done: bool = False
    target_amount: float = 0.0   # запланированный объём в базовой валюте; задаётся
                                 # ОДИНАКОВЫМ для обеих ног — см. strategy/sizing.py


@dataclass(slots=True)
class PositionInfo:
    """Реальная позиция по инструменту, запрошенная у биржи (а не из локального кэша).

    Для спота отдельной сущности «позиция» нет — под ней понимается остаток
    базового актива на балансе (сторона всегда BUY, средняя цена входа = 0.0,
    т.к. баланс её не содержит — она восстанавливается из истории сделок).
    """

    symbol: str
    market: MarketType
    side: LegSide
    amount: float          # объём в базовой валюте, всегда > 0
    entry_price: float     # средняя цена входа, 0.0 если биржа её не отдаёт
    notional_usd: float    # стоимость в валюте котировки, 0.0 если неизвестно


@dataclass(slots=True)
class OpenOrderInfo:
    """Активный (неисполненный) ордер, найденный на бирже при стартовой сверке."""

    symbol: str
    market: MarketType
    order_id: str
    side: LegSide
    amount: float
    filled: float


@dataclass(slots=True)
class TradeRecord:
    """Одна сделка из приватной истории исполнений биржи (нужна для сверки при запуске)."""

    trade_id: str
    symbol: str
    market: MarketType
    side: LegSide
    amount: float
    price: float
    cost_usd: float
    fee_usd: float
    timestamp: datetime


@dataclass(slots=True)
class ArbitragePosition:
    """Арбитражная позиция по одной паре (живёт только в памяти процесса)."""

    id: int | None
    pair_name: str
    spot_leg: Leg
    futures_leg: Leg
    entry_spread_pct: float
    status: PositionStatus = PositionStatus.OPENING
    opened_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    closed_at: datetime | None = None
    exit_spread_pct: float | None = None
    pnl_usd: float | None = None
    recovered: bool = False   # позиция подхвачена с биржи при запуске, а не открыта этим запуском
    planned_qty: float = 0.0  # единый объём обеих ног в базовой валюте, который запрашивался
    leg_divergence: float = 0.0  # |спот_объём - фьючерс_объём| по факту исполнений, базовая валюта


@dataclass(slots=True)
class SessionStats:
    """Итоги текущего запуска. Выводятся при остановке (Ctrl+C) — это замена истории в БД."""

    started_at: datetime
    stopped_at: datetime
    recovered_at_start: int
    closed_positions: list[ArbitragePosition]
    open_positions: list[ArbitragePosition]
    blocked_pairs: dict[str, str]          # pair_name -> причина блокировки
    daily_usage_usd: dict[str, float]       # YYYY-MM-DD (UTC) -> задействовано капитала
    trading_ticks: int = 0                  # сколько раз пересчитывали спред
    size_skips: int = 0                     # входов отменено из-за несовместимости объёма с лимитами биржи

