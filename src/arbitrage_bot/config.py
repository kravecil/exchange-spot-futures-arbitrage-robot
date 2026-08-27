"""Загрузка конфигурации из config.yaml и переменных окружения (.env).

Чувствительные данные (ключи API) никогда не хранятся в config.yaml —
только в переменных окружения. config.yaml лежит в .gitignore,
в репозиторий коммитится только config.yaml.example.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator

from arbitrage_bot.models import TradingMode

LogMode = Literal["console", "file", "both"]


class TradingPairConfig(BaseModel):
    """Одна торговая пара: единый символ + маппинг на спот/фьючерс символы биржи."""

    symbol: str = Field(..., description="Человекочитаемое имя пары, напр. BTC/USDT")
    spot_symbol: str = Field(..., description="Символ спотового рынка на бирже, напр. BTCUSDT")
    futures_symbol: str = Field(..., description="Символ бессрочного фьючерса на бирже, напр. BTCUSDT")


class ChaseOrderConfig(BaseModel):
    """Параметры алгоритма Chase Limit Order (следование лимитного ордера за ценой)."""

    max_reprice_attempts: int = Field(20, ge=1, description="Сколько раз можно переставить ордер")
    reprice_interval_sec: float = Field(0.5, gt=0, description="Пауза между проверками цены/репрайсом")
    price_offset_ticks: int = Field(1, ge=0, description="Отступ от лучшей цены в тиках, 0 = точно по бид/аск")
    fill_timeout_sec: float = Field(30.0, gt=0, description="Общий таймаут на исполнение одной ноги")
    fallback_to_market: bool = Field(
        True, description="Если таймаут истёк — добить остаток маркет-ордером (важно для арбитража: ноги не должны расходиться)"
    )


class ExchangeConfig(BaseModel):
    name: str = Field("bybit", description="Идентификатор биржи, сейчас поддерживается: bybit")
    testnet: bool = Field(True, description="Использовать тестовую сеть биржи")


class FuturesConfig(BaseModel):
    """Настройки фьючерсной ноги. Без них плечо выбирает сама биржа (у Bybit — 10x)."""

    leverage: float | None = Field(
        10.0,
        gt=0,
        description="Плечо по фьючерсным символам, применяемое при старте. "
        "null (или 0) = не трогать настройку аккаунта биржи, только считать её и показать",
    )
    margin_mode: Literal["keep", "isolated", "cross"] = Field(
        "keep",
        description="Режим маржи: isolated / cross, либо keep — оставить как на бирже. "
        "Внимание: на unified-аккаунте Bybit это переключает режим ВСЕГО аккаунта",
    )
    position_mode: Literal["keep", "one_way", "hedge"] = Field(
        "keep",
        description="Режим позиций: one_way (хеджирование одной позицией — то, что торгует "
        "робот) / hedge / keep — не трогать. Сменить можно только когда нет открытых позиций",
    )
    apply_on_start: bool = Field(
        True, description="Применять leverage/margin_mode/position_mode к символам пар при запуске"
    )
    check_margin: bool = Field(
        True,
        description="Перед входом проверять, что свободного USDT хватает на маржу фьючерсной "
        "ноги (стоимость позиции / плечо + запас). Снимает риск «спот куплен, шорт не встал»",
    )
    margin_buffer_pct: float = Field(
        2.0, ge=0, description="Запас к расчётной марже в % (на комиссию и движение цены)"
    )

    @field_validator("leverage", mode="before")
    @classmethod
    def _zero_means_keep(cls, value: object) -> object:
        """0 / "" / null в yaml — «не менять плечо биржи», а не «плечо равно нулю»."""
        if value in (0, 0.0, "", None):
            return None
        return value


class TradingConfig(BaseModel):
    mode: TradingMode = TradingMode.TEST
    pairs: list[TradingPairConfig] = Field(default_factory=list)
    entry_threshold_pct: float = Field(0.35, gt=0, description="Порог спреда для входа, %")
    exit_threshold_pct: float = Field(0.05, ge=0, description="Спред, при котором позиция считается сошедшейся, %")
    position_size_usd: float = Field(100.0, gt=0, description="Размер одной ноги в USD")
    daily_capital_limit_usd: float = Field(100.0, gt=0, description="Лимит используемого капитала за сутки (UTC), USD")
    spread_check_interval_sec: float = Field(1.0, gt=0, description="Как часто пересчитывать спред")
    max_concurrent_positions: int = Field(3, ge=1, description="Сколько арбитражных позиций можно держать одновременно")
    taker_fee_pct: float = Field(0.055, ge=0, description="Комиссия тейкера в % (для фолбэк маркет-ордеров)")
    maker_fee_pct: float = Field(0.02, ge=0, description="Комиссия мейкера в % (для лимитных ордеров)")
    chase_order: ChaseOrderConfig = Field(default_factory=ChaseOrderConfig)

    # --- симметрия ног: главная причина «разных объёмов на споте и фьючерсе» ---
    enforce_equal_leg_volume: bool = Field(
        True,
        description="Одна и та же величина базового актива на обеих ногах: объём подбирается "
        "кратным шагу ЛОТА обоих рынков (у фьючерса он грубее, напр. 0.001 BTC против 0.000001 "
        "на споте). false = старый режим, где каждая нога округляла сама себя — из-за этого "
        "фьючерсная нога выходила меньше спотовой и часть позиции была не захеджирована",
    )
    max_leg_divergence_pct: float = Field(
        0.5,
        ge=0,
        description="Допустимое расхождение объёмов ног (от запланированного, в %). Больше — "
        "пара блокируется до ручной проверки: из-за частичных исполнений хедж мог стать кривым",
    )
    futures: FuturesConfig = Field(default_factory=FuturesConfig)

    # --- состояние: единственный источник истины — сама биржа, локальной БД нет ---
    reconcile_on_start: bool = Field(
        True,
        description="При запуске опросить биржу (позиции, сделки за сутки, активные ордера) "
        "и восстановить состояние в памяти вместо чтения локальной базы",
    )
    block_unhedged_legs: bool = Field(
        True,
        description="Если найдена «голая» нога (спот без шорта фьючерса или наоборот) — "
        "не открывать новые позиции по паре, пока расхождение не устранено вручную",
    )
    cancel_stale_orders_on_start: bool = Field(
        False,
        description="Отменять активные ордера по рабочим символам пар при запуске. "
        "По умолчанию false: ордер мог быть выставлен вручную или другим ботом на аккаунте",
    )

    @field_validator("pairs")
    @classmethod
    def _at_least_one_pair(cls, v: list[TradingPairConfig]) -> list[TradingPairConfig]:
        if not v:
            raise ValueError("В config.yaml должна быть хотя бы одна торговая пара в trading.pairs")
        return v


class LoggingConfig(BaseModel):
    mode: LogMode = "both"
    level: str = "INFO"
    file_path: str = "logs/arbitrage.log"


def _warn_about_legacy_keys(raw: dict) -> None:
    """Предупреждает, если в config.yaml осталась секция, которую код больше не читает.

    Pydantic молча игнорирует неизвестные поля, поэтому без этого предупреждения
    удалённая секция database выглядела бы так, будто она ещё на что-то влияет:
    состояние позиций больше не хранится в SQLite — оно подтягивается с биржи.
    """
    legacy = [key for key in ("database", "db", "sqlite") if key in raw]
    if legacy:
        print(
            f"[arbitrage-bot] внимание: секции {legacy} в config.yaml устарели и игнорируются: "
            "локальная база данных удалена, состояние восстанавливается запросом к бирже "
            "(trading.reconcile_on_start)",
            file=sys.stderr,
        )
    _warn_about_unknown_keys(raw, "корень конфига", set(AppConfig.model_fields))
    _warn_about_unknown_keys(raw.get("exchange"), "exchange", set(ExchangeConfig.model_fields))
    _warn_about_unknown_keys(raw.get("logging"), "logging", set(LoggingConfig.model_fields))
    _warn_about_unknown_keys(raw.get("trading"), "trading", set(TradingConfig.model_fields))
    trading_raw = raw.get("trading")
    if isinstance(trading_raw, dict):
        _warn_about_unknown_keys(
            trading_raw.get("chase_order"), "trading.chase_order", set(ChaseOrderConfig.model_fields)
        )
        _warn_about_unknown_keys(
            trading_raw.get("futures"), "trading.futures", set(FuturesConfig.model_fields)
        )
        for index, pair in enumerate(trading_raw.get("pairs") or []):
            _warn_about_unknown_keys(pair, f"trading.pairs[{index}]", set(TradingPairConfig.model_fields))


def _warn_about_unknown_keys(raw: object, section: str, known: set[str]) -> None:
    """Ловит опечатки в ключах config.yaml: pydantic их молча проигнорирует.

    Актуально именно для настроек объёма/плеча: написанный не на своём месте
    `leverage` (например, в trading, а не в trading.futures) выглядел бы работающим,
    а плечо на самом деле осталось бы биржевым.
    """
    if not isinstance(raw, dict):
        return
    unknown = sorted(str(k) for k in raw if k not in known)
    if unknown:
        print(
            f"[arbitrage-bot] внимание: в секции '{section}' конфига неизвестные ключи {unknown} — "
            "они игнорируются. Проверьте написание: настройка, попавшая в неизвестный ключ, не "
            "применяется (плечо задаётся как trading.futures.leverage, одинаковый объём ног — "
            "как trading.enforce_equal_leg_volume)",
            file=sys.stderr,
        )


class AppConfig(BaseModel):
    exchange: ExchangeConfig = Field(default_factory=ExchangeConfig)
    trading: TradingConfig
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    # Заполняются из переменных окружения, не из yaml
    api_key: str = ""
    api_secret: str = ""

    def is_real_trading(self) -> bool:
        return self.trading.mode == TradingMode.REAL and not self.exchange.testnet


def _load_api_credentials(exchange_name: str, testnet: bool) -> tuple[str, str]:
    """Читает ключи API из переменных окружения.

    Формат имён переменных: {EXCHANGE}_{TESTNET_}API_KEY / API_SECRET, например:
    BYBIT_API_KEY, BYBIT_API_SECRET, BYBIT_TESTNET_API_KEY, BYBIT_TESTNET_API_SECRET
    """
    prefix = exchange_name.upper()
    if testnet:
        key = os.getenv(f"{prefix}_TESTNET_API_KEY", "") or os.getenv(f"{prefix}_API_KEY", "")
        secret = os.getenv(f"{prefix}_TESTNET_API_SECRET", "") or os.getenv(f"{prefix}_API_SECRET", "")
    else:
        key = os.getenv(f"{prefix}_API_KEY", "")
        secret = os.getenv(f"{prefix}_API_SECRET", "")
    # Частая причина "invalid signature" у бирж — случайно скопированные пробелы,
    # переводы строк или обрамляющие кавычки в .env. Подчищаем на всякий случай.
    return key.strip().strip('"').strip("'"), secret.strip().strip('"').strip("'")


def load_config(path: str | Path = "config.yaml", env_path: str | Path = ".env") -> AppConfig:
    """Загружает config.yaml + .env и возвращает валидированный AppConfig."""
    env_file = Path(env_path)
    if env_file.exists():
        load_dotenv(env_file)
    else:
        load_dotenv()  # попробовать найти .env автоматически, без ошибки если его нет

    config_file = Path(path)
    if not config_file.exists():
        raise FileNotFoundError(
            f"Файл конфигурации {config_file} не найден. "
            f"Скопируйте config.yaml.example в config.yaml и заполните под себя."
        )

    with config_file.open("r", encoding="utf-8") as f:
        raw: dict = yaml.safe_load(f) or {}

    _warn_about_legacy_keys(raw)
    config = AppConfig.model_validate(raw)

    key, secret = _load_api_credentials(config.exchange.name, config.exchange.testnet)
    config.api_key = key
    config.api_secret = secret

    if config.is_real_trading() and (not config.api_key or not config.api_secret):
        raise RuntimeError(
            "Режим реальной торговли включён (trading.mode=real, exchange.testnet=false), "
            "но API-ключи не найдены в переменных окружения. "
            f"Задайте {config.exchange.name.upper()}_API_KEY / {config.exchange.name.upper()}_API_SECRET."
        )

    return config
