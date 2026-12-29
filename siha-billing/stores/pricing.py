"""Commercial terms are read from PostgreSQL. All calculations use decimal rubles."""
from datetime import UTC, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP


class Invalid(ValueError):
    """Safe explanation suitable for the authenticated customer or operator."""


def tier_price(terms, tier):
    if str(tier) not in terms["prices"]:
        raise Invalid("Такого лимита устройств нет в тарифе.")
    return Decimal(str(terms["prices"][str(tier)]))


def quota(terms, tier):
    value = terms["quotas"].get(str(tier), terms["quota"])
    return Decimal(str(value)) if value else None


_UNITS = {
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "second": timedelta(seconds=1),
}
_ROUNDINGS = {"client": ROUND_FLOOR, "half_up": ROUND_HALF_UP, "service": ROUND_CEILING}
_KOPECK = Decimal("0.01")


def upgrade(terms, old, new, start, end, now, *, unit, rounding):
    """Round time first, then the amount. Use only the current period in UTC."""
    if unit not in _UNITS or rounding not in _ROUNDINGS:
        raise Invalid("Проверьте шаг и округление доплаты в настройках биллинга.")
    if any(t.utcoffset() is None for t in (start, end, now)):
        raise Invalid("Для расчёта доплаты требуется время с часовым поясом.")
    start, end, now = (t.astimezone(UTC) for t in (start, end, now))
    if not start <= now < end or new <= old:
        raise Invalid("Увеличение лимита доступно только в текущем периоде.")
    delta = tier_price(terms, new) - tier_price(terms, old)
    if delta < 0:
        raise Invalid("Цена большего тира ниже текущего. Проверьте сетку цен.")

    mode = _ROUNDINGS[rounding]
    tick = timedelta.resolution
    step = _UNITS[unit] // tick
    remaining = (end - now) // tick
    duration = (end - start) // tick
    units = (Decimal(remaining) / step).to_integral_value(rounding=mode)
    if not units:
        raise Invalid("После округления не осталось времени для апгрейда. "
                      "Продлите подписку сразу на новый тир.")
    # For N days the denominator is exactly N days, 24*N hours or 86400*N seconds.
    # A gift ending at a fixed time can be shorter than a single step.
    chargeable = min(int(units) * step, duration)
    amount = (delta * chargeable / duration).quantize(_KOPECK, rounding=mode)
    if amount <= 0:
        raise Invalid("Доплата после округления равна 0 ₽. Продлите подписку сразу на новый тир.")
    return amount


def period_end(start, days):
    try:
        return start + timedelta(days=days)
    except OverflowError as exc:
        raise Invalid("Срок выходит за диапазон календаря.") from exc
