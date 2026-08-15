import asyncio
from typing import Any
from loguru import logger
import database as db
from exchange_manager import ExchangeManager

class ArbitrageStrategy:
    def __init__(self, config: Any, ex_manager: ExchangeManager):
        self.config = config
        self.ex = ex_manager
        self.daily_spent: float = 0.0
        self.active_positions: dict[str, int] = {} # symbol -> pos_id

    async def run_pair(self, symbol: str):
        logger.info(f"Запуск мониторинга для {symbol}...")
        spot_task = asyncio.create_task(self.ex.watch_order_book(symbol, 'spot'))
        fut_task = asyncio.create_task(self.ex.watch_order_book(symbol, 'future'))
        
        while True:
            try:
                # Получаем стаканы (неблокирующе)
                spot_ob = await asyncio.wait_for(spot_task, timeout=1.0)
                fut_ob = await asyncio.wait_for(fut_task, timeout=1.0)
                
                spot_bid = spot_ob['bids'][0][0] if spot_ob['bids'] else 0
                spot_ask = spot_ob['asks'][0][0] if spot_ob['asks'] else 0
                fut_bid = fut_ob['bids'][0][0] if fut_ob['bids'] else 0
                fut_ask = fut_ob['asks'][0][0] if fut_ob['asks'] else 0
                
                # Спред: Покупка спота (Ask) / Продажа фьючерса (Bid)
                # Формула: ((Fut_Bid - Spot_Ask) / Spot_Ask) * 100
                spread_pct = ((fut_bid - spot_ask) / spot_ask) * 100
                
                if symbol not in self.active_positions:
                    if spread_pct >= self.config.spread_threshold_pct and self.daily_spent < self.config.daily_capital_limit_usd:
                        logger.success(f"[{symbol}] Вход в арбитраж! Спред: {spread_pct:.3f}%")
                        await self.open_legs(symbol, spot_ask, fut_bid)
                else:
                    # Условие закрытия: спред сошелся (стал меньше порога выхода)
                    # Покупка фьючерса (Ask) / Продажа спота (Bid)
                    exit_spread_pct = ((fut_ask - spot_bid) / spot_bid) * 100
                    if exit_spread_pct <= self.config.spread_exit_threshold_pct:
                        logger.info(f"[{symbol}] Выход из арбитража. Спред: {exit_spread_pct:.3f}%")
                        await self.close_legs(symbol, spot_bid, fut_ask)
                        
            except asyncio.TimeoutError:
                continue
            except Exception as e:
                logger.error(f"Ошибка в цикле {symbol}: {e}")
                await asyncio.sleep(1.0)

    async def open_legs(self, symbol: str, spot_price: float, fut_price: float):
        amount = self.config.order_volume_usd / spot_price
        try:
            # Запускаем параллельно
            spot_task = self.ex.chase_limit_order(symbol, 'buy', amount, 'spot')
            fut_task = self.ex.chase_limit_order(symbol, 'sell', amount, 'future')
            
            spot_order, fut_order = await asyncio.gather(spot_task, fut_task)
            
            pos_id = await db.save_position(symbol, spot_order['id'], fut_order['id'], spot_price, fut_price, 0.0)
            self.active_positions[symbol] = pos_id
            self.daily_spent += self.config.order_volume_usd
            logger.success(f"[{symbol}] Ноги открыты. Spot: {spot_order['average']}, Fut: {fut_order['average']}")
        except Exception as e:
            logger.error(f"Ошибка открытия ног {symbol}: {e}")

    async def close_legs(self, symbol: str, spot_price: float, fut_price: float):
        amount = self.config.order_volume_usd / spot_price
        try:
            spot_task = self.ex.chase_limit_order(symbol, 'sell', amount, 'spot')
            fut_task = self.ex.chase_limit_order(symbol, 'buy', amount, 'future')
            
            await asyncio.gather(spot_task, fut_task)
            pos_id = self.active_positions.pop(symbol)
            await db.close_position(pos_id)
            logger.success(f"[{symbol}] Ноги закрыты. Прибыль зафиксирована.")
        except Exception as e:
            logger.error(f"Ошибка закрытия ног {symbol}: {e}")