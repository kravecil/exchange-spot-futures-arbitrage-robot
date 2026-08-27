"""Стартовая подготовка фьючерсов и проверка реалистичности объёма сделки.

Две вещи, без которых «разные объёмы на биржах» выглядят магией:

1. `prepare_futures` — плечо/маржа/режим позиции. Если бот их не задаёт, их задаёт
   биржа (у Bybit по умолчанию для нового аккаунта обычно 10x), и маржа фьючерсной
   ноги становится в разы меньше её стоимости — отсюда ощущение «фьючерс открылся
   как будто с 10-м плечом на другую сумму». Здесь настройки применяются по конфигу
   и, что важнее, СЧИТЫВАются обратно: бот дальше оперирует фактическим плечом.

2. `check_pair_sizes` — честный ответ на вопрос «а влезет ли position_size_usd в
   шаги лота обоих рынков». Делается до первой сделки, а не в момент входа, потому
   что в момент входа робот уже ничего не может изменить: он может только промолчать
   и не торговать.
"""

from __future__ import annotations

from arbitrage_bot.config import AppConfig
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import FuturesSettings, PairSizingCheck, SpreadSnapshot
from arbitrage_bot.strategy.reconciliation import SnapshotProvider
from arbitrage_bot.strategy.sizing import plan_pair_size

logger = get_logger("strategy.futures_setup")


async def prepare_futures(
    gateway: ExchangeGateway, cfg: AppConfig
) -> dict[str, FuturesSettings]:
    """Возвращает фактические настройки по каждому фьючерсному символу пар (ключ — символ из конфига)."""
    futures_cfg = cfg.trading.futures
    settings: dict[str, FuturesSettings] = {}
    for pair in cfg.trading.pairs:
        symbol = pair.futures_symbol
        try:
            if futures_cfg.apply_on_start and (
                futures_cfg.leverage
                or futures_cfg.margin_mode != "keep"
                or futures_cfg.position_mode != "keep"
            ):
                result = await gateway.apply_futures_settings(
                    symbol,
                    futures_cfg.leverage,
                    None if futures_cfg.margin_mode == "keep" else futures_cfg.margin_mode,
                    None if futures_cfg.position_mode == "keep" else futures_cfg.position_mode,
                )
            else:
                result = await gateway.fetch_futures_settings(symbol)
        except Exception as exc:  # noqa: BLE001 - настройки аккаунта не повод не запускать бота
            logger.warning(f"{symbol}: не удалось применить/прочитать настройки фьючерса: {exc}")
            continue
        if result is None:
            logger.info(
                f"{symbol}: биржа не отдаёт настройки фьючерса — бот будет работать с тем, "
                "что установлено в аккаунте (проверьте плечо в интерфейсе биржи)"
            )
            continue
        settings[symbol] = result
        logger.info(
            f"{symbol}: плечо {result.leverage or '?'}x, маржа {result.margin_mode or '?'}, "
            f"позиции {result.position_mode or '?'}"
            + (f"; {len(result.notes)} замечаний" if result.notes else "")
        )
        for note in result.notes:
            logger.warning(f"{symbol}: {note}")
    return settings


async def check_pair_sizes(
    gateway: ExchangeGateway, cfg: AppConfig, snapshot_of: SnapshotProvider | None
) -> list[PairSizingCheck]:
    """Считает, какой реальный объём встанет на обе ноги при текущем position_size_usd."""
    checks: list[PairSizingCheck] = []
    for pair in cfg.trading.pairs:
        snapshot: SpreadSnapshot | None = snapshot_of(pair) if snapshot_of else None
        if snapshot is None:
            checks.append(
                PairSizingCheck(pair.symbol, None, message="нет котировок по WebSocket — проверка позже")
            )
            continue
        plan = await plan_pair_size(
            gateway,
            pair.spot_symbol,
            pair.futures_symbol,
            cfg.trading.position_size_usd,
            snapshot.spot.ask,
            snapshot.futures.bid,
        )
        checks.append(PairSizingCheck(pair.symbol, plan))
    return checks


__all__ = ["PairSizingCheck", "check_pair_sizes", "prepare_futures"]
