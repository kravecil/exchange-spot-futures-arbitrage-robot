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
Обе ноги закрываются симметрично: продажа спота + откуп фьючерса.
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
    Leg,
    LegSide,
    MarketType,
    PositionStatus,
    SessionStats,
    SpreadSnapshot,
)
from arbitrage_bot.orders.chase_order import ChaseLimitOrderExecutor
from arbitrage_bot.strategy.reconciliation import ReconciliationReport

logger = get_logger("strategy.engine")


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

        try:
            spot_leg, futures_leg = await asyncio.gather(
                self._chaser.execute(
                    snapshot.spot.symbol, MarketType.SPOT, spot_side, self._cfg.position_size_usd
                ),
                self._chaser.execute(
                    snapshot.futures.symbol, MarketType.FUTURES, futures_side, self._cfg.position_size_usd
                ),
            )
        except Exception as exc:
            console_ui.print_error(f"Не удалось открыть позицию {snapshot.pair_name}: {exc}")
            logger.exception(f"Ошибка открытия позиции {snapshot.pair_name}")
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
        )
        self._register_usage(self._cfg.position_size_usd)
        self._open_positions[snapshot.pair_name] = position
        self._warned_pairs.discard(snapshot.pair_name)
        logger.info(
            f"Суточный лимит: ${self._used_today():.2f} из "
            f"${self._cfg.daily_capital_limit_usd:.2f} (состояние держится только в памяти)"
        )
        console_ui.print_position_opened(position)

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

        try:
            close_spot, close_futures = await asyncio.gather(
                self._chaser.execute(
                    position.spot_leg.symbol,
                    MarketType.SPOT,
                    close_spot_side,
                    position.spot_leg.filled_amount * position.spot_leg.avg_price,
                ),
                self._chaser.execute(
                    position.futures_leg.symbol,
                    MarketType.FUTURES,
                    close_futures_side,
                    position.futures_leg.filled_amount * position.futures_leg.avg_price,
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
