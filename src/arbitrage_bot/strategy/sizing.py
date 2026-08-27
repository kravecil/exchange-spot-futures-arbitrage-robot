"""Расчёт объёма арбитражной сделки: обе ноги обязаны быть ОДИНАКОВЫМИ по базовой валюте.

Почему это отдельный модуль (и в чём была проблема)
---------------------------------------------------
`position_size_usd` — это деньги на ОДНУ ногу, но биржа принимает не деньги, а
количество базового актива, кратное её шагу (кванту) лота:

    BTC/USDT спот       шаг 0.000001 BTC   (минимум 5 USDT)
    BTC/USDT:USDT перп  шаг 0.001    BTC   (минимум 5 USDT)

Раньше каждая нога округляла свой объём НЕЗАВИСИМО: при `position_size_usd = 100`
и цене BTC ~80 500 спот покупал 0.001241 BTC ($100), а фьючерс округлял до
0.001 BTC ($80) — около 20% позиции оставалось НЕ захеджированным. Это и есть
«разные объёмы на биржах»: ноги расходились тем сильнее, чем грубее шаг фьючерса
относительно размера заявки; а если шаг × цена > position_size_usd, фьючерсная нога
вообще не проходила (ccxt InvalidOrder «must be greater than minimum amount precision»).

Что делает модуль: подбирает ОДИН общий объём в базовой валюте, кратный шагу обоих
рынков сразу и проходящий минимумы по объёму и по сумме на обеих ногах. Если заданной
суммы не хватает под шаги биржи — план не строится и возвращает подсказку, какой
`position_size_usd` минимально нужен.
"""

from __future__ import annotations

import math
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING

from arbitrage_bot.logger import get_logger
from arbitrage_bot.models import LegPlan, MarketType, SizePlan

if TYPE_CHECKING:  # импорт только для аннотаций: разрывает цикл exchange <-> strategy
    from arbitrage_bot.exchange.base import ExchangeGateway

logger = get_logger("strategy.sizing")

#: Сколько раз убавляем объём на один квант, подгоняя его под лимиты двух рынков.
_MAX_ADJUSTMENTS = 500


def floor_to_step(amount: float, step: float) -> float:
    """Округляет объём ВНИЗ до целого числа квантов `step`.

    Считает в Decimal: float-арифметика на шагах вроде 0.001 даёт хвосты вида
    0.0019999999999999998, которые биржа отвергает как не кратные лоту.
    """
    if amount <= 0 or step <= 0:
        return 0.0
    steps = (Decimal(repr(amount)) / Decimal(repr(step))).to_integral_value(rounding=ROUND_DOWN)
    value = steps * Decimal(repr(step))
    return float(value) if value > 0 else 0.0


def is_representable(amount: float, step: float) -> bool:
    """Кратен ли объём шагу, т.е. пройдёт ли он amount_to_precision без потери хвоста."""
    if step <= 0:
        return True
    return math.isclose(floor_to_step(amount, step), amount, rel_tol=0.0, abs_tol=step * 1e-9)


def _violation(qty: float, leg: LegPlan, label: str) -> str | None:
    """Что нарушено на этой ноге при объёме qty (None, если всё в порядке)."""
    lim = leg.limits
    if lim.min_amount > 0 and qty < lim.min_amount * (1 - 1e-9):
        return f"{label}: объём {qty:.8f} меньше минимального {lim.min_amount:g}"
    if lim.max_amount > 0 and qty > lim.max_amount * (1 + 1e-9):
        return f"{label}: объём {qty:.8f} больше максимального {lim.max_amount:g}"
    if not lim.representable(qty):
        return f"{label}: объём {qty:.8f} не кратен шагу {lim.step:g}"
    if lim.min_notional_usd > 0 and leg.ref_price > 0 and qty * leg.ref_price < lim.min_notional_usd:
        return (
            f"{label}: сумма {qty * leg.ref_price:.2f} USDT меньше минимальной "
            f"{lim.min_notional_usd:g} USDT"
        )
    return None


def _too_small(reason: str) -> bool:
    """Нарушение возникло из-за того, что объём слишком мал (уменьшать дальше бессмысленно)."""
    return "меньше минимального" in reason or "меньше минимальной" in reason


def min_position_size_usd(spot: LegPlan, futures: LegPlan, step: float) -> float:
    """Минимальный `position_size_usd`, при котором обе ноги проходят лимиты биржи.

    Это максимум из: одного кванта самого грубого рынка (в USD) и минимумов по
    объёму/суме каждой из ног. Ниже этого значения арбитраж физически не откроется.
    """
    candidates: list[float] = []
    for leg in (spot, futures):
        lim = leg.limits
        if leg.ref_price <= 0:
            continue
        candidates.append(lim.min_amount * leg.ref_price)
        candidates.append(lim.min_notional_usd)
    price = spot.ref_price or futures.ref_price
    if step > 0 and price > 0:
        candidates.append(step * price)
    return max([c for c in candidates if c > 0], default=0.0)



