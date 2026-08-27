"""Информативный консольный вывод на базе rich: баннер, таблица спредов, события сделок."""

from __future__ import annotations

from datetime import UTC, datetime

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from arbitrage_bot.config import AppConfig
from arbitrage_bot.models import (
    ArbitragePosition,
    FuturesSettings,
    PairSizingCheck,
    SessionStats,
    SpreadSnapshot,
)
from arbitrage_bot.strategy.reconciliation import ReconciliationReport

console = Console()


def print_banner(cfg: AppConfig) -> None:
    mode = "🟢 РЕАЛЬНАЯ ТОРГОВЛЯ" if cfg.is_real_trading() else "🧪 ТЕСТОВЫЙ РЕЖИМ"
    pairs = ", ".join(p.symbol for p in cfg.trading.pairs)
    state_source = (
        "подтягивается с биржи при старте (локальной БД нет)"
        if cfg.trading.reconcile_on_start
        else "только память процесса (сверка с биржей отключена)"
    )
    legs_policy = (
        "объём ног равный (подбор под шаг лота обоих рынков)"
        if cfg.trading.enforce_equal_leg_volume
        else "[red]ОБЪЁМ НОГ НЕ СОГЛАСУЕТСЯ (trading.enforce_equal_leg_volume=false)[/]"
    )
    leverage = f"{cfg.trading.futures.leverage:g}x" if cfg.trading.futures.leverage else "биржевое"
    body = (
        f"[bold]Биржа:[/bold] {cfg.exchange.name} ({'testnet' if cfg.exchange.testnet else 'mainnet'})\n"
        f"[bold]Режим:[/bold] {mode}\n"
        f"[bold]Пары:[/bold] {pairs}\n"
        f"[bold]Порог входа:[/bold] {cfg.trading.entry_threshold_pct:.2f}%  "
        f"[bold]Порог выхода:[/bold] {cfg.trading.exit_threshold_pct:.2f}%\n"
        f"[bold]Размер позиции:[/bold] ${cfg.trading.position_size_usd:.2f}  "
        f"[bold]Лимит капитала/сутки:[/bold] ${cfg.trading.daily_capital_limit_usd:.2f}\n"
        f"[bold]Плечо фьючерса:[/bold] {leverage}  [bold]Ноги:[/bold] {legs_policy}\n"
        f"[bold]Проверка спреда:[/bold] каждые {cfg.trading.spread_check_interval_sec}с\n"
        f"[bold]Состояние:[/bold] {state_source}"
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
    body = (
        f"[bold]{pos.pair_name}[/bold]\n"
        f"Спот {pos.spot_leg.side.value.upper()}: {pos.spot_leg.filled_amount:.8f} "
        f"@ {pos.spot_leg.avg_price:.4f} (~${pos.spot_leg.filled_amount * pos.spot_leg.avg_price:.2f})\n"
        f"Фьючерс {pos.futures_leg.side.value.upper()}: {pos.futures_leg.filled_amount:.8f} "
        f"@ {pos.futures_leg.avg_price:.4f} (~${pos.futures_leg.filled_amount * pos.futures_leg.avg_price:.2f})\n"
        f"Единый объём ног: {pos.planned_qty or pos.spot_leg.filled_amount:.8f}"
    )
    if pos.leg_divergence > 0:
        body += f"\n[yellow]расхождение объёмов ног: {pos.leg_divergence:.8f}[/yellow]"
    console.print(
        Panel(
            body + f"\nСпред входа: {pos.entry_spread_pct:+.3f}%",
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


def print_blocked_pair(pair_name: str, reason: str) -> None:
    """Пара заблокирована после сверки с биржей: найдена нога без хеджа."""
    console.print(
        f"[red]⛔ {pair_name}: вход запрещён — {reason}[/red]\n"
        "   [dim]устраните расхождение на бирже вручную и перезапустите бота "
        "(или выключите trading.block_unhedged_legs)[/dim]"
    )


def print_futures_settings(cfg: AppConfig, settings: dict[str, FuturesSettings]) -> None:
    """Плечо/маржа фьючерсов: заданное в конфиге и то, что биржа подтвердила своим ответом."""
    futures_cfg = cfg.trading.futures
    if not settings:
        console.print(
            "[yellow]Биржа не вернула настройки фьючерсов (плечо/маржа) — проверьте их в "
            "интерфейсе биржи: от них зависит, какая маржа нужна фьючерсной ноге[/yellow]"
        )
        return
    table = Table(title="Фьючерсная нога: настройки аккаунта (после применения конфига)", show_lines=False)
    table.add_column("Символ")
    table.add_column("Плечо", justify="right")
    table.add_column("Запрошено", justify="right")
    table.add_column("Маржа", justify="right")
    table.add_column("Позиции", justify="right")
    table.add_column("Замечания")
    for symbol, s in settings.items():
        requested = f"{futures_cfg.leverage:g}x" if futures_cfg.leverage else "не менять"
        notes = "; ".join(s.notes) or ""
        table.add_row(
            symbol,
            f"[bold]{s.leverage:g}x[/]" if s.leverage else "[dim]неизвестно[/]",
            requested,
            s.margin_mode or "?",
            s.position_mode or "?",
            f"[yellow]{notes}[/]" if notes else "",
        )
    console.print(table)
    if any(s.notes for s in settings.values()):
        console.print(
            "[dim]плечо нельзя менять, пока по символу есть открытая позиция/ордера — бот "
            "продолжает работать с фактическим плечом биржи и учитывает его в проверке маржи[/dim]"
        )


def print_sizing_checks(checks: list[PairSizingCheck]) -> None:
    """Какой ОБЩИЙ объём встанет на споте и фьючерсе при текущем position_size_usd."""
    table = Table(
        title="Проверка объёма ног по лимитам биржи (spot lot step vs futures lot step)",
        show_lines=False,
    )
    table.add_column("Пара")
    table.add_column("Запрошено", justify="right")
    table.add_column("Единый объём", justify="right")
    table.add_column("Спот", justify="right")
    table.add_column("Фьючерс", justify="right")
    table.add_column("Шаг лота (спот / фьючерс)", justify="right")
    table.add_column("Вердикт")
    problems: list[str] = []
    for check in checks:
        plan = check.plan
        if plan is None:
            table.add_row(check.pair_name, "-", "-", "-", "-", "-", f"[yellow]{check.message}[/]")
            continue
        verdict = (
            "[green]ноги равны[/]"
            if check.ok and plan.divergence == 0
            else "[red]объём не согласуется[/]"
        )
        table.add_row(
            check.pair_name,
            f"${plan.requested_usd:.2f}",
            f"{plan.qty:.8f}",
            f"${plan.spot_notional_usd:.2f}",
            f"${plan.futures_notional_usd:.2f}",
            f"{plan.spot.limits.step:g} / {plan.futures.limits.step:g}",
            verdict,
        )
        if not check.ok:
            problems.append(
                f"{check.pair_name}: {plan.reason or 'объём меньше кванта лота'} — "
                f"минимальный trading.position_size_usd = ${plan.min_required_usd:.2f}"
            )
        elif plan.spot_notional_usd < plan.requested_usd * 0.98:
            problems.append(
                f"{check.pair_name}: из-за шага лота фьючерса реальная сделка "
                f"${min(plan.spot_notional_usd, plan.futures_notional_usd):.2f} вместо "
                f"${plan.requested_usd:.2f} (ноги при этом равны). Хотите ровно ${plan.requested_usd:.0f} — "
                f"ставьте position_size_usd кратным {plan.step:g} × цене ≈ "
                f"${plan.step * (plan.spot.ref_price or plan.futures.ref_price):.2f}"
            )
    console.print(table)
    for problem in problems:
        console.print(f"[yellow]⚠ {problem}[/yellow]")


def print_reconciliation(report: ReconciliationReport) -> None:
    """Что ответила биржа на стартовый запрос состояния (это замена чтения SQLite)."""
    if report.skipped:
        console.print(
            "[yellow]Сверка с биржей отключена (trading.reconcile_on_start=false): "
            "бот стартует с пустым состоянием[/yellow]"
        )
        return

    table = Table(title="🔍 Сверка состояния с биржей (локальная БД не используется)", show_lines=False)
    table.add_column("Пара")
    table.add_column("Спот", justify="right")
    table.add_column("Фьючерс", justify="right")
    table.add_column("Решение")
    for state in report.pairs:
        if state.position is not None:
            decision = "[bold cyan]позиция подхвачена[/bold cyan]"
        elif state.blocked_reason is not None:
            decision = "[bold red]вход заблокирован[/bold red]"
        else:
            decision = "[dim]чисто[/dim]"
        table.add_row(
            state.pair.symbol,
            f"${state.spot_notional_usd:,.2f}",
            f"${state.futures_notional_usd:,.2f}",
            decision,
        )
    console.print(table)

    lines = [
        (
            f"[bold]Капитал, уже задействованный сегодня (по сделкам на бирже):[/bold] "
            f"${report.daily_usage_usd:.2f}"
        ),
        (
            f"[bold]Подхвачено позиций:[/bold] {len(report.recovered_positions)}   "
            f"[bold]Заблокировано пар:[/bold] {len(report.blocked_pairs)}"
        ),
    ]
    if report.stale_orders:
        cancelled = (
            f" (отменено: {report.cancelled_orders})"
            if report.cancelled_orders
            else " — не отменялись: trading.cancel_stale_orders_on_start=false"
        )
        lines.append(f"[bold]Активных ордеров по символам пар:[/bold] {len(report.stale_orders)}{cancelled}")
    for state in report.pairs:
        for note in ([state.blocked_reason] if state.blocked_reason else []) + state.notes:
            lines.append(f"[yellow]• {state.pair.symbol}: {note}[/yellow]")
    for error in report.errors:
        lines.append(f"[red]• {error}[/red]")
    console.print(Panel("\n".join(lines), title="Итог сверки", border_style="cyan"))


def print_session_stats(stats: SessionStats) -> None:
    """Подробная статистика запуска при остановке (Ctrl+C)."""
    duration_sec = int((stats.stopped_at - stats.started_at).total_seconds())
    pnl_total = sum(p.pnl_usd or 0.0 for p in stats.closed_positions)
    avg_pnl = pnl_total / len(stats.closed_positions) if stats.closed_positions else 0.0
    style = "bold green" if pnl_total >= 0 else "bold red"

    lines = [
        (
            f"[bold]Время работы:[/bold] {duration_sec // 3600}ч {(duration_sec % 3600) // 60}м "
            f"{duration_sec % 60}с "
            f"({stats.started_at:%Y-%m-%d %H:%M:%S} → {stats.stopped_at:%H:%M:%S} UTC)"
        ),
        f"[bold]Проверок спреда:[/bold] {stats.trading_ticks}",
        (
            f"[bold]Подхвачено с биржи при старте:[/bold] {stats.recovered_at_start}   "
            f"[bold]Открыто/закрыто за запуск:[/bold] "
            f"{len(stats.open_positions)}/{len(stats.closed_positions)}"
        ),
        f"[{style}]Суммарный PnL: ${pnl_total:+.4f} | в среднем на сделку: ${avg_pnl:+.4f}[/]",
    ]
    if stats.size_skips:
        lines.append(
            f"[yellow]Входов отменено из-за лимитов объёма/нехватки маржи:[/yellow] "
            f"[yellow]{stats.size_skips}[/yellow]"
        )
    for day, used in sorted(stats.daily_usage_usd.items()):
        lines.append(f"[bold]Капитал за {day} (UTC):[/bold] ${used:.2f}")
    for pair_name, reason in stats.blocked_pairs.items():
        lines.append(f"[yellow]⚠ {pair_name}: {reason}[/yellow]")
    console.print(
        Panel("\n".join(lines), title="📊 Итоги запуска", border_style="cyan", expand=False)
    )

    if stats.closed_positions:
        table = Table(title="Закрытые позиции за этот запуск")
        table.add_column("Пара")
        table.add_column("Вход", justify="right")
        table.add_column("Выход", justify="right")
        table.add_column("Держали", justify="right")
        table.add_column("PnL", justify="right")
        table.add_column("Источник")
        for pos in stats.closed_positions:
            held = int(((pos.closed_at or datetime.now(UTC)) - pos.opened_at).total_seconds())
            table.add_row(
                pos.pair_name,
                f"{pos.entry_spread_pct:+.3f}%",
                f"{(pos.exit_spread_pct or 0.0):+.3f}%",
                f"{held // 60}м {held % 60}с",
                f"[{'green' if (pos.pnl_usd or 0) >= 0 else 'red'}]${(pos.pnl_usd or 0.0):+.4f}[/]",
                "сверка с биржей" if pos.recovered else "этот запуск",
            )
        console.print(table)

    if stats.open_positions:
        table = Table(title="Осталось открытым (бот ничего не хранит — при следующем старте найдёт на бирже)")
        table.add_column("Пара")
        table.add_column("Спот (объём @ цена)", justify="right")
        table.add_column("Фьючерс (объём @ цена)", justify="right")
        table.add_column("Расхождение ног", justify="right")
        table.add_column("Спред входа", justify="right")
        for pos in stats.open_positions:
            table.add_row(
                pos.pair_name,
                f"{pos.spot_leg.filled_amount:.8f} @ {pos.spot_leg.avg_price:.4f}",
                f"{pos.futures_leg.filled_amount:.8f} @ {pos.futures_leg.avg_price:.4f}",
                f"{pos.leg_divergence:.8f}" if pos.leg_divergence else "0 (хедж полный)",
                f"{pos.entry_spread_pct:+.3f}%",
            )
        console.print(table)
