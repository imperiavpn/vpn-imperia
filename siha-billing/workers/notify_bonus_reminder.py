"""11:00 напоминание юзерам: «зарегистрировался в TG, но не получил бонус».

Три отправки за всю жизнь юзера — в дни 1, 4 (=1+3), 11 (=4+7) после
регистрации. Дальше молчим (юзер понял, но не подписывается — спам не нужен).

Отправляется через `stores/notifications.notify_bonus_reminder`, что
добавляет inline-клавиатуру «📢 Подписаться на канал» + «✅ Я подписался!»
— callback идёт в тот же обработчик что и в /bonus flow (check_sub_bonus).

Дедуп: `ref_key = f"bonus-{N}-{created_date}"` — где N ∈ {1,4,11}, а
created_date — дата регистрации (стабильна). При каждой ежедневной
попытке `notify_user` проверяет `already_sent(user_id, kind, ref_key)`
и второй раз в тот же слот не отправит.

Кандидаты:
  • is_deleted = FALSE (юзер жив)
  • is_inactive = FALSE (бот не заблокирован)
  • tg_id IS NOT NULL (только TG-бонус — email/login-only не подходят)
  • bonus_given = FALSE (ещё не получал)
  • возраст регистрации попадает в одно из окон 1 / 4 / 11 дней (±24ч).

Feature-flag: `NOTIFY_BONUS_REMINDER_ENABLED=false` → dry-run.
"""

from __future__ import annotations

from core.log_setup import configure_logging
import asyncio
import logging

from core import config
from core import db
from stores import notifications


configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("notify_bonus_reminder")


# Три этапа (дни после created_at). Каждый ловит юзеров в окне 24 часа
# вокруг соответствующего возраста регистрации — воркер бежит раз в сутки
# в 11:00, окно 24ч даёт гарантию попадания.
_STAGES = (1, 4, 11)


# Кандидаты для одного этапа. $1 = stage_days. Окно: created_at в
# [NOW-stage_days-1d ; NOW-stage_days]. NOW и created_at — оба TIMESTAMP.
_SQL_CANDIDATES = """
SELECT u.user_id,
       u.tg_id,
       -- В users нет отдельного first_name/last_name — только username
       -- (TG @handle без @). Реальный full_name TG-профиля мы не храним:
       -- бот получает его из message.from_user.full_name на каждом запросе.
       -- Здесь fallback: @username → «друг».
       COALESCE(NULLIF(u.username, ''), 'друг') AS full_name,
       u.created_at::date                        AS created_date
FROM users u
WHERE u.is_deleted = FALSE
  AND COALESCE(u.is_inactive, FALSE) = FALSE
  AND u.tg_id IS NOT NULL
  AND COALESCE(u.bonus_given, FALSE) = FALSE
  AND u.created_at <= NOW() - ($1::int * INTERVAL '1 day')
  AND u.created_at >  NOW() - ($1::int * INTERVAL '1 day' + INTERVAL '1 day')
"""


_CONCURRENCY = 10


def _bonus_amount() -> float:
    """Сумма welcome-бонуса. Логика идентична `bot.welcome_bonus_amount`:
    PROMO_MODE=True → BONUS_SUBSCRIBE_PROMO, иначе BONUS_SUBSCRIBE. Оба
    значения — из business_settings.json (hot-reload через Redis), т.е.
    админ может поменять без деплоя. Копия функции в воркере, а не импорт
    из bot.bot, чтобы не тащить aiogram и все тяжёлые зависимости бота."""
    return float(
        config.BONUS_SUBSCRIBE_PROMO if config.PROMO_MODE
        else config.BONUS_SUBSCRIBE
    )


async def _process(sem: asyncio.Semaphore, uid: int, full_name: str,
                    stage: int, created_date, dry_run: bool) -> dict:
    ref_key = f"bonus-{stage}-{created_date}"
    if dry_run:
        return {"status": "would_send", "_uid": uid, "_stage": stage,
                "_ref_key": ref_key}
    async with sem:
        amount = _bonus_amount()
        result = await notifications.notify_bonus_reminder(
            uid, amount, ref_key, full_name=full_name,
        )
        result["_uid"] = uid
        result["_stage"] = stage
        return result


async def main() -> None:
    pool = await db.get_pool()
    # В режиме sub_trial (и любом, где balance-бонус за подписку выключен) этот
    # пуш бессмыслен и вводит в заблуждение: welcome-бонус на баланс заменён
    # пробной подпиской, юзер физически не может «подписаться и получить N₽».
    # Не шлём вообще (баг: приглашение с 25₽ приходило тем, кто зарегистрирован
    # уже после отключения балансового бонуса).
    if not config.balance_bonus_enabled():
        log.info("notify_bonus_reminder: balance-бонус выключен (bonus_mode=%s) "
                 "— пропускаем, ничего не шлём", config.bonus_mode())
        return
    enabled = bool(getattr(config, "NOTIFY_BONUS_REMINDER_ENABLED", False))
    dry_run = not enabled

    log.info(
        "notify_bonus_reminder start: enabled=%s stages=%s concurrency=%d",
        enabled, _STAGES, _CONCURRENCY,
    )
    if dry_run:
        log.info("DRY-RUN: ничего не шлём, только считаем "
                 "(set NOTIFY_BONUS_REMINDER_ENABLED=true чтобы включить)")

    sem = asyncio.Semaphore(_CONCURRENCY)
    total_by_stage: dict[int, dict[str, int]] = {}
    try:
        for stage in _STAGES:
            async with pool.acquire() as conn:
                rows = await conn.fetch(_SQL_CANDIDATES, stage)
            log.info("stage day+%d: %d candidates", stage, len(rows))
            if not rows:
                total_by_stage[stage] = {
                    "sent": 0, "skipped": 0, "failed": 0, "would_send": 0,
                }
                continue
            tasks = [
                _process(
                    sem,
                    int(r["user_id"]),
                    str(r["full_name"] or "друг"),
                    stage,
                    r["created_date"],
                    dry_run,
                )
                for r in rows
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            counts = {"sent": 0, "skipped": 0, "failed": 0, "would_send": 0}
            for res in results:
                if isinstance(res, BaseException):
                    counts["failed"] += 1
                    log.warning("task exception: %r", res)
                    continue
                st = res.get("status")
                if st == "ok":
                    counts["sent"] += 1
                elif st == "skipped":
                    counts["skipped"] += 1
                elif st == "would_send":
                    counts["would_send"] += 1
                else:
                    counts["failed"] += 1
            total_by_stage[stage] = counts
            log.info("stage day+%d done: %s", stage, counts)

        # Итог
        log.info("notify_bonus_reminder done: %s", total_by_stage)
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
