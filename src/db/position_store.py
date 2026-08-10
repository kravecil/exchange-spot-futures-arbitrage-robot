"""Хранение позиций в SQLite базе данных."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Final

DATABASE_FILE: Final[str] = "arbitrage.db"


class PositionStore:
    """Хранилище позиций в SQLite."""

    def __init__(self, db_path: str = DATABASE_FILE) -> None:
        """Инициализировать хранилище."""
        self._db_path = db_path
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._create_tables()

    def _get_connection(self) -> sqlite3.Connection:
        """Получить соединение с базой данных."""
        return self._conn

    def _create_tables(self) -> None:
        """Создать таблицы при необходимости."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                spot_order_id TEXT,
                future_order_id TEXT,
                entry_time TIMESTAMP NOT NULL,
                exit_time TIMESTAMP,
                entry_spot_price REAL,
                entry_future_price REAL,
                exit_spot_price REAL,
                exit_future_price REAL,
                profit REAL,
                status TEXT NOT NULL DEFAULT 'open',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_limits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                traded_amount REAL NOT NULL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.commit()

    def create_position(
        self,
        symbol: str,
        spot_order_id: str | None,
        future_order_id: str | None,
        entry_spot_price: float,
        entry_future_price: float,
    ) -> int:
        """Создать новую позицию."""
        conn = self._get_connection()
        cursor = conn.cursor()

        entry_time = datetime.now(timezone.utc).isoformat()

        cursor.execute(
            """
            INSERT INTO positions 
            (symbol, spot_order_id, future_order_id, entry_time, 
             entry_spot_price, entry_future_price, status)
            VALUES (?, ?, ?, ?, ?, ?, 'open')
            """,
            (symbol, spot_order_id, future_order_id, entry_time, entry_spot_price, entry_future_price),
        )

        conn.commit()
        last_id = cursor.lastrowid
        assert last_id is not None
        return last_id

    def close_position(
        self,
        position_id: int,
        exit_spot_price: float,
        exit_future_price: float,
        profit: float,
    ) -> None:
        """Закрыть позицию."""
        conn = self._get_connection()
        cursor = conn.cursor()

        exit_time = datetime.now(timezone.utc).isoformat()

        cursor.execute(
            """
            UPDATE positions 
            SET exit_time = ?, exit_spot_price = ?, exit_future_price = ?, 
                profit = ?, status = 'closed'
            WHERE id = ?
            """,
            (exit_time, exit_spot_price, exit_future_price, profit, position_id),
        )

        conn.commit()

    def get_open_position(self, symbol: str) -> tuple | None:
        """Получить открытую позицию для символа."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id, symbol, spot_order_id, future_order_id, entry_time,
                   entry_spot_price, entry_future_price, status
            FROM positions
            WHERE symbol = ? AND status = 'open'
            LIMIT 1
            """,
            (symbol,),
        )

        return cursor.fetchone()

    def get_all_open_positions(self) -> list[tuple[object, ...]]:
        """Получить все открытые позиции."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT id, symbol, spot_order_id, future_order_id, entry_time,
                   entry_spot_price, entry_future_price, status
            FROM positions
            WHERE status = 'open'
            """
        )

        return cursor.fetchall()

    def update_daily_limit(self, date: str, amount: float) -> None:
        """Обновить лимит торговли на день."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO daily_limits (date, traded_amount)
            VALUES (?, ?)
            ON CONFLICT(date) DO UPDATE SET traded_amount = traded_amount + excluded.traded_amount
            """,
            (date, amount),
        )

        conn.commit()

    def get_daily_limit(self, date: str) -> float:
        """Получить использованный лимит на день."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT COALESCE(SUM(traded_amount), 0) FROM daily_limits
            WHERE date = ?
            """,
            (date,),
        )

        result = cursor.fetchone()
        return float(result[0]) if result else 0.0

    def close(self) -> None:
        """Закрыть соединение с базой данных."""
        if self._conn:
            self._conn.close()