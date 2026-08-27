"""Ядро стратегии: принимает решения о входе/выходе из арбитража и управляет
жизненным циклом позиции (открытие двух ног -> удержание -> закрытие двух ног).

Стратегия ОДНОНАПРАВЛЕННАЯ: торгуем только сторону спот -> фьючерс (cash-and-carry).

Логика входа:
  - фьючерс дороже спота (spread_pct >= entry_threshold_pct, порог всегда > 0):
    покупаем спот (BUY) и одновременно продаём (шортим) фьючерс (SELL);
  - отрицательный спред (фьючерс дешевле спота) игнорируется целиком: вход в эту
    сторону потребовал бы шорта базового актива на споте (маржинальный/unified
    аккаунт), что исключено из стратегии намеренно.

Логика выхода: спред сошёлся до |spread| <= exit_threshold_pct либо ушёл в минус
(перехлестнул через ноль — для позиции спот->фьючерс это лишь увеличивает прибыль).
Обе ноги закрываются симметрично: продажа спота + откуп фьючерса (reduceOnly).

Симметрия ног (ключевое для арбитража):
  - `position_size_usd` — это НАМЕРЕНИЕ в деньгах. Биржа же принимает количество базового
    актива, кратное шагу её лота, и на споте этот шаг в 1000 раз тоньше, чем на фьючерсе
    (BTC: 0.000001 против 0.001). Поэтому объём подбирается ОДИН на обе ноги в
    strategy/sizing.py, а не округляется каждой ногой самостоятельно;
  - закрывается всегда то количество, которое реально лежит на бирже (не пересчёт из USD);
  - после открытия ноги сравниваются по объёму: расхождение больше
    trading.max_leg_divergence_pct блокирует пару (насколько удалось захеджировать —
    настолько и закрываем).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from arbitrage_bot import console_ui
from arbitrage_bot.config import TradingConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import (
    ArbitragePosition,
    FuturesSettings,
    Leg,
    LegSide,
    MarketType,
    PositionStatus,
    SessionStats,
    SpreadSnapshot,
)
from arbitrage_bot.orders.chase_order import ChaseLimitOrderExecutor
from arbitrage_bot.strategy.reconciliation import ReconciliationReport
from arbitrage_bot.strategy.sizing import SizePlan, plan_leg_size, plan_pair_size

logger = get_logger("strategy.engine")

#: Плечо, предполагаемое, если биржа не отдала фактическое (для оценки требуемой маржи).
_FALLBACK_LEVERAGE = 1.0


def _opposite(side: LegSide) -> LegSide:
    return LegSide.SELL if side == LegSide.BUY else LegSide.BUY


def _today_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class ArbitrageEngine:
    """Жизненный цикл арбитражных позиций.

    Состояние живёт только в памяти процесса: никаких локальных баз. При запуске
    оно восстанавливается запросом к бирже — см. `strategy/reconciliation.py` и
    `apply_reconciliation`, который получает результат этой сверки.
    """

    def __init__(
        self,
        gateway: ExchangeGateway,
        trading_cfg: TradingConfig,
    ) -> None:
        self._gateway = gateway
        self._cfg = trading_cfg
        self._chaser = ChaseLimitOrderExecutor(gateway, trading_cfg.chase_order)
        self._open_positions: dict[str, ArbitragePosition] = {}  # pair_name -> position
        self._closed_positions: list[ArbitragePosition] = []
        self._locks: dict[str, asyncio.Lock] = {}
        # Пары с "голой" ногой, найденные при сверке: входить заново нельзя, пока не устранено.
        self._blocked_pairs: dict[str, str] = {}
        self._warned_pairs: set[str] = set()
        # Суточное использование капитала: YYYY-MM-DD (UTC) -> USD. Ранее держалось в SQLite.
        self._daily_usage: dict[str, float] = {}
        self._position_seq: int = 0
        self._started_at: datetime = datetime.now(UTC)
        self._recovered_at_start: int = 0
        self._ticks: int = 0
        # Входы, отменённые потому, что объём не проходит лимиты биржи / не хватает маржи
        self._size_skips: int = 0
        # Плечо/маржа фьючерсных символов, полученные от биржи при старте (main.py)
        self._futures_settings: dict[str, FuturesSettings] = {}

    def _lock_for(self, pair_name: str) -> asyncio.Lock:
        if pair_name not in self._locks:
            self._locks[pair_name] = asyncio.Lock()
        return self._locks[pair_name]

    def _next_id(self) -> int:
        """Порядковый номер позиции в этом запуске (он больше никуда не записывается)."""
        self._position_seq += 1
        return self._position_seq

    # ------------------------------------------------- восстановление из данных биржи

    def apply_reconciliation(self, report: ReconciliationReport) -> None:
        """Переносит результат сверки с биржей во внутреннее состояние (замена чтения БД)."""
        if report.skipped:
            return
        self._daily_usage[_today_utc()] = report.daily_usage_usd
        for error in report.errors:
            logger.warning(f"Сверка с биржей прошла с ошибкой: {error}")
        for state in report.pairs:
            if state.blocked_reason is not None:
                self._blocked_pairs[state.pair.symbol] = state.blocked_reason
            if state.position is None:
                continue
            position = state.position
            position.id = self._next_id()
            self._open_positions[position.pair_name] = position
            self._recovered_at_start += 1
            logger.warning(
                f"Позиция восстановлена с биржи по {position.pair_name} (id={position.id}): "
                f"спот {position.spot_leg.filled_amount:.6f} @ {position.spot_leg.avg_price:.4f}, "
                f"фьючерс {position.futures_leg.filled_amount:.6f} @ {position.futures_leg.avg_price:.4f}, "
                f"спред входа {position.entry_spread_pct:+.3f}%"
            )

    def _used_today(self) -> float:
        return self._daily_usage.get(_today_utc(), 0.0)

    def _register_usage(self, amount_usd: float) -> None:
        today = _today_utc()
        self._daily_usage[today] = self._daily_usage.get(today, 0.0) + amount_usd
        # Держим не больше недели истории — только ради итогового отчёта при остановке.
        for stale_day in sorted(k for k in self._daily_usage if k != today)[:-7]:
            del self._daily_usage[stale_day]

    def session_stats(self) -> SessionStats:
        """Итоги запуска для красивого отчёта по Ctrl+C (заменяют историю в SQLite)."""
        return SessionStats(
            started_at=self._started_at,
            stopped_at=datetime.now(UTC),
            recovered_at_start=self._recovered_at_start,
            closed_positions=list(self._closed_positions),
            open_positions=list(self._open_positions.values()),
            blocked_pairs=dict(self._blocked_pairs),
            daily_usage_usd=dict(self._daily_usage),
            trading_ticks=self._ticks,
            size_skips=self._size_skips,
        )

    async def on_spread(self, snapshot: SpreadSnapshot) -> None:
        self._ticks += 1
        async with self._lock_for(snapshot.pair_name):
            existing = self._open_positions.get(snapshot.pair_name)
            if existing is not None:
                await self._maybe_close(existing, snapshot)
            else:
                await self._maybe_open(snapshot)

    # ------------------------------------------------------------------ open

    async def _maybe_open(self, snapshot: SpreadSnapshot) -> None:
        # Однонаправленная стратегия спот -> фьючерс: вход только когда фьючерс
        # ДОРОЖЕ спота не меньше чем на порог (порог всегда > 0, поэтому
        # отрицательный или нулевой спред сюда просто не проходит).
        if snapshot.spread_pct < self._cfg.entry_threshold_pct:
            return

        blocked_reason = self._blocked_pairs.get(snapshot.pair_name)
        if blocked_reason is not None:
            if snapshot.pair_name not in self._warned_pairs:
                self._warned_pairs.add(snapshot.pair_name)
                console_ui.print_blocked_pair(snapshot.pair_name, blocked_reason)
            return

        if len(self._open_positions) >= self._cfg.max_concurrent_positions:
            return

        used = self._used_today()
        if used + self._cfg.position_size_usd > self._cfg.daily_capital_limit_usd:
            console_ui.print_daily_limit_skip(
                snapshot.pair_name, used, self._cfg.daily_capital_limit_usd
            )
            return

        spot_side = LegSide.BUY       # покупаем базовый актив на споте...
        futures_side = LegSide.SELL   # ...и одновременно шортим его на фьючерсе

        logger.info(
            f"Сигнал входа {snapshot.pair_name}: спред {snapshot.spread_pct:+.3f}% "
            f"(порог {self._cfg.entry_threshold_pct}%). Спот {spot_side.value} / Фьючерс {futures_side.value}"
        )

        # ОБЪЁМ ОБЕИХ НОГ согласуется до единого количества базового актива: у фьючерса
        # шаг лота грубее (напр. 0.001 BTC против 0.000001 BTC на споте), и если каждая
        # нога округляет сама себя — фьючерсная нога выходит меньше, а часть позиции
        # остаётся не захеджированной («разные объёмы на биржах»).
        plan = await self._plan_size(snapshot, spot_side, futures_side)
        if plan is None:
            self._size_skips += 1
            return
        if not await self._margin_ok(snapshot.pair_name, plan):
            self._size_skips += 1
            return
        logger.info(f"План сделки {snapshot.pair_name}: {plan.summary()}")

        try:
            spot_leg, futures_leg = await asyncio.gather(
                self._chaser.execute(
                    snapshot.spot.symbol,
                    MarketType.SPOT,
                    spot_side,
                    plan.spot.qty,
                    plan.spot.ref_price,
                ),
                self._chaser.execute(
                    snapshot.futures.symbol,
                    MarketType.FUTURES,
                    futures_side,
                    plan.futures.qty,
                    plan.futures.ref_price,
                ),
            )
        except Exception as exc:
            console_ui.print_error(f"Не удалось открыть позицию {snapshot.pair_name}: {exc}")
            logger.exception(f"Ошибка открытия позиции {snapshot.pair_name}")
            return

        if not spot_leg.done and not futures_leg.done:
            # Исполнений нет вообще: на бирже ничего не стоит, заводить «фантомную» позицию
            # в памяти нельзя — иначе суточный лимит спишется впустую, а сверка при следующем
            # запуске не найдёт её и молча потеряет.
            logger.error(f"{snapshot.pair_name}: ни одна нога не исполнилась — позиция не открыта")
            return
        if not spot_leg.done or not futures_leg.done:
            console_ui.print_error(
                f"{snapshot.pair_name}: одна из ног не исполнилась (спот={spot_leg.done}, "
                f"фьючерс={futures_leg.done}). Требуется ручная проверка позиции на бирже!"
            )
            logger.error(f"Частичное открытие {snapshot.pair_name}, ноги рассинхронизированы")

        position = ArbitragePosition(
            id=self._next_id(),
            pair_name=snapshot.pair_name,
            spot_leg=spot_leg,
            futures_leg=futures_leg,
            entry_spread_pct=snapshot.spread_pct,
            status=PositionStatus.OPEN,
            planned_qty=plan.qty,
            leg_divergence=abs(spot_leg.filled_amount - futures_leg.filled_amount),
        )
        # В суточный лимит идёт фактическая сумма спотовой ноги, а не желаемая из конфига:
        # после округления к кванту биржи она может быть меньше.
        self._register_usage(position.spot_leg.target_usd)
        self._open_positions[snapshot.pair_name] = position
        self._warned_pairs.discard(snapshot.pair_name)
        logger.info(
            f"Суточный лимит: ${self._used_today():.2f} из "
            f"${self._cfg.daily_capital_limit_usd:.2f} (состояние держится только в памяти)"
        )
        console_ui.print_position_opened(position)
        self._check_divergence(position)

    async def _plan_size(
        self, snapshot: SpreadSnapshot, spot_side: LegSide, futures_side: LegSide
    ) -> SizePlan | None:
        """Подбирает единый для обеих ног объём; None — если под заданную сумму его найти нельзя."""
        spot_ref = snapshot.spot.ask if spot_side == LegSide.BUY else snapshot.spot.bid
        futures_ref = snapshot.futures.bid if futures_side == LegSide.SELL else snapshot.futures.ask
        target_usd = self._cfg.position_size_usd

        if self._cfg.enforce_equal_leg_volume:
            plan = await plan_pair_size(
                self._gateway,
                snapshot.spot.symbol,
                snapshot.futures.symbol,
                target_usd,
                spot_ref,
                futures_ref,
            )
        else:
            # Старое поведение: каждая нога округляется сама по себе (ноги будут разного объёма)
            spot_leg_plan = await plan_leg_size(
                self._gateway, snapshot.spot.symbol, MarketType.SPOT, target_usd, spot_ref
            )
            futures_leg_plan = await plan_leg_size(
                self._gateway, snapshot.futures.symbol, MarketType.FUTURES, target_usd, futures_ref
            )
            plan = SizePlan(requested_usd=target_usd, spot=spot_leg_plan, futures=futures_leg_plan)

        if not plan.feasible or plan.spot.qty <= 0 or plan.futures.qty <= 0:
            self._report_infeasible_size(snapshot.pair_name, plan)
            return None
        return plan

    def _report_infeasible_size(self, pair_name: str, plan: SizePlan) -> None:
        """Почему вход отменён: обычно position_size_usd меньше кванта лота фьючерса."""
        reason = plan.reason or "объём не проходит лимиты биржи"
        console_ui.print_error(f"{pair_name}: вход пропущен — {reason}")
        if plan.min_required_usd > 0:
            console_ui.print_error(
                f"   увеличьте trading.position_size_usd минимум до ${plan.min_required_usd:.2f} "
                f"(сейчас ${plan.requested_usd:.2f}): таков квант объёма/минимум суммы на одном из рынков"
            )
        logger.warning(
            f"Объём для {pair_name} не согласуется: {reason}; "
            f"минимально возможная позиция ${plan.min_required_usd:.2f}"
        )

    async def _margin_ok(self, pair_name: str, plan: SizePlan) -> bool:
        """Хватает ли свободных средств на маржу фьючерсной ноги и на покупку спота."""
        if not self._cfg.futures.check_margin:
            return True
        usable = await self._gateway.usable_collateral_usd(plan.futures.symbol, MarketType.FUTURES)
        if usable is None:
            return True  # биржа не отдала баланс — не блокируем торговлю
        leverage = self._leverage_for(plan.futures.symbol)
        required = plan.futures_notional_usd / max(leverage, 1.0)
        required *= 1.0 + self._cfg.futures.margin_buffer_pct / 100.0
        # На unified-аккаунте спотовая покупка и маржа фьючерса берутся из одного USDT.
        required += plan.spot_notional_usd
        if usable < required:
            console_ui.print_error(
                f"{pair_name}: вход пропущен — нужно ~${required:.2f} свободных средств "
                f"(маржа фьючерса ${plan.futures_notional_usd / max(leverage, 1.0):.2f} при плече "
                f"{leverage:g}x + спот-нога ${plan.spot_notional_usd:.2f}), доступно ${usable:.2f}"
            )
            logger.warning(
                f"Недостаточно средств для {pair_name}: требуется ~${required:.2f}, доступно ${usable:.2f} "
                f"(плечо {leverage:g}x; увеличьте баланс, поднимите trading.futures.leverage, "
                f"понизьте position_size_usd или отключите trading.futures.check_margin)"
            )
            return False
        return True

    def _leverage_for(self, futures_symbol: str) -> float:
        settings = self._futures_settings.get(futures_symbol)
        if settings is not None and settings.leverage:
            return float(settings.leverage)
        return _FALLBACK_LEVERAGE

    def _check_divergence(self, position: ArbitragePosition) -> None:
        """Контроль, что фактические объёмы ног всё-таки совпали (после частичных исполнений)."""
        planned = position.planned_qty or position.spot_leg.target_amount
        if planned <= 0:
            return
        divergence_pct = position.leg_divergence / planned * 100
        if divergence_pct <= self._cfg.max_leg_divergence_pct:
            return
        reason = (
            f"объёмы ног разошлись на {position.leg_divergence:.8f} ({divergence_pct:.2f}% от "
            f"запланированного): спот {position.spot_leg.filled_amount:.8f}, "
            f"фьючерс {position.futures_leg.filled_amount:.8f}"
        )
        logger.error(f"{position.pair_name}: {reason}")
        console_ui.print_error(f"{position.pair_name}: {reason} — новые входы по паре блокируются")
        if self._cfg.block_unhedged_legs:
            self._blocked_pairs[position.pair_name] = reason

    def update_futures_settings(self, settings: dict[str, FuturesSettings]) -> None:
        """Плечо/маржа, прочитанные (и выставленные) на старте: нужны для проверки маржи."""
        self._futures_settings = dict(settings)


    # ----------------------------------------------------------------- close

    async def _maybe_close(self, position: ArbitragePosition, snapshot: SpreadSnapshot) -> None:
        converged = abs(snapshot.spread_pct) <= self._cfg.exit_threshold_pct
        reversed_sign = (position.entry_spread_pct > 0) != (snapshot.spread_pct > 0)
        if not (converged or reversed_sign):
            return

        logger.info(
            f"Сигнал выхода {position.pair_name}: спред сошёлся до {snapshot.spread_pct:+.3f}% "
            f"(вход был {position.entry_spread_pct:+.3f}%)"
        )
        position.status = PositionStatus.CLOSING

        close_spot_side = _opposite(position.spot_leg.side)
        close_futures_side = _opposite(position.futures_leg.side)

        # Закрываем ПО ФАКТИЧЕСКОМУ КОЛИЧЕСТВУ базового актива каждой ноги, а не «долларовой
        # суммой входа»: цена с момента входа ушла, и пересчёт usd/price дал бы ордер другого
        # объёма — часть позиции оставалась бы висеть на бирже (или продавалась бы лишняя
        # пыль). Фьючерсное закрытие идёт с reduceOnly — оно не может перевернуть шорт в лонг.
        spot_qty = await self._closable_amount(position.spot_leg)
        futures_qty = await self._closable_amount(position.futures_leg)
        if spot_qty <= 0 or futures_qty <= 0:
            console_ui.print_error(
                f"{position.pair_name}: биржа не показывает закрываемый объём "
                f"(спот {spot_qty:.8f}, фьючерс {futures_qty:.8f}) — проверьте позицию вручную"
            )
            position.status = PositionStatus.FAILED
            return
        logger.info(
            f"Закрытие {position.pair_name}: спот {spot_qty:.8f}, фьючерс {futures_qty:.8f} "
            f"(объём ног {position.spot_leg.filled_amount:.8f}/{position.futures_leg.filled_amount:.8f})"
        )

        try:
            close_spot, close_futures = await asyncio.gather(
                self._chaser.execute(
                    position.spot_leg.symbol,
                    MarketType.SPOT,
                    close_spot_side,
                    spot_qty,
                    snapshot.spot.mid,
                ),
                self._chaser.execute(
                    position.futures_leg.symbol,
                    MarketType.FUTURES,
                    close_futures_side,
                    futures_qty,
                    snapshot.futures.mid,
                    reduce_only=True,
                ),
            )
        except Exception as exc:
            console_ui.print_error(f"Не удалось закрыть позицию {position.pair_name}: {exc}")
            logger.exception(f"Ошибка закрытия позиции {position.pair_name}")
            return

        pnl = self._compute_pnl(position, close_spot, close_futures)

        position.status = PositionStatus.CLOSED
        position.exit_spread_pct = snapshot.spread_pct
        position.pnl_usd = pnl
        position.closed_at = datetime.now(UTC)
        del self._open_positions[position.pair_name]
        self._closed_positions.append(position)
        if self._blocked_pairs.pop(position.pair_name, None) is not None:
            logger.info(f"Пара {position.pair_name} разблокирована: нога, найденная при сверке, закрыта")
        console_ui.print_position_closed(position)

    async def _closable_amount(self, leg: Leg) -> float:
        """Сколько базового актива этой ноги реально можно закрыть (запрос к бирже).

        Биржа — единственный источник истины: если позицию по ноге частично закрыли
        вручную (или нога вообще не встала), продаваемое/откупаемое количество надо брать
        с неё, а не из памяти процесса. Ошибку сети считаем «доверяем памяти»: возврат
        собственного объёма ноги лучше, чем отказ закрывать арбитраж вовсе.
        """
        try:
            position = await self._gateway.fetch_position(leg.symbol, leg.market)
        except Exception as exc:  # noqa: BLE001 - закрытие важнее, чем точность отсечки
            logger.warning(
                f"{leg.symbol} ({leg.market.value}): позиция не запрошена ({exc}), "
                f"закрываю по объёму из памяти ({leg.filled_amount:.8f})"
            )
            return leg.filled_amount
        if position is None:
            return 0.0
        return min(leg.filled_amount, position.amount)


    @staticmethod
    def _compute_pnl(position: ArbitragePosition, close_spot: Leg, close_futures: Leg) -> float:
        spot_open = position.spot_leg
        futures_open = position.futures_leg

        def leg_pnl(open_leg: Leg, close_leg: Leg) -> float:
            amount = min(open_leg.filled_amount, close_leg.filled_amount)
            if open_leg.side == LegSide.BUY:
                gross = (close_leg.avg_price - open_leg.avg_price) * amount
            else:
                gross = (open_leg.avg_price - close_leg.avg_price) * amount
            return gross

        spot_pnl = leg_pnl(spot_open, close_spot)
        futures_pnl = leg_pnl(futures_open, close_futures)
        fees = (
            spot_open.fee_paid_usd
            + futures_open.fee_paid_usd
            + close_spot.fee_paid_usd
            + close_futures.fee_paid_usd
        )
        return spot_pnl + futures_pnl - fees
