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
from arbitrage_bot.db import Database
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import (
    ArbitragePosition,
    Leg,
    LegSide,
    MarketType,
    PositionStatus,
    SpreadSnapshot,
)
from arbitrage_bot.orders.chase_order import ChaseLimitOrderExecutor

logger = get_logger("strategy.engine")


def _opposite(side: LegSide) -> LegSide:
    return LegSide.SELL if side == LegSide.BUY else LegSide.BUY


def _today_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class ArbitrageEngine:
    def __init__(
        self,
        gateway: ExchangeGateway,
        db: Database,
        trading_cfg: TradingConfig,
    ) -> None:
        self._gateway = gateway
        self._db = db
        self._cfg = trading_cfg
        self._chaser = ChaseLimitOrderExecutor(gateway, trading_cfg.chase_order)
        self._open_positions: dict[str, ArbitragePosition] = {}  # pair_name -> position
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, pair_name: str) -> asyncio.Lock:
        if pair_name not in self._locks:
            self._locks[pair_name] = asyncio.Lock()
        return self._locks[pair_name]

    async def restore_open_positions(self) -> None:
        """Подхватить позиции, оставшиеся открытыми с прошлого запуска (после рестарта)."""
        positions = await self._db.get_open_positions()
        for pos in positions:
            self._open_positions[pos.pair_name] = pos
            logger.warning(
                f"Восстановлена незакрытая позиция по {pos.pair_name} (id={pos.id}) — "
                f"проверьте её состояние на бирже вручную при необходимости"
            )

    async def on_spread(self, snapshot: SpreadSnapshot) -> None:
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

        if len(self._open_positions) >= self._cfg.max_concurrent_positions:
            return

        today = _today_utc()
        used = await self._db.get_daily_usage(today)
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
            id=None,
            pair_name=snapshot.pair_name,
            spot_leg=spot_leg,
            futures_leg=futures_leg,
            entry_spread_pct=snapshot.spread_pct,
            status=PositionStatus.OPEN,
        )
        position.id = await self._db.create_position(position)
        position_id = position.id
        await self._db.update_leg(position_id, MarketType.SPOT, spot_leg)
        await self._db.update_leg(position_id, MarketType.FUTURES, futures_leg)
        await self._db.update_status(position_id, PositionStatus.OPEN)
        await self._db.add_daily_usage(_today_utc(), self._cfg.position_size_usd)

        self._open_positions[snapshot.pair_name] = position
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
        assert position.id is not None
        await self._db.update_status(position.id, PositionStatus.CLOSING)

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

        await self._db.close_position(position.id, snapshot.spread_pct, pnl)
        position.status = PositionStatus.CLOSED
        position.exit_spread_pct = snapshot.spread_pct
        position.pnl_usd = pnl
        del self._open_positions[position.pair_name]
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
