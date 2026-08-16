"""Реализация ExchangeGateway для Bybit.

REST (приватные запросы: ордера, комиссии) — через ccxt.async_support.
Цены (публичные best bid/ask) — через собственное подключение по WebSocket
к каналу orderbook.1.<symbol> v5 Public API Bybit, без ccxt.pro.
"""

from __future__ import annotations

import asyncio
import contextlib
import json

import ccxt.async_support as ccxt_async
import websockets
from websockets.asyncio.client import ClientConnection

from arbitrage_bot.exchange.base import ExchangeGateway, TickerCallback
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import LegSide, MarketType, OrderFill, Ticker

logger = get_logger("exchange.bybit")

_WS_URLS = {
    True: {  # testnet
        MarketType.SPOT: "wss://stream-testnet.bybit.com/v5/public/spot",
        MarketType.FUTURES: "wss://stream-testnet.bybit.com/v5/public/linear",
    },
    False: {  # mainnet
        MarketType.SPOT: "wss://stream.bybit.com/v5/public/spot",
        MarketType.FUTURES: "wss://stream.bybit.com/v5/public/linear",
    },
}

_PING_INTERVAL_SEC = 20.0


class BybitGateway(ExchangeGateway):
    name = "bybit"

    def __init__(self, api_key: str, api_secret: str, testnet: bool) -> None:
        self._testnet = testnet
        self._rest = ccxt_async.bybit(
            {
                "apiKey": api_key,
                "secret": api_secret,
                "enableRateLimit": True,
                "options": {
                    # Bybit подписывает запрос вместе с timestamp; если системные часы
                    # рассинхронизированы с сервером биржи хотя бы на пару секунд —
                    # получаем retCode 10004 "error sign". adjustForTimeDifference
                    # заставляет ccxt подтягивать серверное время и компенсировать дрейф.
                    "adjustForTimeDifference": True,
                    "recvWindow": 10000,
                },
            }
        )
        if testnet:
            self._rest.set_sandbox_mode(True)

        self._ws_conns: dict[MarketType, ClientConnection] = {}
        self._ws_tasks: list[asyncio.Task] = []
        self._callbacks: dict[tuple[str, MarketType], list[TickerCallback]] = {}
        self._tickers: dict[tuple[str, MarketType], Ticker] = {}
        self._subscribed_topics: dict[MarketType, set[str]] = {
            MarketType.SPOT: set(),
            MarketType.FUTURES: set(),
        }

    # ------------------------------------------------------------- lifecycle

    async def connect(self) -> None:
        await self._rest.load_time_difference()  # синхронизируем локальные часы с сервером Bybit
        await self._rest.load_markets()
        logger.info(f"[bybit] REST подключен, режим: {'testnet' if self._testnet else 'mainnet'}")

    async def close(self) -> None:
        for task in self._ws_tasks:
            task.cancel()
        for task in self._ws_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for conn in self._ws_conns.values():
            with contextlib.suppress(Exception):
                await conn.close()
        with contextlib.suppress(Exception):
            await self._rest.close()
        logger.info("[bybit] Соединения закрыты")

    # --------------------------------------------------------------- market data

    def _market_symbol_id(self, symbol: str, market: MarketType) -> str:
        """symbol здесь — уже "сырой" id биржи (напр. BTCUSDT), как задано в config.yaml."""
        return symbol

    def _unified_symbol(self, raw_symbol: str, market: MarketType) -> str:
        for m in self._rest.markets.values():
            if m["id"] != raw_symbol:
                continue
            if market == MarketType.SPOT and m.get("spot"):
                return m["symbol"]
            if market == MarketType.FUTURES and m.get("swap") and m.get("linear"):
                return m["symbol"]
        raise ValueError(f"Инструмент {raw_symbol} ({market.value}) не найден среди рынков Bybit")

    async def subscribe_ticker(
        self, symbol: str, market: MarketType, callback: TickerCallback
    ) -> None:
        self._callbacks.setdefault((symbol, market), []).append(callback)

        if market not in self._ws_conns:
            task = asyncio.create_task(self._run_ws_loop(market))
            self._ws_tasks.append(task)

        topic = f"orderbook.1.{symbol}"
        self._subscribed_topics[market].add(topic)
        # если соединение уже открыто — досылаем подписку немедленно
        conn = self._ws_conns.get(market)
        if conn is not None:
            await conn.send(json.dumps({"op": "subscribe", "args": [topic]}))

    def get_last_ticker(self, symbol: str, market: MarketType) -> Ticker | None:
        return self._tickers.get((symbol, market))

    async def _run_ws_loop(self, market: MarketType) -> None:
        url = _WS_URLS[self._testnet][market]
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(url, ping_interval=None) as ws:
                    self._ws_conns[market] = ws
                    backoff = 1.0
                    topics = list(self._subscribed_topics[market])
                    if topics:
                        await ws.send(json.dumps({"op": "subscribe", "args": topics}))
                    logger.info(f"[bybit] WS ({market.value}) подключен, топики: {topics}")

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    try:
                        async for raw in ws:
                            self._handle_ws_message(market, raw)
                    finally:
                        ping_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await ping_task
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - переподключение при любой сетевой ошибке
                logger.warning(f"[bybit] WS ({market.value}) обрыв: {exc}. Реконнект через {backoff:.0f}с")
                self._ws_conns.pop(market, None)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    @staticmethod
    async def _ping_loop(ws: ClientConnection) -> None:
        while True:
            await asyncio.sleep(_PING_INTERVAL_SEC)
            await ws.send(json.dumps({"op": "ping"}))

    def _handle_ws_message(self, market: MarketType, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return

        topic = msg.get("topic")
        if not topic or not topic.startswith("orderbook."):
            return  # служебные сообщения (pong, subscribe-ack) - игнорируем

        data = msg.get("data", {})
        raw_symbol = data.get("s")
        if not raw_symbol:
            return

        key = (raw_symbol, market)
        prev = self._tickers.get(key)
        bid = prev.bid if prev else 0.0
        ask = prev.ask if prev else 0.0

        bids = data.get("b") or []
        asks = data.get("a") or []
        if bids:
            bid = float(bids[0][0])
        if asks:
            ask = float(asks[0][0])
        if bid <= 0 or ask <= 0:
            return

        ticker = Ticker(symbol=raw_symbol, market=market, bid=bid, ask=ask)
        self._tickers[key] = ticker

        for cb in self._callbacks.get(key, []):
            asyncio.ensure_future(cb(ticker))

    # --------------------------------------------------------------- orders (REST)

    async def create_limit_order(
        self, symbol: str, market: MarketType, side: LegSide, amount: float, price: float
    ) -> str:
        unified = self._unified_symbol(symbol, market)
        params: dict = {"timeInForce": "PostOnly"}
        order = await self._rest.create_order(unified, "limit", side.value, amount, price, params)
        return str(order["id"])

    async def create_market_order(
        self, symbol: str, market: MarketType, side: LegSide, amount: float
    ) -> OrderFill:
        unified = self._unified_symbol(symbol, market)
        order = await self._rest.create_order(unified, "market", side.value, amount)
        return await self._order_to_fill(unified, order, side)

    async def cancel_order(self, order_id: str, symbol: str, market: MarketType) -> None:
        unified = self._unified_symbol(symbol, market)
        with contextlib.suppress(Exception):
            await self._rest.cancel_order(order_id, unified)

    async def fetch_order_status(
        self, order_id: str, symbol: str, market: MarketType, side: LegSide
    ) -> OrderFill:
        unified = self._unified_symbol(symbol, market)
        # ccxt требует явного подтверждения, что мы осознаём ограничение Bybit:
        # fetchOrder ищет только среди последних 500 ордеров аккаунта по инструменту.
        # Для chase-ордеров это не проблема — мы всегда запрашиваем свежесозданный ордер.
        order = await self._rest.fetch_order(order_id, unified, params={"acknowledged": True})
        return await self._order_to_fill(unified, order, side)

    async def _order_to_fill(self, unified_symbol: str, order: dict, side: LegSide) -> OrderFill:
        filled = float(order.get("filled") or 0.0)
        avg_price = float(order.get("average") or order.get("price") or 0.0)
        fee = order.get("fee") or {}
        fee_cost = float(fee.get("cost") or 0.0)
        fee_currency = str(fee.get("currency") or "")
        # order["side"] от Bybit через ccxt не всегда заполнен (особенно у market-ордеров
        # сразу после исполнения) — используем сторону, которую сами запрашивали.
        return OrderFill(
            order_id=str(order["id"]),
            symbol=unified_symbol,
            side=LegSide(order["side"]) if order.get("side") else side,
            price=avg_price,
            amount=filled,
            fee=fee_cost,
            fee_currency=fee_currency,
        )

    # --------------------------------------------------------------- precision helpers

    async def price_to_precision(self, symbol: str, market: MarketType, price: float) -> float:
        unified = self._unified_symbol(symbol, market)
        return float(self._rest.price_to_precision(unified, price))

    async def amount_to_precision(self, symbol: str, market: MarketType, amount: float) -> float:
        unified = self._unified_symbol(symbol, market)
        return float(self._rest.amount_to_precision(unified, amount))

    async def min_notional(self, symbol: str, market: MarketType) -> float:
        unified = self._unified_symbol(symbol, market)
        m = self._rest.markets[unified]
        limits = m.get("limits", {}).get("cost", {})
        return float(limits.get("min") or 0.0)

    async def tick_size(self, symbol: str, market: MarketType) -> float:
        unified = self._unified_symbol(symbol, market)
        m = self._rest.markets[unified]
        precision_price = m.get("precision", {}).get("price")
        if precision_price is None:
            return 0.01
        # ccxt отдаёт либо сам тик (TICK_SIZE, напр. 0.5), либо число знаков после запятой (DECIMAL_PLACES)
        if precision_price < 1:
            return float(precision_price)
        return float(10 ** (-int(precision_price)))
