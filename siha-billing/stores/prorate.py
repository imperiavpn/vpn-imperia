"""Pro-rata (посуточное) списание за остаток дня.

Биллинг (`stores/billing.py`) идёт в 00:00 и списывает за ПОЛНЫЙ день. Когда
устройство активируется в середине дня (добавление / резюм после пополнения /
включение автопродления / апгрейд тарифа) — берём плату только за ОСТАТОК дня:
по ПОЛНЫМ часам до ближайшей полуночи, округляя ВНИЗ до шага (0.10₽).

Чистые функции — тестируются без БД (боевой путь = тестируемый, см. CLAUDE.md).
Шаг округления и вкл/выкл — в вызывающем коде из `core.config`
(`PRORATE_ROUND_STEP`, `PRORATE_ENABLED`); здесь step — параметр с дефолтом.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta


def full_hours_until_midnight(now: datetime) -> int:
    """Полные часы до следующей полуночи (floor). Только ПОЛНЫЕ часы:
    12:00 → 12, 12:01 → 11, 23:30 → 0. Ровно 00:00 → 24 (весь день впереди).

    `now` — локальное время сервера (наивное, как `datetime.now()` в billing.py;
    если tz-aware — полночь берём в той же зоне)."""
    next_midnight = datetime.combine(
        now.date() + timedelta(days=1), datetime.min.time(),
    )
    if now.tzinfo is not None:
        next_midnight = next_midnight.replace(tzinfo=now.tzinfo)
    secs = (next_midnight - now).total_seconds()
    return max(0, int(secs // 3600))


def floor_to_step(amount: float, step: float = 0.10) -> float:
    """Округление ВНИЗ до шага `step`. Примеры (step=0.10): 2.19→2.10,
    2.29→2.20, 2.09→2.00. Ноль/отрицательное → 0.0."""
    if amount <= 0 or step <= 0:
        return 0.0
    # +1e-9 гасит float-погрешность: 2.20/0.10 = 21.9999… → должно быть 22.
    n = math.floor(amount / step + 1e-9)
    return round(n * step, 2)


def prorate_amount(daily_price: float, now: datetime,
                   step: float = 0.10) -> float:
    """Плата за остаток дня = daily_price × (полные часы до полуночи) / 24,
    округлённая вниз до `step`.

    Примеры: 6₽/день в 12:00 (12 ч) → 3.00; в 12:01 (11 ч) → 2.70.
    Для апгрейда тарифа передавать разницу цен: `prorate_amount(new - old, …)`
    (4→6₽ в 12:00 → (6−4)×12/24 = 1.00; за 11 ч → 0.90)."""
    if daily_price <= 0:
        return 0.0
    hours = full_hours_until_midnight(now)
    return floor_to_step(daily_price * hours / 24.0, step)


def is_downgrade(old_price: float, new_price: float) -> bool:
    """Смена тарифа на МЛАДШИЙ (дешевле текущего) — запрещена (для младшего
    тарифа юзер создаёт новое устройство). Равная цена — НЕ даунгрейд (не
    блокируем)."""
    return round(float(new_price), 2) < round(float(old_price), 2)


def monthly_switch_blocked(old_billing_period: str, new_billing_period: str) -> str | None:
    """Гейт смены тарифа НА МЕСЯЧНЫЙ (обход/СВОБОДА). Возвращает причину-запрет
    (текст юзеру) или None, если смена разрешена. Поддерживаем ТОЛЬКО подневный →
    месячный (daily → month): держим ту же ссылку, списываем месяц. monthly → monthly
    (двойное списание месяца) и monthly → daily (даунгрейд/возврат) здесь НЕ делаем.
    Для не-месячной цели возвращает None (там работает обычная подневная ветка).
    Чистая (тест=бой)."""
    if str(new_billing_period or "day") != "month":
        return None
    if str(old_billing_period or "day") == "month":
        return ("Смена между месячными тарифами пока недоступна — "
                "обратитесь в поддержку.")
    return None
