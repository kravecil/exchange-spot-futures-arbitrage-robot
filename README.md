# Биржевой арбитраж - Спот / Фьючерс

Бот для поиска и использования расхождений спреда между спотом и фьючерсом на криптовалютных биржах.

## Принцип работы

1. В реальном времени ищет расхождение спреда между фьючерсом и спотом
2. Если находит - покупает на споте и продает на фьючерсе
3. Как спред сойдется - закрывает обе ноги и получает процент прибыли

## Технические особенности

- **Язык:** Python 3.12+
- **Пакетный менеджер:** uv
- **Библиотека торговли:** CCXT
- **Подключение к биржам:** REST API (ордера) + WebSocket (цены)
- **База данных:** SQLite (арбитраж.db)
- **Логирование:** Консоль + файлы (по дням UTC)

## Установка

```bash
# Установить uv (если еще не установлен)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Клонировать репозиторий
git clone https://github.com/your-username/exchange-spot-futures-arbitrage-robot.git
cd exchange-spot-futures-arbitrage-robot

# Установить зависимости
uv sync

# Создать config.yaml на основе примера
cp config.yaml.example config.yaml
```

## Настройка

1. Отредактируйте `config.yaml`:

```yaml
exchange:
  name: bybit  # Название биржи
  test_mode: true  # true - тестовый режим, false - реальная торговля

trading_pairs:
  - BTC/USDT
  - ETH/USDT

threshold: 0.35  # Порог входа (%)
daily_limit: 100.0  # Лимит в сутки ($)
check_interval: 1.0  # Интервал проверки (сек)

logging:
  console: true
  file: true
  log_dir: logs
```

2. Установите переменные окружения для API ключей:

```bash
export BYBIT_API_KEY=ваш_api_key
export BYBIT_API_SECRET=ваш_api_secret
```

## Запуск

```bash
# Запустить в тестовом режиме
uv run src/main.py

# Или через модуль
uv run python -m src.main
```

## Поддерживаемые биржи

- **Bybit** (по умолчанию)
- Binance (планируется)
- OKX (планируется)

## Файлы проекта

```
src/
├── main.py                  # Точка входа
├── config.py                # Конфигурация
├── client/                  # Клиенты бирж
│   ├── base_client.py       # Базовый класс
│   ├── bybit_client.py      # Bybit клиент
│   └── exchange_factory.py  # Фабрика бирж
├── arbitrage/               # Логика арбитража
│   └── spot_futures_arb.py  # Основной класс
├── order_manager/           # Управление ордерами
│   └── order_executor.py    # Исполнение ордеров
├── price_monitor/           # Мониторинг цен
│   └── spread_analyzer.py   # Анализ спреда
├── db/                      # База данных
│   └── position_store.py    # SQLite хранилище
└── utils/                   # Утилиты
    └── logger.py            # Логирование
```

## Безопасность

- API ключи хранятся в переменных окружения
- `config.yaml` и `.env` добавлены в `.gitignore`
- Все чувствительные данные не попадают в репозиторий