"""Точка входа: собирает конфиг, БД, логирование, шлюз биржи и запускает торговый цикл.

Запуск:  uv run arbitrage-bot
     или: uv run python -m arbitrage_bot.main
"""

from __future__ import annotations

import asyncio
import signal

from arbitrage_bot import console_ui
from arbitrage_bot.config import AppConfig, load_config
from arbitrage_bot.db import Database
from arbitrage_bot.exchange import get_exchange_gateway
from arbitrage_bot.exchange.base import ExchangeGateway
from arbitrage_bot.logger import get_logger, setup_logging
from arbitrage_bot.strategy.arbitrage_engine import ArbitrageEngine
from arbitrage_bot.strategy.spread_monitor import SpreadMonitor

logger = get_logger("main")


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

    db = Database(cfg.database.path)
    gateway: ExchangeGateway = get_exchange_gateway(cfg)

    await gateway.connect()
    try:
        monitor = SpreadMonitor(gateway, cfg.trading.pairs, cfg.trading.spread_check_interval_sec)
        await monitor.start_feeds()

        engine = ArbitrageEngine(gateway, db, cfg.trading)
        await engine.restore_open_positions()

        logger.info("Ожидание первых котировок по WebSocket...")
        await asyncio.sleep(2.0)  # дать вебсокетам время прислать первый снапшот стакана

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
        console_ui.console.print("[bold cyan]Бот остановлен.[/bold cyan]")


def main() -> None:
    cfg = load_config()
    try:
        asyncio.run(run(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
