import sys
from loguru import logger
from rich.logging import RichHandler

def setup_logger(output_mode: str = "both"):
    logger.remove()
    
    format_str = "<green>{time:YYYY-MM-DD HH:mm:ss.SSS UTC}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan> - <level>{message}</level>"
    
    if output_mode in ["console", "both"]:
        logger.add(
            RichHandler(rich_tracebacks=True, markup=True, show_path=False),
            format="{message}",
            level="INFO"
        )
    
    if output_mode in ["file", "both"]:
        logger.add(
            "logs/arbitrage_{time:YYYY-MM-DD}.log",
            format=format_str,
            level="DEBUG",
            rotation="1 day",
            retention="7 days",
            encoding="utf-8"
        )
    
    return logger