"""Стартовая сверка состояния робота с биржей — полная замена локальной базы данных.

Позиции нигде не сохраняются: единственный достоверный источник состояния — сама
биржа. Поэтому при каждом запуске (`trading.reconcile_on_start: true`) робот:

  1. запрашивает позицию по фьючерсу и остаток базового актива на споте для каждой
     сконфигурированной пары — так открытые арбитражные позиции не "теряются" после
     рестарта и не открываются повторно;
  2. читает историю исполнений за текущие сутки (UTC), чтобы восстановить среднюю
     цену входа на споте и уже израсходованную часть суточного лимита капитала —
     иначе любой рестарт обнулял бы лимит и позволял многократно его превысить;
  3. смотрит активные ордера по рабочим символам: их мог оставить упавший процесс.
     По умолчанию только предупреждаем, отмена — `trading.cancel_stale_orders_on_start`.

Найденное превращается во внутреннее состояние `ArbitrageEngine` (чистая память), и
работа продолжается без дублирования входов. Ошибки сети или прав доступа не делают
запуск фатальным: они собираются в `ReconciliationReport.errors`, и бот всё равно
стартует.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from arbitrage_bot.config import AppConfig, TradingPairConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import (
    ArbitragePosition,
    Leg,
    LegSide,
    MarketType,
    OpenOrderInfo,
    OrderSizeLimits,
    PositionInfo,
    PositionStatus,
    SpreadSnapshot,
    TradeRecord,
)
from arbitrage_bot.strategy.sizing import floor_to_step

logger = get_logger("strategy.reconciliation")

#: Функция, отдающая текущий снапшот спреда по паре (её даёт SpreadMonitor).
SnapshotProvider = Callable[[TradingPairConfig], SpreadSnapshot | None]

#: Экспозицию меньше этой доли от размера позиции считаем "пылью" и не учитываем.
_DUST_FRACTION = 0.05
_MIN_DUST_USD = 1.0


@dataclass(slots=True)
class PairState:
    """Что нашлось на бирже по одной торговой паре."""

    pair: TradingPairConfig
    position: ArbitragePosition | None = None
    blocked_reason: str | None = None
    spot_amount: float = 0.0
    futures_amount: float = 0.0
    spot_notional_usd: float = 0.0
    futures_notional_usd: float = 0.0
    spot_buys_today_usd: float = 0.0
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ReconciliationReport:
    """Итог стартовой сверки: позиции для переноса в память + суточный лимит."""

    pairs: list[PairState] = field(default_factory=list)
    daily_usage_usd: float = 0.0
    stale_orders: list[OpenOrderInfo] = field(default_factory=list)
    cancelled_orders: int = 0
    skipped: bool = False
    errors: list[str] = field(default_factory=list)

    @property
    def recovered_positions(self) -> list[ArbitragePosition]:
        return [s.position for s in self.pairs if s.position is not None]

    @property
    def blocked_pairs(self) -> dict[str, str]:
        return {s.pair.symbol: s.blocked_reason for s in self.pairs if s.blocked_reason}


def _utc_day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


async def _limits(
    gateway: ExchangeGateway, symbol: str, market: MarketType, errors: list[str]
) -> OrderSizeLimits:
    """Шаг лота рынка для сверки; при ошибке — «шаг неизвестен» (0.0), т.к. у сверки нет права рисковать объёмом."""
    return await _guarded(
        gateway.order_size_limits,
        symbol,
        market,
        default=OrderSizeLimits(symbol=symbol, market=market, step=0.0, min_amount=0.0, max_amount=0.0, min_notional_usd=0.0),
        what=f"{symbol} ({market.value}): лимиты объёма",
        errors=errors,
    )


def _utc_day_start_ms(now: datetime) -> int:
    return int(_utc_day_start(now).timestamp() * 1000)


async def _guarded[T](
    func: Callable[..., Awaitable[T]],
    *args: object,
    default: T,
    what: str,
    errors: list[str],
) -> T:
    """Один запрос к бирже, который не должен уронить старт робота."""
    try:
        return await func(*args)
    except Exception as exc:  # noqa: BLE001 - прав доступа и сетевых ошибок бывает много
        message = f"{what}: биржа не ответила ({type(exc).__name__}: {exc})"
        errors.append(message)
        logger.warning(message)
        return default


def _vwap(
    records: Iterable[TradeRecord], side: LegSide, day_start: datetime
) -> tuple[float, float, datetime | None]:
    """По сделкам одной стороны: (средняя цена, объём в базовой валюте, время последней сделки)."""
    amount = 0.0
    weighted = 0.0
    notional = 0.0
    last_ts: datetime | None = None
    for record in records:
        if record.side != side or record.price <= 0 or record.amount <= 0:
            continue
        if record.timestamp < day_start:
            # на всякий случай: часть бирж фильтрует по since неточно
            continue
        amount += record.amount
        weighted += record.amount * record.price
        notional += record.cost_usd or (record.amount * record.price)
        if last_ts is None or record.timestamp > last_ts:
            last_ts = record.timestamp
    return (weighted / amount if amount > 0 else 0.0, notional, last_ts)

def _adopt_position(
    pair: TradingPairConfig,
    spot_pos: PositionInfo,
    futures_pos: PositionInfo,
    spot_qty: float,
    futures_qty: float,
    spot_price: float,
    futures_price: float,
    entry_spread_pct: float,
    opened_at: datetime,
) -> ArbitragePosition:
    """Собирает арбитражную позицию из того, что реально лежит на бирже.

    Позиция принимается по МЕНЬШЕМУ из объёмов ног и в базовом активе, а не в долларах:
    хедж симметричен именно по количеству монет. Если на споте куплен актив, не относящийся
    к арбитражу (больше, чем шорт фьючерса), робот его не трогает — иначе закрытие
    «арбитражной» позиции продало бы сторонние монеты.
    """
    return ArbitragePosition(
        id=None,
        pair_name=pair.symbol,
        spot_leg=Leg(
            market=MarketType.SPOT,
            symbol=pair.spot_symbol,
            side=spot_pos.side,
            target_usd=spot_qty * spot_price,
            filled_amount=spot_qty,
            avg_price=spot_price,
            target_amount=spot_qty,
            done=True,
        ),
        futures_leg=Leg(
            market=MarketType.FUTURES,
            symbol=pair.futures_symbol,
            side=futures_pos.side,
            target_usd=futures_qty * futures_price,
            filled_amount=futures_qty,
            avg_price=futures_price,
            target_amount=futures_qty,
            done=True,
        ),
        entry_spread_pct=entry_spread_pct,
        status=PositionStatus.OPEN,
        opened_at=opened_at,
        recovered=True,
        planned_qty=min(spot_qty, futures_qty),
        leg_divergence=abs(spot_pos.amount - futures_pos.amount),
    )


async def _inspect_pair(
    gateway: ExchangeGateway,
    pair: TradingPairConfig,
    cfg: AppConfig,
    day_start: datetime,
    since_ms: int,
    dust_usd: float,
    snapshot_of: SnapshotProvider | None,
    errors: list[str],
) -> PairState:
    """Опрашивает биржу по одной паре и решает: подхватить / заблокировать / пусто."""
    spot_pos, futures_pos = await asyncio.gather(
        _guarded(
            gateway.fetch_position,
            pair.spot_symbol,
            MarketType.SPOT,
            default=None,
            what=f"{pair.symbol}: остаток на споте",
            errors=errors,
        ),
        _guarded(
            gateway.fetch_position,
            pair.futures_symbol,
            MarketType.FUTURES,
            default=None,
            what=f"{pair.symbol}: позиция фьючерса",
            errors=errors,
        ),
    )
    spot_trades, futures_trades = await asyncio.gather(
        _guarded(
            gateway.fetch_my_trades,
            pair.spot_symbol,
            MarketType.SPOT,
            since_ms,
            default=list[TradeRecord](),
            what=f"{pair.symbol}: история сделок спота",
            errors=errors,
        ),
        _guarded(
            gateway.fetch_my_trades,
            pair.futures_symbol,
            MarketType.FUTURES,
            since_ms,
            default=list[TradeRecord](),
            what=f"{pair.symbol}: история сделок фьючерса",
            errors=errors,
        ),
    )

    spot_vwap, spot_buys_usd, last_spot_trade = _vwap(spot_trades, LegSide.BUY, day_start)
    futures_vwap, _, last_futures_trade = _vwap(futures_trades, LegSide.SELL, day_start)

    state = PairState(
        pair=pair,
        spot_amount=spot_pos.amount if spot_pos else 0.0,
        futures_amount=futures_pos.amount if futures_pos else 0.0,
        spot_buys_today_usd=spot_buys_usd,
    )

    # Цены ног: сначала то, что отдаёт биржа, затем VWAP сделок за сутки, затем текущий рынок.
    snapshot = snapshot_of(pair) if snapshot_of is not None else None
    spot_price = (spot_pos.entry_price if spot_pos else 0.0) or spot_vwap
    futures_price = (futures_pos.entry_price if futures_pos else 0.0) or futures_vwap
    price_is_estimate = False  # True => цена не реальная цена входа, а приближение
    if spot_price <= 0 and futures_price > 0:
        spot_price = futures_price  # базовый актив тот же — цена ближе всего к цене фьючерса
        price_is_estimate = True
    if futures_price <= 0 and spot_price > 0:
        futures_price = spot_price
        price_is_estimate = True
    if snapshot is not None and min(spot_price, futures_price) <= 0:
        spot_price, futures_price = snapshot.spot.mid, snapshot.futures.mid
        price_is_estimate = True

    state.spot_notional_usd = state.spot_amount * spot_price
    state.futures_notional_usd = state.futures_amount * futures_price
    has_spot = state.spot_notional_usd >= dust_usd
    has_futures = state.futures_notional_usd >= dust_usd

    if has_spot and has_futures and spot_pos and futures_pos:
        if price_is_estimate:
            state.notes.append(
                "средняя цена входа хотя бы по одной ноге неизвестна (нет сделок за сутки) — "
                "взята текущая цена, поэтому PnL и спред входа по такой позиции приблизительные"
            )
        # Спред входа считаем по реальным ценам входа ног. Если они неизвестны — берём текущий
        # спред: иначе позиция со "спредом входа 0" тут же закрылась бы по сигналу выхода.
        if price_is_estimate and snapshot is not None:
            entry_spread = snapshot.spread_pct
        elif spot_price > 0:
            entry_spread = (futures_price - spot_price) / spot_price * 100
        else:
            entry_spread = snapshot.spread_pct if snapshot is not None else 0.0
        # Позиция принимается по меньшему ОБЪЁМУ ног (не по меньшей сумме) и округляется до
        # кванта САМОГО ГРУБОГО из двух рынков: только такой объём можно выставить и на споте,
        # и на фьючерсе, то есть ровно его и закрыть. Хвост, не влезший в квант, остаётся на
        # бирже — бот его не трогает, но сколько именно остаётся — пишет отдельно.
        common_qty = min(spot_pos.amount, futures_pos.amount)
        spot_limits = await _limits(gateway, pair.spot_symbol, MarketType.SPOT, errors)
        futures_limits = await _limits(gateway, pair.futures_symbol, MarketType.FUTURES, errors)
        coarsest_step = max(spot_limits.step, futures_limits.step)
        # Если шаг неизвестен (биржа не ответила) — оставляем как есть: лучше принять
        # позицию целиком, чем не принять вовсе; объём всё равно проверит биржа.
        pair_qty = floor_to_step(common_qty, coarsest_step) if coarsest_step > 0 else common_qty
        spot_qty = floor_to_step(pair_qty, spot_limits.step) if spot_limits.step > 0 else pair_qty
        futures_qty = (
            floor_to_step(pair_qty, futures_limits.step) if futures_limits.step > 0 else pair_qty
        )
        if spot_qty <= 0 or futures_qty <= 0:
            state.notes.append(
                f"объём ног {common_qty:.8f} меньше кванта лота одного из рынков — "
                "позиция НЕ подхвачена: закройте её вручную на бирже"
            )
        else:
            state.position = _adopt_position(
                pair=pair,
                spot_pos=spot_pos,
                futures_pos=futures_pos,
                spot_qty=spot_qty,
                futures_qty=futures_qty,
                spot_price=spot_price,
                futures_price=futures_price,
                entry_spread_pct=entry_spread,
                opened_at=last_spot_trade or last_futures_trade or day_start,
            )
            state.notes.append(
                f"позиция принята единым объёмом {spot_qty:.8f} (квант {coarsest_step:g})"
            )
        if spot_qty != futures_qty:  # бывает, если шаги не кратны друг другу
            state.notes.append(
                f"подхваченные ноги не равны: спот {spot_qty:.8f} против фьючерса "
                f"{futures_qty:.8f} (на бирже {spot_pos.amount:.8f} / {futures_pos.amount:.8f}) "
                "— хедж частичный, разницу закрывать вручную"
            )
        spot_extra = spot_pos.amount - spot_qty
        futures_extra = futures_pos.amount - futures_qty
        if spot_extra > 0 or futures_extra > 0:
            state.notes.append(
                f"без хеджа на бирже остаётся: спот {max(spot_extra, 0.0):.8f}, "
                f"фьючерс {max(futures_extra, 0.0):.8f} — этот объём меньше кванта лота "
                "или относится не к этой сделке, бот его не трогает"
            )
        if spot_pos.side != LegSide.BUY or futures_pos.side != LegSide.SELL:
            state.notes.append(
                "стороны на бирже не совпадают с направлением стратегии "
                "(ожидаются: спот-лонг + шорт фьючерса) — закроем симметрично, но проверьте вручную"
            )
        extra_spot_usd = state.spot_notional_usd - state.futures_notional_usd
        if extra_spot_usd > dust_usd:
            state.notes.append(
                f"лишний спотовый остаток ~${extra_spot_usd:.2f} без хеджа не трогаем: "
                "позиция принимается по минимальной из двух ног"
            )
    elif has_futures:
        state.blocked_reason = (
            f"фьючерс {state.futures_amount:.6f} без ответной спотовой ноги "
            f"(спот ~${state.spot_notional_usd:.2f}) — нога не захеджирована"
        )
        state.notes.append("захеджируйте спотом или закройте фьючерс вручную, затем перезапустите бота")
    elif has_spot:
        if state.spot_buys_today_usd >= dust_usd:
            state.blocked_reason = (
                f"купленный сегодня спот на ${state.spot_buys_today_usd:.2f} без шорта фьючерса — "
                "похоже на ногу арбитража, оставшуюся без хеджа после падения процесса"
            )
            state.notes.append("продайте спот или откройте шорт фьючерса вручную, затем перезапустите бота")
        else:
            state.notes.append(
                f"спотовый остаток ~${state.spot_notional_usd:.2f} куплен не этим ботом — "
                "игнорируем, пару не блокируем"
            )

    if state.blocked_reason and not cfg.trading.block_unhedged_legs:
        state.notes.append(f"trade.block_unhedged_legs=false — пару не блокируем: {state.blocked_reason}")
        state.blocked_reason = None
    return state


async def _collect_stale_orders(
    gateway: ExchangeGateway, cfg: AppConfig, errors: list[str]
) -> tuple[list[OpenOrderInfo], int]:
    """Активные ордера по рабочим символам пар; при настройке конфига — их отмена."""
    found: list[OpenOrderInfo] = []
    cancelled = 0
    for pair in cfg.trading.pairs:
        for raw_symbol, market in (
            (pair.spot_symbol, MarketType.SPOT),
            (pair.futures_symbol, MarketType.FUTURES),
        ):
            orders = await _guarded(
                gateway.fetch_open_orders,
                raw_symbol,
                market,
                default=list[OpenOrderInfo](),
                what=f"{pair.symbol}: активные ордера ({market.value})",
                errors=errors,
            )
            found.extend(orders)
            if not cfg.trading.cancel_stale_orders_on_start:
                continue
            for order in orders:
                local_errors: list[str] = []
                await _guarded(
                    gateway.cancel_order,
                    order.order_id,
                    raw_symbol,
                    market,
                    default=None,
                    what=f"отмена ордера {order.order_id} ({order.symbol})",
                    errors=local_errors,
                )
                if local_errors:
                    errors.extend(local_errors)
                    continue
                cancelled += 1
                logger.info(
                    f"отменён осиротевший ордер {order.order_id} {order.symbol} "
                    f"{order.side.value} (остаток {order.amount - order.filled:.8f})"
                )
    return found, cancelled


async def reconcile_with_exchange(
    gateway: ExchangeGateway,
    cfg: AppConfig,
    snapshot_of: SnapshotProvider | None = None,
) -> ReconciliationReport:
    """Опрашивает биржу и возвращает состояние, с которым робот должен продолжить работу.

    snapshot_of (обычно SpreadMonitor.current_snapshot) даёт текущие цены: они нужны,
    чтобы у подхваченной позиции не "нулевой" спред входа мгновенно не стал сигналом
    к закрытию. Поэтому сверку стоит вызывать уже после подписки на WebSocket.
    """
    if not cfg.trading.reconcile_on_start:
        logger.warning(
            "trading.reconcile_on_start=false — состояние с биржи не запрашивается, бот стартует "
            "с пустой памятью (риск повторяющихся входов и обнулённого суточного лимита)"
        )
        return ReconciliationReport(skipped=True)

    now = datetime.now(UTC)
    day_start = _utc_day_start(now)
    since_ms = _utc_day_start_ms(now)
    dust_usd = max(_MIN_DUST_USD, cfg.trading.position_size_usd * _DUST_FRACTION)
    errors: list[str] = []

    logger.info(
        f"Сверка состояния с биржей: пар {len(cfg.trading.pairs)}, торговый день {now:%Y-%m-%d} UTC"
    )
    pair_states = await asyncio.gather(
        *(
            _inspect_pair(gateway, pair, cfg, day_start, since_ms, dust_usd, snapshot_of, errors)
            for pair in cfg.trading.pairs
        )
    )
    stale_orders, cancelled = await _collect_stale_orders(gateway, cfg, errors)

    report = ReconciliationReport(
        pairs=list(pair_states),
        daily_usage_usd=sum(s.spot_buys_today_usd for s in pair_states),
        stale_orders=stale_orders,
        cancelled_orders=cancelled,
        errors=errors,
    )
    logger.info(
        f"Сверка завершена: подхвачено позиций {len(report.recovered_positions)}, "
        f"заблокировано пар {len(report.blocked_pairs)}, капитала использовано сегодня "
        f"${report.daily_usage_usd:.2f}, активных ордеров найдено {len(stale_orders)}"
    )
    return report


__all__ = ["PairState", "ReconciliationReport", "reconcile_with_exchange"]
