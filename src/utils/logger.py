"""Логирование приложения."""

from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path


class UTCFormatter(logging.Formatter):
    """Форматер времени в UTC."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        """Форматировать время в UTC."""
        dt = datetime.fromtimestamp(record.created, tz=timezone.utc)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S")


class Logger:
    """Логгер с поддержкой консоли, файла или обеих."""

    def __init__(
        self,
        name: str = "arbitrage",
        log_dir: str = "logs",
        console: bool = True,
        file: bool = False,
    ) -> None:
        """Инициализировать логгер."""
        self._logger = logging.getLogger(name)
        self._logger.setLevel(logging.DEBUG)

        # Убираем старые обработчики
        self._logger.handlers.clear()

        # Форматер (UTC)
        formatter = UTCFormatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Обработчик консоли
        if console:
            console_handler = logging.StreamHandler(sys.stdout)
            console_handler.setLevel(logging.DEBUG)
            console_handler.setFormatter(formatter)
            self._logger.addHandler(console_handler)

        # Обработчик файла
        if file:
            log_path = Path(log_dir)
            log_path.mkdir(parents=True, exist_ok=True)

            # Файл с датой в UTC
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            file_handler = RotatingFileHandler(
                log_path / f"{today}.log",
                maxBytes=10 * 1024 * 1024,  # 10MB
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setLevel(logging.DEBUG)
            file_handler.setFormatter(formatter)
            self._logger.addHandler(file_handler)

    def debug(self, message: str) -> None:
        """Отладочное сообщение."""
        self._logger.debug(message)

    def info(self, message: str) -> None:
        """Информационное сообщение."""
        self._logger.info(message)

    def warning(self, message: str) -> None:
        """Предупреждение."""
        self._logger.warning(message)

    def error(self, message: str) -> None:
        """Ошибка."""
        self._logger.error(message)

    def critical(self, message: str) -> None:
        """Критическая ошибка."""
        self._logger.critical(message)