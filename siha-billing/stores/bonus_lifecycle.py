"""Почасовой жизненный цикл бонус-устройства (sihabonus) — ЧИСТЫЕ решения.

Воркер `workers/bonus_lifecycle.py` применяет ровно эти функции (тест = боевой путь):
  • за ~12/4/1ч до истечения бонуса — напоминание, если денег на списание не хватает
    (`bonus_reminder_bucket` + `reminder_underfunded`);
  • в час истечения — конверсия в тариф-приёмник + списание за месяц/день, либо пауза
    (`bonus_lifecycle_charge`).
Числовые пороги — из config (`BONUS_REMINDER_HOURS`), без хардкода.
"""
from __future__ import annotations

from decimal import Decimal

_DEFAULT_HOURS = (12, 4, 1)


def parse_reminder_hours(raw, default=_DEFAULT_HOURS) -> list[int]:
    """Разбор `BONUS_REMINDER_HOURS` («12,4,1») в упорядоченный ПО УБЫВАНИЮ список часов>0.
    Мусор/пусто → default. Чистая, тест = бой."""
    out: list[int] = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return sorted(set(out), reverse=True) if out else sorted(set(default), reverse=True)


def bonus_reminder_bucket(hours_left, thresholds) -> str | None:
    """В какое окно напоминания попадает срок бонуса (часов до истечения). `thresholds` —
    список часов (напр. [12,4,1]). Возврат метки самого ТЕСНОГО окна ('12h'/'4h'/'1h') или
    None (ещё рано / уже истёк). Дедуп по (device,bucket) в notification_log → ровно одно
    напоминание на окно. Чистая, тест = бой."""
    try:
        h = float(hours_left)
    except (TypeError, ValueError):
        return None
    if h <= 0:
        return None
    hit = None
    for t in sorted((int(x) for x in thresholds), reverse=True):
        if t > 0 and h <= t:
            hit = f"{t}h"
    return hit


def bonus_lifecycle_charge(price, balance, auto_renew) -> tuple[str, Decimal]:
    """Решение при ИСТЕЧЕНИИ бонуса: списать за тариф-приёмник или поставить на паузу.
      • auto_renew + цена задана + баланс≥цены → ('renew', price) — списать и перевести;
      • иначе (нет автопродления / нет цены / мало денег) → ('pause', 0) — конверсия + пауза.
    `price` — месячная (по сетке) или подневная (за остаток дня) сумма; None → 'pause'.
    Чистая (обобщение bypass.monthly_renewal_decision на day/month), тест = бой."""
    if auto_renew and price is not None:
        try:
            if Decimal(str(balance)) >= Decimal(str(price)):
                return ("renew", Decimal(str(price)))
        except (TypeError, ValueError):
            pass
    return ("pause", Decimal("0"))


def bonus_convert_note(action: str, device_short, receiver_name,
                       auto_renew: bool = True) -> tuple[str, str]:
    """(title, description) для amount-0 записи в историю (transactions type='action')
    при конверсии истёкшего бонус-устройства в тариф-приёмник.

    Пишется, чтобы «переход тарифа» был виден в ЛК ДАЖЕ без денежного списания:
      • action='pause' — денег/автопродления не хватило: переход + пауза одной записью;
      • иначе ('renew' без списания / 'convert' backstop 00:00) — нейтральный переход.
    Для 'renew' СО списанием запись делает users_store.charge_activation (не звать этот
    хелпер — иначе дубль). Чистая, тест = бой."""
    short = str(device_short or "—")
    plan = str(receiver_name or "тариф")
    if action == "pause":
        reason = ("Недостаточно средств для оплаты — подписка приостановлена. "
                  "Пополните счёт для возобновления." if auto_renew
                  else "Автопродление выключено — подписка приостановлена.")
        return ("Окончание бонуса — подписка приостановлена",
                f"{short} — переход на тариф {plan}. {reason}")
    return ("Окончание бонуса", f"{short} — переход на тариф {plan}.")


def reminder_underfunded(price, balance, auto_renew) -> bool:
    """Слать ли напоминание «после бонуса спишется, пополни»: ТОЛЬКО когда устройство будет
    продлеваться (auto_renew) и денег на списание НЕ хватает. Снят автопродление → пауза по
    воле юзера, не спамим. Чистая, тест = бой."""
    if not auto_renew or price is None:
        return False
    try:
        return Decimal(str(balance)) < Decimal(str(price))
    except (TypeError, ValueError):
        return False