async def plan_pair_size(
    gateway: ExchangeGateway,
    spot_symbol: str,
    futures_symbol: str,
    requested_usd: float,
    spot_ref_price: float,
    futures_ref_price: float,
) -> SizePlan:
    """Согласует объём спотовой и фьючерсной ноги в единое количество базового актива.

    Ориентирные цены (цена спота для покупки и цена фьючерса для продажи) нужны только
    чтобы перевести USD в количество и оценить суммы: сам хедж симметричен по
    КОЛИЧЕСТВУ, а не по сумме — иначе при любом спреде ноги гарантированно разные.
    """
    spot_limits = await gateway.order_size_limits(spot_symbol, MarketType.SPOT)
    futures_limits = await gateway.order_size_limits(futures_symbol, MarketType.FUTURES)
    ref = (
        (spot_ref_price + futures_ref_price) / 2
        if spot_ref_price > 0 and futures_ref_price > 0
        else (spot_ref_price or futures_ref_price)
    )
    step = max(spot_limits.step, futures_limits.step)
    spot = LegPlan(spot_symbol, MarketType.SPOT, spot_limits, spot_ref_price, 0.0)
    futures = LegPlan(futures_symbol, MarketType.FUTURES, futures_limits, futures_ref_price, 0.0)
    minimum = min_position_size_usd(spot, futures, step)

    if ref <= 0 or step <= 0:
        return SizePlan(
            requested_usd=requested_usd,
            spot=spot,
            futures=futures,
            feasible=False,
            reason=f"нет корректных данных о рынке: цена {ref}, шаг лота {step}",
            min_required_usd=minimum,
        )

    qty = floor_to_step(requested_usd / ref, step)
    # Подгоняем объём вниз квант за квантом, пока он не устроит ОБА рынка сразу.
    for _ in range(_MAX_ADJUSTMENTS):
        if qty <= 0:
            break
        violations = [
            reason
            for reason in (
                _violation(qty, LegPlan(spot.symbol, spot.market, spot.limits, spot.ref_price, qty), "спот"),
                _violation(
                    qty,
                    LegPlan(futures.symbol, futures.market, futures.limits, futures.ref_price, qty),
                    "фьючерс",
                ),
            )
            if reason is not None
        ]
        if not violations:
            spot.qty = qty
            futures.qty = qty
            plan = SizePlan(requested_usd=requested_usd, spot=spot, futures=futures)
            if qty * ref < requested_usd * 0.999:
                logger.debug(
                    f"[sizing] ${requested_usd:.2f} урезаны до шага биржи: {plan.summary()}"
                )
            return plan
        if any(_too_small(v) for v in violations):
            return SizePlan(
                requested_usd=requested_usd,
                spot=spot,
                futures=futures,
                feasible=False,
                reason="; ".join(violations),
                min_required_usd=minimum,
            )
        qty = floor_to_step(qty - step, step)

    return SizePlan(
        requested_usd=requested_usd,
        spot=spot,
        futures=futures,
        feasible=False,
        reason=(
            f"${requested_usd:.2f} не превращается ни в один допустимый объём: "
            f"квант самого грубого рынка {step:g} ~ ${step * ref:.2f}"
        ),
        min_required_usd=minimum,
    )


async def plan_leg_size(
    gateway: ExchangeGateway,
    symbol: str,
    market: MarketType,
    requested_usd: float,
    ref_price: float,
) -> LegPlan:
    """Объём ОДНОЙ ноги по её собственному шагу — режим `enforce_equal_leg_volume: false`.

    Возвращает qty=0.0, если нога не проходит лимиты биржи. Нужен только как
    документированный escape hatch к старому (независимому) округлению ног — см.
    docstring модуля: именно оно и давало разный объём спота и фьючерса.
    """
    limits = await gateway.order_size_limits(symbol, market)
    leg = LegPlan(symbol, market, limits, ref_price, 0.0)
    if ref_price <= 0 or limits.step <= 0:
        return leg
    qty = floor_to_step(requested_usd / ref_price, limits.step)
    if qty > 0 and _violation(qty, leg, market.value) is None:
        leg.qty = qty
    return leg


__all__ = [
    "LegPlan",
    "SizePlan",
    "floor_to_step",
    "is_representable",
    "min_position_size_usd",
    "plan_leg_size",
    "plan_pair_size",
]

