"""Информативный консольный вывод на базе rich: баннер, таблица спредов, события сделок."""

from __future__ import annotations

from datetime import UTC, datetime

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from arbitrage_bot.config import AppConfig
from arbitrage_bot.models import ArbitragePosition, SpreadSnapshot

console = Console()


def print_banner(cfg: AppConfig) -> None:
    mode = "🟢 РЕАЛЬНАЯ ТОРГОВЛЯ" if cfg.is_real_trading() else "🧪 ТЕСТОВЫЙ РЕЖИМ"
    pairs = ", ".join(p.symbol for p in cfg.trading.pairs)
    body = (
        f"[bold]Биржа:[/bold] {cfg.exchange.name} ({'testnet' if cfg.exchange.testnet else 'mainnet'})\n"
        f"[bold]Режим:[/bold] {mode}\n"
        f"[bold]Пары:[/bold] {pairs}\n"
        f"[bold]Порог входа:[/bold] {cfg.trading.entry_threshold_pct:.2f}%  "
        f"[bold]Порог выхода:[/bold] {cfg.trading.exit_threshold_pct:.2f}%\n"
        f"[bold]Размер позиции:[/bold] ${cfg.trading.position_size_usd:.2f}  "
        f"[bold]Лимит капитала/сутки:[/bold] ${cfg.trading.daily_capital_limit_usd:.2f}\n"
        f"[bold]Проверка спреда:[/bold] каждые {cfg.trading.spread_check_interval_sec}с"
    )
    console.print(Panel(body, title="⚡ Биржевой арбитраж: спот → фьючерс", border_style="cyan"))


def print_spread_table(snapshots: list[SpreadSnapshot], entry_threshold_pct: float) -> None:
    table = Table(title=f"Спред на {datetime.now(UTC).strftime('%H:%M:%S')} UTC", show_lines=False)
    table.add_column("Пара")
    table.add_column("Спот", justify="right")
    table.add_column("Фьючерс", justify="right")
    table.add_column("Спред %", justify="right")
    table.add_column("Сигнал", justify="center")

    for s in snapshots:
        signal = "—"
        style = "white"
        if s.spread_pct >= entry_threshold_pct:  # вход только при положительном спреде
            signal = "🔥 ВХОД"
            style = "bold green"
        table.add_row(
            s.pair_name,
            f"{s.spot.mid:.4f}",
            f"{s.futures.mid:.4f}",
            f"[{style}]{s.spread_pct:+.3f}%[/{style}]",
            signal,
        )
    console.print(table)


def print_position_opened(pos: ArbitragePosition) -> None:
    console.print(
        Panel(
            f"[bold]{pos.pair_name}[/bold]\n"
            f"Спот {pos.spot_leg.side.value.upper()}: {pos.spot_leg.filled_amount:.6f} @ {pos.spot_leg.avg_price:.4f}\n"
            f"Фьючерс {pos.futures_leg.side.value.upper()}: {pos.futures_leg.filled_amount:.6f} @ {pos.futures_leg.avg_price:.4f}\n"
            f"Спред входа: {pos.entry_spread_pct:+.3f}%",
            title="✅ Позиция открыта",
            border_style="green",
        )
    )


def print_position_closed(pos: ArbitragePosition) -> None:
    pnl = pos.pnl_usd or 0.0
    style = "bold green" if pnl >= 0 else "bold red"
    console.print(
        Panel(
            f"[bold]{pos.pair_name}[/bold]\n"
            f"Спред входа: {pos.entry_spread_pct:+.3f}% → выхода: {(pos.exit_spread_pct or 0):+.3f}%\n"
            f"[{style}]PnL: ${pnl:+.4f}[/{style}]",
            title="💰 Позиция закрыта",
            border_style="green" if pnl >= 0 else "red",
        )
    )


def print_daily_limit_skip(pair_name: str, used: float, limit: float) -> None:
    console.print(
        f"[yellow]⚠ {pair_name}: сигнал есть, но суточный лимит капитала исчерпан "
        f"(${used:.2f} / ${limit:.2f})[/yellow]"
    )


def print_error(message: str) -> None:
    console.print(f"[bold red]✗ {message}[/bold red]")
