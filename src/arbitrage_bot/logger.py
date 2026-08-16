"""Настройка логирования: консоль, файл (с UTC-таймстампами) или оба варианта сразу."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from rich.logging import RichHandler

from arbitrage_bot.config import LoggingConfig

_LOG_FORMAT_FILE = "%(asctime)s.%(msecs)03dZ | %(levelname)-8s | %(name)s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(cfg: LoggingConfig) -> logging.Logger:
    """Настраивает root-логгер приложения arbitrage_bot и возвращает его."""
    logger = logging.getLogger("arbitrage_bot")
    logger.setLevel(cfg.level.upper())
    logger.handlers.clear()
    logger.propagate = False

    if cfg.mode in ("console", "both"):
        console_handler = RichHandler(
            show_time=True,
            show_path=False,
            markup=True,
            rich_tracebacks=True,
            log_time_format="[%X]",
        )
        console_handler.setLevel(cfg.level.upper())
        logger.addHandler(console_handler)

    if cfg.mode in ("file", "both"):
        file_path = Path(cfg.file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(file_path, encoding="utf-8")
        formatter = logging.Formatter(fmt=_LOG_FORMAT_FILE, datefmt=_DATE_FORMAT)
        formatter.converter = time.gmtime  # UTC-время в файле логов
        file_handler.setFormatter(formatter)
        file_handler.setLevel(cfg.level.upper())
        logger.addHandler(file_handler)

    if not logger.handlers:
        # На случай некорректного значения mode — не даём логам провалиться в никуда
        logger.addHandler(logging.StreamHandler(sys.stderr))

    return logger


def get_logger(name: str) -> logging.Logger:
    """Дочерний логгер для конкретного модуля, напр. get_logger(__name__)."""
    return logging.getLogger("arbitrage_bot").getChild(name)
