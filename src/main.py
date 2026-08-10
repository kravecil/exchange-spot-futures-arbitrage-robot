"""Точка входа в приложение."""

from __future__ import annotations

import asyncio
import signal
import sys

from src.client.exchange_factory import ExchangeFactory
from src.config import get_api_keys, load_config
from src.db.position_store import PositionStore
from src.order_manager.order_executor import OrderExecutor
from src.price_monitor.spread_analyzer import SpreadAnalyzer
from src.utils.logger import Logger


async def main() -> int:
    """Главная функция."""
    # Загрузить конфигурацию
    config = load_config()

    logger = Logger(
        name="arbitrage",
        log_dir=config.logging.log_dir,
        console=config.logging.console,
        file=config.logging.file,
    )

    logger.info("Запуск биржевого арбитража")
    logger.info(f"Биржа: {config.exchange.name}")
    logger.info(f"Режим: {'тестовый' if config.exchange.test_mode else 'реальный'}")
    logger.info(f"Порог входа: {config.threshold}%")
    logger.info(f"Дневной лимит: ${config.daily_limit}")
    logger.info(f"Пары: {', '.join(config.trading_pairs)}")

    # Создать клиент биржи
    api_key, api_secret = get_api_keys(config.exchange.name)
    exchange_client = ExchangeFactory.create_exchange(
        name=config.exchange.name,
        api_key=api_key,
        api_secret=api_secret,
        test_mode=config.exchange.test_mode,
    )

    try:
        # Инициализировать клиент
        await exchange_client.initialize()

        # Создать компоненты
        spread_analyzer = SpreadAnalyzer(exchange_client)
        order_executor = OrderExecutor(exchange_client)
        position_store = PositionStore()

        # Создать арбитраж
        from src.arbitrage.spot_futures_arb import SpotFuturesArbitrage

        arbitrage = SpotFuturesArbitrage(
            exchange_client=exchange_client,
            order_executor=order_executor,
            spread_analyzer=spread_analyzer,
            position_store=position_store,
            logger=logger,
            threshold=config.threshold,
            daily_limit=config.daily_limit,
            check_interval=config.check_interval,
        )

        # Запустить арбитраж
        loop = asyncio.get_event_loop()
        stop_event = asyncio.Event()

        def signal_handler() -> None:
            logger.info("Получен сигнал остановки")
            stop_event.set()
            # Schedule async stop task
            loop.create_task(arbitrage.stop())

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, signal_handler)

        # Запустить арбитраж
        await arbitrage.run(config.trading_pairs, stop_event)

    except KeyboardInterrupt:
        logger.info("Прервано пользователем")
    except Exception as e:
        logger.error(f"Критическая ошибка: {e}")
        return 1
    finally:
        await exchange_client.close()

    logger.info("Завершение работы")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))