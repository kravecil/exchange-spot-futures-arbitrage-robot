"""Конфигурация проекта."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import yaml


# Пути к файлам
CONFIG_FILE: Final[Path] = Path("config.yaml")
CONFIG_EXAMPLE_FILE: Final[Path] = Path("config.yaml.example")


@dataclass
class ExchangeConfig:
    """Конфигурация биржи."""

    name: str
    test_mode: bool

    @classmethod
    def from_dict(cls, data: dict[str, bool | str]) -> ExchangeConfig:
        """Создать конфиг из словаря."""
        return cls(
            name=str(data.get("name", "bybit")),
            test_mode=bool(data.get("test_mode", True)),
        )


@dataclass
class LoggingConfig:
    """Конфигурация логирования."""

    console: bool
    file: bool
    log_dir: str

    @classmethod
    def from_dict(cls, data: dict[str, bool | str]) -> LoggingConfig:
        """Создать конфиг из словаря."""
        return cls(
            console=bool(data.get("console", True)),
            file=bool(data.get("file", False)),
            log_dir=str(data.get("log_dir", "logs")),
        )


@dataclass
class AppConfig:
    """Основная конфигурация приложения."""

    exchange: ExchangeConfig
    trading_pairs: list[str]
    threshold: float
    daily_limit: float
    check_interval: float
    logging: LoggingConfig

    @classmethod
    def from_dict(cls, data: dict) -> AppConfig:
        """Создать конфиг из словаря."""
        exchange_data = data.get("exchange", {})
        trading_pairs_data = data.get("trading_pairs", ["BTC/USDT"])
        threshold_data = data.get("threshold", 0.35)
        daily_limit_data = data.get("daily_limit", 100.0)
        check_interval_data = data.get("check_interval", 1.0)
        logging_data = data.get("logging", {})

        return cls(
            exchange=ExchangeConfig.from_dict(exchange_data),
            trading_pairs=[str(pair) for pair in trading_pairs_data],
            threshold=float(threshold_data),
            daily_limit=float(daily_limit_data),
            check_interval=float(check_interval_data),
            logging=LoggingConfig.from_dict(logging_data),
        )


def load_config() -> AppConfig:
    """Загрузить конфигурацию из YAML файла."""
    config_path = Path(CONFIG_FILE)

    if not config_path.exists():
        print(f"Ошибка: файл конфигурации не найден: {config_path}", file=sys.stderr)
        print(f"Создайте конфигурацию на основе {CONFIG_EXAMPLE_FILE}", file=sys.stderr)
        sys.exit(1)

    with open(config_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    if not isinstance(data, dict):
        raise ValueError(f"Неверный формат конфигурации: {CONFIG_FILE}")

    return AppConfig.from_dict(data)


def get_env_variable(name: str, required: bool = True) -> str | None:
    """Получить переменную окружения."""
    value = os.environ.get(name)

    if required and not value:
        print(f"Ошибка: переменная окружения не задана: {name}", file=sys.stderr)
        sys.exit(1)

    return value


def get_api_keys(exchange_name: str) -> tuple[str | None, str | None]:
    """Получить API ключи для биржи из переменных окружения."""
    prefix = exchange_name.upper()
    api_key = get_env_variable(f"{prefix}_API_KEY", required=False)
    api_secret = get_env_variable(f"{prefix}_API_SECRET", required=False)

    return api_key, api_secret