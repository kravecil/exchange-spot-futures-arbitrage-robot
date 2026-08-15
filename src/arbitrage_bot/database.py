import aiosqlite
from datetime import datetime
from typing import Optional

DB_NAME = "arbitrage.db"

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                spot_order_id TEXT,
                futures_order_id TEXT,
                entry_spread REAL,
                status TEXT, -- OPEN, CLOSED, FAILED
                spot_entry_price REAL,
                futures_entry_price REAL,
                timestamp TEXT
            )
        """)
        await db.commit()

async def save_position(symbol: str, spot_id: str, fut_id: str, spread: float, spot_price: float, fut_price: float) -> int:
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "INSERT INTO positions (symbol, spot_order_id, futures_order_id, entry_spread, status, spot_entry_price, futures_entry_price, timestamp) VALUES (?, ?, ?, ?, 'OPEN', ?, ?, ?)",
            (symbol, spot_id, fut_id, spread, spot_price, fut_price, datetime.utcnow().isoformat())
        )
        await db.commit()
        return cursor.lastrowid

async def close_position(pos_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE positions SET status = 'CLOSED' WHERE id = ?", (pos_id,))
        await db.commit()