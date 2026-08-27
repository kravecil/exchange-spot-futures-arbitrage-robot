"""Реализация ExchangeGateway для Bybit.

REST (приватные запросы: ордера, комиссии) — через ccxt.async_support.
Цены (публичные best bid/ask) — через собственное подключение по WebSocket
к каналу orderbook.1.<symbol> v5 Public API Bybit, без ccxt.pro.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime

import ccxt.async_support as ccxt_async
import websockets
from websockets.asyncio.client import ClientConnection

from arbitrage_bot.exchange.base import ExchangeGateway, TickerCallback
from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import (
    FuturesSettings,
    LegSide,
    MarketType,
    OpenOrderInfo,
    OrderFill,
    OrderSizeLimits,
    PositionInfo,
    Ticker,
    TradeRecord,
)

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
        # Кеши ответов биржи, которые не меняются во время торгов: расчёт объёма ног
        # ходит по этим данным на каждой попытке chase-ордера.
        self._unified_cache: dict[tuple[str, MarketType], str] = {}
        self._limits_cache: dict[tuple[str, MarketType], OrderSizeLimits] = {}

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

    def _market_id(self, symbol: str, market: MarketType) -> str:
        """Bybit-ный id инструмента (BTCUSDT) по любому написанию — его ждут прямые REST v5-запросы.

        ccxt-методы (create_order, fetch_positions, set_leverage) принимают унифицированное
        имя, а вот `privateGetV5...` — нет: с «BTC/USDT:USDT» биржа отвечает
        retCode 10001 «symbol not exist».
        """
        unified = self._unified_symbol(symbol, market)
        market_info = self._rest.markets.get(unified) or {}
        return str(market_info.get("id") or symbol)

    def _unified_symbol(self, raw_symbol: str, market: MarketType) -> str:
        cache_key = (raw_symbol, market)
        cached = self._unified_cache.get(cache_key)
        if cached is not None:
            return cached
        for m in self._rest.markets.values():
            if m["id"] != raw_symbol:
                continue
            if market == MarketType.SPOT and m.get("spot"):
                self._unified_cache[cache_key] = str(m["symbol"])
                return str(m["symbol"])
            if market == MarketType.FUTURES and m.get("swap") and m.get("linear"):
                self._unified_cache[cache_key] = str(m["symbol"])
                return str(m["symbol"])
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
        self,
        symbol: str,
        market: MarketType,
        side: LegSide,
        amount: float,
        price: float,
        reduce_only: bool = False,
    ) -> str:
        unified = self._unified_symbol(symbol, market)
        params: dict = {"timeInForce": "PostOnly"}
        if reduce_only and market == MarketType.FUTURES:
            params["reduceOnly"] = True
        try:
            order = await self._rest.create_order(unified, "limit", side.value, amount, price, params)
        except ccxt_async.InvalidOrder as exc:
            # Некоторые редакции Bybit/аккаунтов отворачивают reduceOnly в паре с PostOnly.
            # Терять из-за этого хедж хуже, чем выставить ордер без страховочного флага.
            if "reduceOnly" not in params:
                raise
            logger.warning(
                f"[bybit] {unified}: reduceOnly-ордер отклонён ({exc}), повторяю без reduceOnly"
            )
            params.pop("reduceOnly")
            order = await self._rest.create_order(unified, "limit", side.value, amount, price, params)
        return str(order["id"])

    async def create_market_order(
        self,
        symbol: str,
        market: MarketType,
        side: LegSide,
        amount: float,
        reduce_only: bool = False,
    ) -> OrderFill:
        """Добивающий маркет-ордер. amount — базовый актив (не деньги)."""
        unified = self._unified_symbol(symbol, market)
        params: dict = {}
        if reduce_only and market == MarketType.FUTURES:
            params["reduceOnly"] = True
        if market == MarketType.SPOT and side == LegSide.BUY:
            # Bybit для market BUY на споте по умолчанию ждёт в amount сумму в котировке
            # (USDT), а не количество монет. Говорим явно: у нас базовая валюта — иначе
            # «добой» остатка ноги стал бы покупкой на совсем другую сумму.
            params["createMarketBuyOrderRequiresPrice"] = False
        order = await self._rest.create_order(unified, "market", side.value, amount, None, params)
        fill = await self._order_to_fill(unified, order, side)
        if fill.amount <= 0 or fill.price <= 0:
            # Bybit подтверждает маркет-ордер асинхронно: в первом ответе filled/average
            # бывают нулевыми/пустыми. Без добора это выглядит как «нога не исполнилась»,
            # а цена ноги уходит в 0 и ломает расчёт PnL — переспрашиваем биржу.
            fill = await self._await_fill(unified, str(order["id"]), side, fill)
        return fill

    async def _await_fill(
        self, unified_symbol: str, order_id: str, side: LegSide, current: OrderFill, attempts: int = 4
    ) -> OrderFill:
        """Дожидается параметров исполнения маркет-ордера, которых не было в первом ответе."""
        fill = current
        for attempt in range(attempts):
            await asyncio.sleep(0.35 + 0.15 * attempt)
            try:
                raw = await self._rest.fetch_order(order_id, unified_symbol, params={"acknowledged": True})
            except Exception as exc:  # noqa: BLE001 - лучше неполные данные, чем падение ноги
                logger.warning(f"[bybit] {unified_symbol}: не удалось доуточнить ордер {order_id}: {exc}")
                break
            candidate = await self._order_to_fill(unified_symbol, raw, side)
            if candidate.amount > fill.amount or (candidate.price > 0 and fill.price <= 0):
                fill = candidate
            if fill.amount > 0 and fill.price > 0:
                return fill
        if fill.amount <= 0:
            logger.warning(
                f"[bybit] {unified_symbol}: ордер {order_id} не подтвердил исполнение — "
                "нога будет считаться неисполненной, проверьте позицию на бирже"
            )
        return fill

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
        avg_price = float(order.get("average") or 0.0)
        declared = float(order.get("amount") or 0.0)
        cost = float(order.get("cost") or 0.0)
        status = str(order.get("status") or "")
        # У закрытого маркет-ордера Bybit нередко отдаёт filled=0/average=None:
        # восстановим объём из заявленного, а среднюю цену — из стоимости исполнения.
        if filled <= 0 and status == "closed" and declared > 0:
            filled = declared
        if avg_price <= 0 and cost > 0 and filled > 0:
            avg_price = cost / filled
        if avg_price <= 0:
            avg_price = float(order.get("price") or 0.0)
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

    # ------------------------------------------- состояние аккаунта (REST, для сверки при старте)

    _TRADES_PAGE_SIZE = 500
    _TRADES_MAX_PAGES = 10

    async def fetch_position(self, symbol: str, market: MarketType) -> PositionInfo | None:
        unified = self._unified_symbol(symbol, market)
        if market == MarketType.FUTURES:
            return await self._fetch_deriv_position(unified)
        return await self._fetch_spot_holding(unified)

    async def _fetch_deriv_position(self, unified_symbol: str) -> PositionInfo | None:
        """Бессрочный фьючерс: биржа отдаёт и объём, и среднюю цену входа."""
        positions = await self._rest.fetch_positions([unified_symbol])
        for p in positions or []:
            contracts = float(p.get("contracts") or 0.0)
            if contracts <= 0:
                continue
            contract_size = float(p.get("contractSize") or 1.0)
            amount = contracts * contract_size
            entry_price = float(p.get("entryPrice") or 0.0)
            notional = float(p.get("notional") or 0.0)
            raw_side = str(p.get("side") or "").lower()
            # Bybit в режиме one-way может не отдавать side — тогда знак выводим из объёма
            side = LegSide.SELL if raw_side == "short" else LegSide.BUY
            return PositionInfo(
                symbol=unified_symbol,
                market=MarketType.FUTURES,
                side=side,
                amount=amount,
                entry_price=entry_price,
                notional_usd=notional if notional > 0 else amount * entry_price,
            )
        return None

    async def _fetch_spot_holding(self, unified_symbol: str) -> PositionInfo | None:
        """Спот: позиции как отдельной сущности нет — это остаток базового актива на балансе."""
        market_info = self._rest.markets.get(unified_symbol) or {}
        base = str(market_info.get("base") or "")
        if not base:
            return None
        balance = await self._rest.fetch_balance()
        asset = balance.get(base) or {}
        total = float(asset.get("total") or 0.0)
        if total <= 0:
            return None
        return PositionInfo(
            symbol=unified_symbol,
            market=MarketType.SPOT,
            side=LegSide.BUY,
            amount=total,
            entry_price=0.0,  # цену входа отдаёт только история сделок — см. fetch_my_trades
            notional_usd=0.0,
        )

    async def fetch_open_orders(self, symbol: str, market: MarketType) -> list[OpenOrderInfo]:
        unified = self._unified_symbol(symbol, market)
        raw_orders = await self._rest.fetch_open_orders(unified)
        result: list[OpenOrderInfo] = []
        for o in raw_orders or []:
            raw_side = str(o.get("side") or "").lower()
            result.append(
                OpenOrderInfo(
                    symbol=unified,
                    market=market,
                    order_id=str(o["id"]),
                    side=LegSide(raw_side) if raw_side in ("buy", "sell") else LegSide.BUY,
                    amount=float(o.get("amount") or 0.0),
                    filled=float(o.get("filled") or 0.0),
                )
            )
        return result

    async def fetch_my_trades(
        self, symbol: str, market: MarketType, since_ms: int | None = None
    ) -> list[TradeRecord]:
        """История исполнений с постраничной подгрузкой (Bybit отдаёт не больше страницы за запрос)."""
        unified = self._unified_symbol(symbol, market)
        records: list[TradeRecord] = []
        since = since_ms
        for _ in range(self._TRADES_MAX_PAGES):
            batch = await self._rest.fetch_my_trades(unified, since, self._TRADES_PAGE_SIZE)
            if not batch:
                break
            page = sorted(
                (self._trade_to_record(unified, market, t) for t in batch),
                key=lambda r: r.timestamp,
            )
            records.extend(page)
            newest_ms = int(page[-1].timestamp.timestamp() * 1000)
            if len(batch) < self._TRADES_PAGE_SIZE or newest_ms <= (since or 0):
                break
            since = newest_ms + 1
        return records

    @staticmethod
    def _trade_to_record(unified_symbol: str, market: MarketType, t: dict) -> TradeRecord:
        amount = float(t.get("amount") or 0.0)
        price = float(t.get("price") or 0.0)
        cost = t.get("cost")
        fee = t.get("fee") or {}
        fee_usd = float(fee.get("cost") or 0.0)
        if fee_usd == 0.0:
            fee_usd = sum(float(f.get("cost") or 0.0) for f in (t.get("fees") or []))
        raw_side = str(t.get("side") or "").lower()
        ts_ms = t.get("timestamp")
        return TradeRecord(
            trade_id=str(t.get("id") or ""),
            symbol=unified_symbol,
            market=market,
            side=LegSide(raw_side) if raw_side in ("buy", "sell") else LegSide.BUY,
            amount=amount,
            price=price,
            cost_usd=float(cost) if cost else amount * price,
            fee_usd=fee_usd,
            timestamp=(
                datetime.fromtimestamp(int(ts_ms) / 1000, UTC)
                if ts_ms
                else datetime.now(UTC)
            ),
        )

    # --------------------------------------------------------------- precision helpers

    async def price_to_precision(self, symbol: str, market: MarketType, price: float) -> float:
        unified = self._unified_symbol(symbol, market)
        return float(self._rest.price_to_precision(unified, price))

    async def amount_to_precision(self, symbol: str, market: MarketType, amount: float) -> float:
        unified = self._unified_symbol(symbol, market)
        safe = (await self.order_size_limits(symbol, market)).floor(amount)
        if safe <= 0:
            return 0.0
        return float(self._rest.amount_to_precision(unified, safe))

    async def order_size_limits(self, symbol: str, market: MarketType) -> OrderSizeLimits:
        """Шаг лота и минимумы инструмента — из `info.lotSizeFilter` (сырой ответ Bybit v5).

        Приоритет: сырой лот-фильтр биржи, затем унифицированные поля ccxt. Это важно:
        у линейных перпетуалов ccxt не кладёт `minNotionalValue` (=5 USDT) в limits.cost,
        а именно он вместе с `qtyStep` (0.001 BTC) определяет, какой объём фьючерсной
        ноги вообще возможен — см. strategy/sizing.py.
        """
        cache_key = (symbol, market)
        cached = self._limits_cache.get(cache_key)
        if cached is not None:
            return cached

        unified = self._unified_symbol(symbol, market)
        m = self._rest.markets[unified]
        precision = m.get("precision", {}) or {}
        amount_limits = (m.get("limits", {}) or {}).get("amount", {}) or {}
        cost_limits = (m.get("limits", {}) or {}).get("cost", {}) or {}
        lot: dict = (m.get("info", {}) or {}).get("lotSizeFilter", {}) or {}

        step = _first_number(lot.get("qtyStep"), lot.get("basePrecision"), precision.get("amount"))
        min_amount = _first_number(
            lot.get("minOrderQty"), lot.get("minTradingQty"), amount_limits.get("min"), step
        )
        max_amount = _first_number(lot.get("maxOrderQty"), amount_limits.get("max"))
        min_notional = _first_number(
            lot.get("minNotionalValue"), lot.get("minOrderAmt"), cost_limits.get("min")
        )
        limits = OrderSizeLimits(
            symbol=unified,
            market=market,
            step=step,
            min_amount=min_amount,
            max_amount=max_amount,
            min_notional_usd=min_notional,
        )
        self._limits_cache[cache_key] = limits
        return limits

    async def load_markets(self) -> None:
        """Подтягивает список рынков (нужен для шагов лота, плеча и настроек фьючерсов)."""
        await self._rest.load_markets()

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

    # -------------------------------------------- настройки фьючерсов (плечо, маржа, режим)

    async def fetch_futures_settings(self, symbol: str) -> FuturesSettings | None:
        """Что биржа думает об этом фьючерсном символе: плечо, маржа, режим позиции.

        /v5/position/list отдаёт строку позиции (в т.ч. нулевую) с полями leverage,
        marginMode, positionIdx — это и есть честный ответ на вопрос «почему фьючерс
        открылся не на ту сумму и с таким плечом».
        """
        unified = self._unified_symbol(symbol, MarketType.FUTURES)
        # /v5/position/list — прямой запрос биржи, ей нужен родной id (BTCUSDT), а не ccxt-имя
        request = await self._rest.privateGetV5PositionList(
            {"category": "linear", "symbol": self._market_id(symbol, MarketType.FUTURES)}
        )
        entries = ((request or {}).get("result", {}) or {}).get("list") or []
        if not entries:
            logger.debug(f"[bybit] {unified}: биржа не вернула настроек позиции (пустой список)")
            return None
        info = entries[0].get("info") or entries[0]
        leverage = _first_number(info.get("leverage"))
        margin_mode = _margin_mode_name(info)
        idx_raw = info.get("positionIdx")
        position_mode = None if idx_raw is None else ("one_way" if _first_number(idx_raw) == 0 else "hedge")
        return FuturesSettings(
            symbol=unified,
            leverage=leverage if leverage > 0 else None,
            margin_mode=margin_mode,
            position_mode=position_mode,
        )

    async def apply_futures_settings(
        self,
        symbol: str,
        leverage: float | None,
        margin_mode: str | None,
        position_mode: str | None,
    ) -> FuturesSettings | None:
        """Выставляет плечо/маржу/режим позиции; возвращает то, что получилось по факту.

        Best-effort: Bybit отказывает, если по символу уже есть позиция или ордера
        (плечо при открытой позиции не меняется). Отказ не останавливает бота, но
        попадает в `FuturesSettings.notes` и в лог — работать бот будет с тем плечом,
        которое реально стоит на бирже, и именно его учитывает в проверке маржи.
        """
        unified = self._unified_symbol(symbol, MarketType.FUTURES)
        notes: list[str] = []
        if position_mode in ("one_way", "hedge"):
            try:
                await self._rest.set_position_mode(position_mode == "hedge", unified)
                logger.info(f"[bybit] {unified}: режим позиции → {position_mode}")
            except Exception as exc:  # noqa: BLE001 - настройка аккаунта, а не торговый поток
                notes.append(f"режим позиции '{position_mode}' не применён: {_short_error(exc)}")
        if margin_mode in ("isolated", "cross"):
            try:
                await self._rest.set_margin_mode(margin_mode, unified)
                logger.info(f"[bybit] {unified}: режим маржи → {margin_mode}")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"режим маржи '{margin_mode}' не применён: {_short_error(exc)}")
        if leverage:
            try:
                await self._rest.set_leverage(leverage, unified)
                logger.info(f"[bybit] {unified}: плечо → {leverage:g}x")
            except Exception as exc:  # noqa: BLE001 - типично: «нельзя при открытой позиции»
                if _is_noop_leverage_error(exc):
                    # 110043 "leverage not modified": плечо уже ровно такое, как в конфиге
                    logger.info(f"[bybit] {unified}: плечо уже {leverage:g}x — менять не нужно")
                else:
                    notes.append(f"плечо {leverage:g}x не применено: {_short_error(exc)}")

        settings = await self.fetch_futures_settings(symbol)
        if settings is None:
            return FuturesSettings(symbol=unified, notes=tuple(notes))
        settings.notes = tuple(notes)
        return settings

    async def usable_collateral_usd(self, symbol: str, market: MarketType) -> float | None:
        """Свободный USDT, из которого биржа возьмёт маржу (проверка перед входом)."""
        unified = self._unified_symbol(symbol, market)
        quote = str((self._rest.markets.get(unified) or {}).get("quote") or "USDT")
        try:
            balance = await self._rest.fetch_balance()
        except Exception as exc:  # noqa: BLE001 - отсутствие баланса не должно ронать цикл
            logger.warning(f"[bybit] баланс не запрошен ({exc}) — проверка маржи пропущена")
            return None
        asset = balance.get(quote) or {}
        free = asset.get("free")
        if free is not None:
            return float(free)
        total, used = asset.get("total"), asset.get("used")
        if total is not None and used is not None:
            return float(total) - float(used)
        return float(total) if total is not None else None


_MARGIN_MODE_NAMES = {
    "isolated": "isolated",
    "isolated_margin": "isolated",
    "cross": "cross",
    "regular_margin": "cross",
    "portfolio": "portfolio",
    "portfolio_margin": "portfolio",
}


def _short_error(exc: Exception, limit: int = 140) -> str:
    """Ответ биржи в одну строку и без хвоста: JSON у Bybit длинный, а важен retMsg."""
    text = " ".join(str(exc).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _is_noop_leverage_error(exc: Exception) -> bool:
    """Bybit отдаёт retCode 110043 «leverage not modified», если плечо уже такое, как просят.

    Это не ошибка конфигурации: означать должно ровно одно — желаемое плечо уже стоит.
    """
    text = str(exc)
    return "leverage not modified" in text or "110043" in text


def _margin_mode_name(info: dict) -> str | None:
    """marginMode у unified-аккаунта и tradeMode у классического — к одному виду."""
    raw = str(info.get("marginMode") or "").lower()
    if raw:
        return _MARGIN_MODE_NAMES.get(raw, raw)
    trade_mode = info.get("tradeMode")
    if trade_mode is not None:
        return "isolated" if _first_number(trade_mode) == 1 else "cross"
    return None


def _first_number(*values: object) -> float:
    """Первое приватное к float значение (Bybit отдаёт числа строками, '' — не число)."""
    for value in values:
        if value is None or value == "" or isinstance(value, bool):
            continue
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
    return 0.0

