import asyncio
from config import load_config
from logger import setup_logger
from exchange_manager import ExchangeManager
from strategy import ArbitrageStrategy
import database as db

async def main():
    # Загрузка конфигурации
    cfg = load_config("config.yaml")
    log = setup_logger(cfg.log_output)
    
    log.info("=== Запуск Биржевого Арбитражного Бота ===")
    log.info(f"Биржа: {cfg.exchange} | Режим: {cfg.trading_mode}")
    
    # Инициализация БД и Биржи
    await db.init_db()
    ex_manager = ExchangeManager(cfg)
    strategy = ArbitrageStrategy(cfg, ex_manager)
    
    # Запуск мониторинга всех пар из конфига
    tasks = [strategy.run_pair(symbol) for symbol in cfg.symbols]
    
    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        log.warning("Остановка бота пользователем...")
    finally:
        await ex_manager.close()

if __name__ == "__main__":
    asyncio.run(main())