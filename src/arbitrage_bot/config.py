import os
from pathlib import Path
from typing import Any
from pydantic import BaseModel, Field
import yaml
from dotenv import load_dotenv

load_dotenv()

class Config(BaseModel):
    trading_mode: str = "test"
    exchange: str = "bybit"
    symbols: list[str]
    spread_threshold_pct: float
    spread_exit_threshold_pct: float = 0.05
    order_volume_usd: float
    daily_capital_limit_usd: float
    check_interval_sec: float = 1.0
    chase_update_interval_sec: float = 0.5
    log_output: str = "both"
    
    # Динамические поля для ключей
    api_key: str = ""
    api_secret: str = ""

def load_config(path: str = "config.yaml") -> Config:
    with open(path, "r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f)
    
    cfg = Config(**raw)
    
    exchange_upper = cfg.exchange.upper()
    mode_upper = cfg.trading_mode.upper()
    
    env_key_name = f"{exchange_upper}_API_KEY_{mode_upper}"
    env_secret_name = f"{exchange_upper}_API_SECRET_{mode_upper}"
    
    cfg.api_key = os.getenv(env_key_name, "")
    cfg.api_secret = os.getenv(env_secret_name, "")
    
    if not cfg.api_key or not cfg.api_secret:
        raise ValueError(f"Missing environment variables: {env_key_name} or {env_secret_name}")
        
    return cfg