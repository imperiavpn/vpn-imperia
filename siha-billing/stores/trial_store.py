"""Пробный доступ (3-й бонус-режим, BONUS_MODE='sub_trial').

Новый юзер (зарегистрированный ПОСЛЕ go-live MODE3_TRIAL_SINCE) один раз жмёт
«Получить пробный доступ» → бесплатная подписка на MODE3_TRIAL_SUB_DAYS дней
тарифа MODE3_TRIAL_PLAN_ID (БЕЗ денег на баланс), минуя ввод имени/выбор тарифа →
сразу экран выбора приложения. Флаг users.trial_granted — one-shot: после выдачи
кнопка исчезает и в боте, и в ЛК.

Пришедшие ДО go-live уже получили старый баланс-бонус (100₽) → пробную кнопку не
видят (гейт created_at >= since). Пусто since → кнопка выключена у ВСЕХ (safety:
пока админ не выставил момент включения — фича off).

Выдача — через общий примитив device_service.add_device(free_days=N) (M5): expires_at
= now+N, auto_renew=TRUE, без списания; по истечении N дней устройство штатно входит
в биллинг (есть баланс → станет платным; нет → пауза). Дни СТЕКАЮТСЯ с партнёрским
промокодом (тот же примитив extend_device_free_days).
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

from core import config, db

log = logging.getLogger(__name__)


class TrialError(Exception):
    """Ошибка выдачи пробного доступа (code — машинный, msg — юзеру)."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ─────────────── Чистые функции (тестируемы без БД) ───────────────
def parse_since(raw: str | None) -> datetime | None:
    """MODE3_TRIAL_SINCE (строка из business_settings) → naive-UTC datetime либо
    None (пусто/мусор → фича выключена). Принимает 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM',
    ISO с 'T'/'Z'. Naive — для сравнения с users.created_at (TIMESTAMP без tz, UTC)."""
    if not raw:
        return None
    s = str(raw).strip().replace("T", " ").replace("Z", "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _naive(dt: datetime) -> datetime:
    """Привести к naive-UTC (отбросить tz) для однородного сравнения."""
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def trial_button_visible(mode: str, created_at, trial_since,
                         trial_granted: bool) -> bool:
    """Показывать ли кнопку «Получить пробный доступ»:
      • режим sub_trial,
      • юзер ещё не получал триал (not trial_granted),
      • зарегистрирован не раньше go-live (created_at >= trial_since).
    trial_since=None (пусто) → False у всех (фича ещё не включена админом)."""
    if mode != "sub_trial" or trial_granted:
        return False
    if trial_since is None or created_at is None:
        return False
    return _naive(created_at) >= _naive(trial_since)


def button_visible_now(created_at, trial_granted: bool) -> bool:
    """Обёртка trial_button_visible с текущим конфигом (hot-reload)."""
    return trial_button_visible(
        config.bonus_mode(), created_at,
        parse_since(config.MODE3_TRIAL_SINCE), bool(trial_granted))


def legacy_channel_bonus_eligible(created_at, since, bonus_given: bool) -> bool:
    """Переходный период sub_trial: СТАРЫЙ юзер (рег. до go-live `since`), ещё не получивший
    денежный бонус за подписку на канал → кандидат на авто-начисление при заходе в бот. Новые
    (created_at>=since) не в счёт — им 1-дневный триал. Чистая (зеркало SQL-гейта), тест=бой."""
    if bonus_given or since is None or created_at is None:
        return False
    return _naive(created_at) < _naive(since)


# ─────────────── БД: состояние + выдача ───────────────
async def user_trial_state(conn, user_id: int) -> dict:
    """{created_at, trial_granted, visible, days} — решает, рисовать ли кнопку «Получить
    бонус». `visible` требует ещё и НАСТРОЕННЫЙ бонус-тариф роли 'welcome' в карточке (иначе
    клик дал бы ошибку «бонусный тариф не настроен» — не показываем битую кнопку). `days` —
    из карточки тарифа (`bonus_days`), а не из config (грант берёт оттуда же)."""
    from stores import users_store
    row = await conn.fetchrow(
        "SELECT created_at, COALESCE(trial_granted, FALSE) AS trial_granted "
        "FROM users WHERE user_id = $1", int(user_id))
    if not row:
        return {"created_at": None, "trial_granted": False, "visible": False, "days": 0}
    bonus_plan = await users_store.get_bonus_plan(conn, "welcome")
    days = int(bonus_plan["bonus_days"]) if bonus_plan else 0
    plan_ok = bool(bonus_plan) and days > 0
    return {"created_at": row["created_at"],
            "trial_granted": bool(row["trial_granted"]),
            "visible": button_visible_now(row["created_at"], row["trial_granted"]) and plan_ok,
            "days": days}


async def grant_trial(conn, user_id: int, *, os: str = "android",
                      name: str = "Пробный",
                      extend_device_id: str | None = None) -> dict:
    """Выдать пробную подписку АТОМАРНО (one-shot claim + grant-free-days, одна tx).
    Claim через UPDATE ... WHERE NOT trial_granted RETURNING — гонка двух нажатий
    даёт ровно одну выдачу. Проверяет режим/гейт видимости. Бросает TrialError.
    extend_device_id → продлить это устройство на N дней (стек), иначе — новое.
    Возвращает {status:'ok', days, device_id, extended, sub_url?}."""
    from stores import device_service, users_store

    mode = config.bonus_mode()
    if mode != "sub_trial":
        raise TrialError("disabled", "Пробный доступ сейчас недоступен.")
    since = parse_since(config.MODE3_TRIAL_SINCE)
    # Тариф / дни / приёмник — из КАРТОЧКИ ТАРИФА (роль 'welcome'), не из config.
    bonus_plan = await users_store.get_bonus_plan(conn, "welcome")
    if not bonus_plan or int(bonus_plan["bonus_days"]) <= 0:
        raise TrialError("disabled", "Пробный доступ сейчас недоступен "
                                     "(бонусный тариф не настроен).")
    plan_id = int(bonus_plan["id"])
    days = int(bonus_plan["bonus_days"])
    convert_to = bonus_plan.get("convert_to")

    async with conn.transaction():
        await db.lock_user(conn, int(user_id))
        row = await conn.fetchrow(
            "SELECT created_at, COALESCE(trial_granted, FALSE) AS trial_granted "
            "FROM users WHERE user_id = $1", int(user_id))
        if not row:
            raise TrialError("no_user", "Аккаунт не найден.")
        if not trial_button_visible(mode, row["created_at"], since,
                                    bool(row["trial_granted"])):
            if row["trial_granted"]:
                raise TrialError("already", "Пробный доступ уже был получен.")
            raise TrialError("not_eligible",
                             "Пробный доступ недоступен для этого аккаунта.")
        # One-shot claim: атомарно ставим trial_granted; проигравший гонку — 0 строк.
        claimed = await conn.fetchval(
            "UPDATE users SET trial_granted = TRUE "
            "WHERE user_id = $1 AND COALESCE(trial_granted, FALSE) = FALSE "
            "RETURNING user_id", int(user_id))
        if not claimed:
            raise TrialError("already", "Пробный доступ уже был получен.")
        if extend_device_id:
            await device_service.extend_device_free_days(conn, extend_device_id, days)
            return {"status": "ok", "days": days, "device_id": extend_device_id,
                    "extended": True}
        res = await device_service.add_device(
            conn, int(user_id), name, os, plan_id=plan_id, free_days=days,
            is_bonus=True, bonus_convert_plan_id=convert_to)
    return {"status": "ok", "days": days, "device_id": res["device_id"],
            "sub_url": res.get("sub_url"), "extended": False}
