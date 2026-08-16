"""Хранение состояния позиций и суточного лимита капитала в SQLite (arbitrage.db).

Синхронный sqlite3 обёрнут в asyncio.to_thread, чтобы не блокировать event loop
(частота обращений низкая — на каждую сделку, а не на каждый тик цены).
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from arbitrage_bot.models import ArbitragePosition, Leg, LegSide, MarketType, PositionStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_name TEXT NOT NULL,
    status TEXT NOT NULL,
    entry_spread_pct REAL NOT NULL,
    exit_spread_pct REAL,
    spot_symbol TEXT NOT NULL,
    spot_side TEXT NOT NULL,
    spot_target_usd REAL NOT NULL,
    spot_filled_amount REAL NOT NULL DEFAULT 0,
    spot_avg_price REAL NOT NULL DEFAULT 0,
    spot_fee_usd REAL NOT NULL DEFAULT 0,
    spot_order_id TEXT,
    futures_symbol TEXT NOT NULL,
    futures_side TEXT NOT NULL,
    futures_target_usd REAL NOT NULL,
    futures_filled_amount REAL NOT NULL DEFAULT 0,
    futures_avg_price REAL NOT NULL DEFAULT 0,
    futures_fee_usd REAL NOT NULL DEFAULT 0,
    futures_order_id TEXT,
    pnl_usd REAL,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS daily_capital_usage (
    usage_date TEXT PRIMARY KEY,   -- YYYY-MM-DD в UTC
    used_usd REAL NOT NULL DEFAULT 0
);
"""


class Database:
    """Тонкая обёртка над sqlite3 для хранения позиций и суточных лимитов."""

    def __init__(self, path: str | Path = "arbitrage.db") -> None:
        self._path = str(path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)

    # ---------------------------------------------------------------- positions

    async def create_position(self, pos: ArbitragePosition) -> int:
        return await asyncio.to_thread(self._create_position_sync, pos)

    def _create_position_sync(self, pos: ArbitragePosition) -> int:
        with closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO positions (
                    pair_name, status, entry_spread_pct,
                    spot_symbol, spot_side, spot_target_usd,
                    futures_symbol, futures_side, futures_target_usd,
                    opened_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pos.pair_name,
                    pos.status.value,
                    pos.entry_spread_pct,
                    pos.spot_leg.symbol,
                    pos.spot_leg.side.value,
                    pos.spot_leg.target_usd,
                    pos.futures_leg.symbol,
                    pos.futures_leg.side.value,
                    pos.futures_leg.target_usd,
                    pos.opened_at.isoformat(),
                ),
            )
            lastrowid = cur.lastrowid
            assert lastrowid is not None
            return int(lastrowid)

    async def update_leg(self, position_id: int, market: MarketType, leg: Leg) -> None:
        await asyncio.to_thread(self._update_leg_sync, position_id, market, leg)

    def _update_leg_sync(self, position_id: int, market: MarketType, leg: Leg) -> None:
        prefix = "spot" if market == MarketType.SPOT else "futures"
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"""
                UPDATE positions SET
                    {prefix}_filled_amount = ?,
                    {prefix}_avg_price = ?,
                    {prefix}_fee_usd = ?,
                    {prefix}_order_id = ?
                WHERE id = ?
                """,
                (leg.filled_amount, leg.avg_price, leg.fee_paid_usd, leg.order_id, position_id),
            )

    async def update_status(self, position_id: int, status: PositionStatus) -> None:
        await asyncio.to_thread(self._update_status_sync, position_id, status)

    def _update_status_sync(self, position_id: int, status: PositionStatus) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE positions SET status = ? WHERE id = ?", (status.value, position_id))

    async def close_position(self, position_id: int, exit_spread_pct: float, pnl_usd: float) -> None:
        await asyncio.to_thread(self._close_position_sync, position_id, exit_spread_pct, pnl_usd)

    def _close_position_sync(self, position_id: int, exit_spread_pct: float, pnl_usd: float) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                UPDATE positions SET
                    status = ?, exit_spread_pct = ?, pnl_usd = ?, closed_at = ?
                WHERE id = ?
                """,
                (
                    PositionStatus.CLOSED.value,
                    exit_spread_pct,
                    pnl_usd,
                    datetime.now(UTC).isoformat(),
                    position_id,
                ),
            )

    async def get_open_positions(self) -> list[ArbitragePosition]:
        return await asyncio.to_thread(self._get_open_positions_sync)

    def _get_open_positions_sync(self) -> list[ArbitragePosition]:
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE status NOT IN (?, ?)",
                (PositionStatus.CLOSED.value, PositionStatus.FAILED.value),
            ).fetchall()
        return [_row_to_position(r) for r in rows]

    # ------------------------------------------------------------ daily limit

    async def get_daily_usage(self, usage_date: str) -> float:
        return await asyncio.to_thread(self._get_daily_usage_sync, usage_date)

    def _get_daily_usage_sync(self, usage_date: str) -> float:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT used_usd FROM daily_capital_usage WHERE usage_date = ?", (usage_date,)
            ).fetchone()
        return float(row["used_usd"]) if row else 0.0

    async def add_daily_usage(self, usage_date: str, amount_usd: float) -> None:
        await asyncio.to_thread(self._add_daily_usage_sync, usage_date, amount_usd)

    def _add_daily_usage_sync(self, usage_date: str, amount_usd: float) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO daily_capital_usage (usage_date, used_usd) VALUES (?, ?)
                ON CONFLICT(usage_date) DO UPDATE SET used_usd = used_usd + excluded.used_usd
                """,
                (usage_date, amount_usd),
            )


def _row_to_position(r: sqlite3.Row) -> ArbitragePosition:
    spot_leg = Leg(
        market=MarketType.SPOT,
        symbol=r["spot_symbol"],
        side=LegSide(r["spot_side"]),
        target_usd=r["spot_target_usd"],
        filled_amount=r["spot_filled_amount"],
        avg_price=r["spot_avg_price"],
        fee_paid_usd=r["spot_fee_usd"],
        order_id=r["spot_order_id"],
        done=r["spot_filled_amount"] > 0,
    )
    futures_leg = Leg(
        market=MarketType.FUTURES,
        symbol=r["futures_symbol"],
        side=LegSide(r["futures_side"]),
        target_usd=r["futures_target_usd"],
        filled_amount=r["futures_filled_amount"],
        avg_price=r["futures_avg_price"],
        fee_paid_usd=r["futures_fee_usd"],
        order_id=r["futures_order_id"],
        done=r["futures_filled_amount"] > 0,
    )
    return ArbitragePosition(
        id=r["id"],
        pair_name=r["pair_name"],
        spot_leg=spot_leg,
        futures_leg=futures_leg,
        entry_spread_pct=r["entry_spread_pct"],
        status=PositionStatus(r["status"]),
        opened_at=datetime.fromisoformat(r["opened_at"]),
        closed_at=datetime.fromisoformat(r["closed_at"]) if r["closed_at"] else None,
        exit_spread_pct=r["exit_spread_pct"],
        pnl_usd=r["pnl_usd"],
    )
