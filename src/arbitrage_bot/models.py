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

