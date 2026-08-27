"""Точка входа: собирает конфиг, логирование и шлюз биржи, сверяет состояние с биржей
и запускает торговый цикл. Локальной базы нет — состояние живёт в памяти процесса.

Запуск:  uv run arbitrage-bot
     или: uv run python -m arbitrage_bot.main
"""

from __future__ import annotations

import asyncio
import signal

import ccxt

from arbitrage_bot import console_ui
from arbitrage_bot.config import AppConfig, load_config
from arbitrage_bot.exchange import get_exchange_gateway
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger, setup_logging
from arbitrage_bot.strategy.arbitrage_engine import ArbitrageEngine
from arbitrage_bot.strategy.futures_setup import check_pair_sizes, prepare_futures
from arbitrage_bot.strategy.reconciliation import reconcile_with_exchange
from arbitrage_bot.strategy.spread_monitor import SpreadMonitor

logger = get_logger("main")

#: Сколько секунд ждём первые стаканы по WebSocket перед сверкой с биржей: текущие цены
#: нужны, чтобы корректно оценить спред входа у позиций, подхваченных с биржи.
_FIRST_TICKS_WAIT_SEC = 2.0


async def _print_loop(monitor: SpreadMonitor, cfg: AppConfig) -> None:
    """Отдельный лёгкий цикл, который просто периодически рисует таблицу спредов в консоли."""
    while True:
        snapshots = [s for p in cfg.trading.pairs if (s := monitor.current_snapshot(p)) is not None]
        if snapshots:
            console_ui.print_spread_table(snapshots, cfg.trading.entry_threshold_pct)
        await asyncio.sleep(max(cfg.trading.spread_check_interval_sec, 2.0))


async def run(cfg: AppConfig) -> None:
    setup_logging(cfg.logging)
    console_ui.print_banner(cfg)

    engine: ArbitrageEngine | None = None  # состояние — только в памяти, никакой локальной БД
    gateway: ExchangeGateway = get_exchange_gateway(cfg)

    try:
        await gateway.connect()
    except ccxt.AuthenticationError as exc:
        console_ui.print_error(
            "Bybit отклонил ключи API (ошибка подписи/аутентификации).\n"
            "Частые причины:\n"
            "  1) Ключи сгенерированы не в том окружении: для exchange.testnet=true нужны ключи "
            "с https://testnet.bybit.com, а не с основного сайта bybit.com, и наоборот.\n"
            "  2) В .env лишние пробелы/кавычки/перенос строки вокруг значения ключа.\n"
            "  3) Системные часы сильно разъехались с сервером Bybit (проверьте: timedatectl / ntp).\n"
            "  4) У ключа нет прав на торговлю (Trade) в настройках API на Bybit.\n"
            f"Исходная ошибка: {exc}"
        )
        return
    try:
        monitor = SpreadMonitor(gateway, cfg.trading.pairs, cfg.trading.spread_check_interval_sec)
        await monitor.start_feeds()

        engine = ArbitrageEngine(gateway, cfg.trading)

        logger.info("Ожидание первых котировок по WebSocket...")
        await asyncio.sleep(_FIRST_TICKS_WAIT_SEC)  # дать вебсокетам прислать первый снапшот стакана

        # Плечо/маржа фьючерсов: применяем то, что задано в конфиге, и читаем то, что
        # на бирже по факту (дальше от этого зависит проверка маржи перед входом).
        futures_settings = await prepare_futures(gateway, cfg)
        engine.update_futures_settings(futures_settings)
        console_ui.print_futures_settings(cfg, futures_settings)
        # Сразу честно говорим, какой объём реально встанет на обе ноги при текущем
        # position_size_usd: у фьючерса шаг лота грубее, чем у спота.
        console_ui.print_sizing_checks(await check_pair_sizes(gateway, cfg, monitor.current_snapshot))

        # Единственный источник состояния — биржа: позиции, остатки и сделки за сутки
        # подтягиваются запросом при каждом запуске (см. strategy/reconciliation.py).
        report = await reconcile_with_exchange(gateway, cfg, monitor.current_snapshot)
        engine.apply_reconciliation(report)
        console_ui.print_reconciliation(report)

        stop_event = asyncio.Event()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with_handler = True
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                with_handler = False  # Windows
            if not with_handler:
                break

        tasks = [
            asyncio.create_task(monitor.run(engine.on_spread), name="spread_monitor"),
            asyncio.create_task(_print_loop(monitor, cfg), name="console_print"),
        ]

        await stop_event.wait()
        logger.info("Получен сигнал остановки, завершаем работу...")
        monitor.stop()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
    finally:
        await gateway.close()
        if engine is not None:
            console_ui.print_session_stats(engine.session_stats())
        console_ui.console.print("[bold cyan]Бот остановлен.[/bold cyan]")


def main() -> None:
    cfg = load_config()
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
