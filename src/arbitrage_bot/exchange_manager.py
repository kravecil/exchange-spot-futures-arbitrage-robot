import ccxt.pro as ccxtpro
import ccxt.async_support as ccxt
from typing import Any
from loguru import logger

class ExchangeManager:
    def __init__(self, config: Any):
        self.config = config
        exchange_class = getattr(ccxtpro, config.exchange)
        
        self.ex = exchange_class({
            'apiKey': config.api_key,
            'secret': config.api_secret,
            'enableRateLimit': True,
            'options': {
                'defaultType': 'spot' # по умолчанию спот, фьючи переопределим
            }
        })
        
        if config.trading_mode == 'test':
            self.ex.set_sandbox_mode(True)
            logger.warning(f"{config.exchange} запущен в ТЕСТОВОМ режиме (Sandbox)")

    async def watch_order_book(self, symbol: str, market_type: str) -> dict[str, Any]:
        """Подписка на стакан через WebSockets"""
        if market_type == 'future':
            self.ex.options['defaultType'] = 'future'
        else:
            self.ex.options['defaultType'] = 'spot'
            
        return await self.ex.watch_order_book(symbol)

    async def chase_limit_order(self, symbol: str, side: str, amount: float, market_type: str) -> dict[str, Any]:
        """Лимитный ордер со следованием (Chase Limit Order)"""
        if market_type == 'future':
            self.ex.options['defaultType'] = 'future'
        else:
            self.ex.options['defaultType'] = 'spot'
            
        order = None
        try:
            while True:
                # Получаем текущую лучшую цену
                ticker = await self.ex.fetch_ticker(symbol)
                price = ticker['ask'] if side == 'buy' else ticker['bid']
                
                # Отменяем предыдущий неисполненный ордер, если он есть
                if order:
                    try:
                        await self.ex.cancel_order(order['id'], symbol)
                    except ccxt.OrderNotFound:
                        break # Ордер уже исполнен
                
                # Ставим лимитный ордер
                order = await self.ex.create_order(symbol, 'limit', side, amount, price)
                logger.debug(f"Chase {market_type} {side} {symbol}: поставлен ордер по цене {price}")
                
                # Ждем обновления
                import asyncio
                await asyncio.sleep(self.config.chase_update_interval_sec)
                
                # Проверяем статус
                order = await self.ex.fetch_order(order['id'], symbol)
                if order['status'] == 'closed':
                    return order
                    
        except Exception as e:
            logger.error(f"Ошибка в chase_limit_order: {e}")
            raise

    async def close(self):
        await self.ex.close()