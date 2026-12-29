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
    """Legacy configuration without offset has always specified UTC."""
    if not raw or not str(raw).strip():
        return None
    try:
        return _utc(datetime.fromisoformat(str(raw).strip()))
    except ValueError:
        logging.getLogger(__name__).warning("Invalid trial start timestamp")
        return None


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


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
    return _utc(created_at) >= _utc(trial_since)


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
    return _utc(created_at) < _utc(since)


# ─────────────── БД: состояние + выдача ───────────────
async def user_trial_state(conn, user_id: int) -> dict:
    row = await conn.fetchrow("""
        SELECT u.created_at,u.trial_granted,
          (b.trial_enabled AND NOT u.trial_granted AND EXISTS(SELECT FROM trial_pools)
           AND NOT EXISTS(SELECT FROM trial_claims WHERE user_id=u.user_id)) AS visible,
          b.trial_days AS days,b.trial_price AS price,b.trial_devices AS device_limit
        FROM users u CROSS JOIN billing_settings b WHERE u.user_id=$1 AND b.id=1
    """,int(user_id))
    return dict(row) if row else dict(created_at=None,trial_granted=False,visible=False,days=0)


async def grant_trial(conn, user_id: int, *, os: str = "android",
                      name: str = "Пробный", extend_device_id: str | None = None) -> dict:
    from uuid import uuid4
    from stores import device_service, subscriptions
    if extend_device_id:
        raise TrialError("invalid", "Триал выдаётся отдельной подпиской.")
    try:
        res = await subscriptions.execute(conn,uid=int(user_id),operation="trial",
            actor=f"user:{user_id}",request_id=uuid4(),os=os)
    except subscriptions.Invalid as exc:
        raise TrialError("unavailable",str(exc)) from exc
    did = await conn.fetchval("SELECT device_id FROM subscriptions WHERE id=$1",res["id"])
    return dict(status="ok",days=res["days"],device_id=did,
                sub_url=await device_service._sub_url(did,conn),extended=False)
