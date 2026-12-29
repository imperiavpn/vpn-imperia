"""Каждый час в :25 — напоминания о НЕАКТИВИРОВАННОЙ подписке + авто-удаление.

Боевое наблюдение ноя-2026: 11 подписок (8 из них «Приветственный бонус») созданы
25–46 дней назад и ни разу не запрашивали конфиг (`activated_at IS NULL`,
`subscription_telemetry` пуст). Человек получил подписку и не дошёл до установки
приложения: денег мы не берём (биллинг пропускает pending), но и клиент не получил
того, за чем пришёл, а запись вечно висит включённой на всех нодах.

ДВЕ дорожки напоминаний (раздельное версионирование, дек-2026):
  • бот v2 (`BOT_V2_USERS`) — ЧАСОВАЯ: 2 / 12 / 24 ч после создания
    (`PENDING_ACTIVATION_NUDGE_HOURS`). Человек ставит приложение в тот же
    вечер, а не «через день», поэтому первое напоминание — пока он ещё помнит,
    зачем оформлял подписку. Под сообщением — кнопка «📖 Инструкция по
    подключению» (мастер бота v2);
  • все остальные — ДНЕВНАЯ, как была: 1 / 3 / 7 день, один раз в сутки в час
    `PENDING_ACTIVATION_DAILY_HOUR` (=11, прежние 11:25) → поведение
    байт-в-байт прежнее. В этот же час делается и удаление (потолок
    `PENDING_ACTIVATION_DELETE_MAX_PER_RUN` остаётся суточным).

Что делает прогон:
  • окно напоминания (часовое у v2 / дневное у остальных) — напоминание
    (`notifications.notify_pending_activation`): в боте кнопки «Активировать»
    (`dev:qr:` → ШТАТНЫЙ выбор приложения → QR/ссылка/«Скачать») и «Написать в
    поддержку»; нет TG / не доставилось → письмо со ссылкой в ЛК (подавляется
    `ENABLE_PROMO_EMAILS=false`). Дедуп — `notification_log` по ref_key;
  • день 9 (`PENDING_ACTIVATION_DELETE_DAYS`) — подписка удаляется
    (`device_service.delete_device`: снятие с нод + БД + история).

Решения — чистые `stores/activation.py` (`parse_nudge_days`/`pending_age_days`/
`pending_action`/`pending_ref_key`, тест=бой `tests/test_pending_activation.py`).

Кандидаты: `activated_at IS NULL` И НЕ на паузе (пауза = человек уже пытался
подключиться, но не хватило денег — там работает нудж про баланс), юзер жив и не
заморожен, подписка не debug.

Флаги:
  • `NOTIFY_PENDING_ACTIVATION_ENABLED=false` (business_settings, hot) → dry-run:
    только считаем и печатаем, ничего не шлём;
  • `PENDING_ACTIVATION_DELETE_ENABLED=false` (business_settings, hot) → удаление
    только планируется, но не выполняется. Предохранитель к нему —
    `PENDING_ACTIVATION_DELETE_MAX_PER_RUN` (деф. 20): за прогон (раз в сутки) удаляем
    не больше N, остальные подождут следующего дня.

ВТОРОЙ ПРОХОД того же прогона — «в подписке есть свободные места»
(`_free_slots_pass`, дек-2026): подписка на НЕСКОЛЬКИХ (`devices.user_count>1`)
оплачена целиком, а подключён один человек → через 24/36/72 ч после активации
(`FREE_SLOTS_NUDGE_HOURS`) напоминаем, что места можно отдать близким (вторую
подписку покупать не нужно). Свой тумблер `NOTIFY_FREE_SLOTS_ENABLED`
(деф. False = dry-run), ТОЛЬКО бот v2. Отдельного юнита/таймера НЕ заводим —
прогон уже почасовой, а окна те же часовые (`activation.hour_stage`).
"""
from __future__ import annotations

from core.log_setup import configure_logging
from core.time_utils import utc_now
import asyncio
import logging
from datetime import UTC, datetime

from core import config, db, utils
from stores import activation, hwid_connections, notifications

configure_logging(level=config.LOG_LEVEL,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("notify_pending_activation")

_CONCURRENCY = 10
# После последнего окна дорожка закрывается (окно + grace) — иначе почасовой
# прогон каждый час дёргал бы дедуп по давно активированным подпискам.
_FREE_SLOTS_GRACE_H = 24

# Неактивированные подписки живых юзеров. Пауза — отдельный сценарий (нехватка
# баланса, свои нуджи), debug-ключи и удалённые юзеры не трогаем.
_SQL_PENDING = """
SELECT d.id            AS device_id,
       d.device_short,
       d.user_id,
       u.tg_id,
       d.created_at,
       COALESCE(p.name, '—') AS plan_name
  FROM devices d
  JOIN users u ON u.user_id = d.user_id
  LEFT JOIN plans p ON p.id = d.plan_id
 WHERE d.activated_at IS NULL
   AND COALESCE(d.is_paused, FALSE) = FALSE
   AND COALESCE(d.is_debug,  FALSE) = FALSE
   AND COALESCE(u.is_deleted, FALSE) = FALSE
   AND COALESCE(u.is_frozen,  FALSE) = FALSE
 ORDER BY d.created_at
"""

# Подписки на НЕСКОЛЬКИХ (`user_count>1`), которыми УЖЕ пользуются, но не все
# места заняты: оплачена вся подписка, а подключён один человек. Окно по
# `activated_at` ($1 = последнее окно + grace) — чтобы почасовой прогон не
# перебирал всю таблицу на 100к юзеров; занятые слоты считаются ОДНИМ запросом
# на пачку (`hwid_connections.used_slots_map`), не по устройству.
_SQL_FREE_SLOTS = """
SELECT d.id            AS device_id,
       d.device_short,
       d.user_id,
       u.tg_id,
       d.activated_at,
       COALESCE(d.user_count, 1) AS user_count,
       COALESCE(p.name, '—') AS plan_name
  FROM devices d
  JOIN users u ON u.user_id = d.user_id
  LEFT JOIN plans p ON p.id = d.plan_id
 WHERE d.activated_at IS NOT NULL
   AND d.activated_at > NOW() - make_interval(hours => $1::int)
   AND COALESCE(d.user_count, 1) > 1
   AND COALESCE(d.is_paused, FALSE) = FALSE
   AND COALESCE(d.is_debug,  FALSE) = FALSE
   AND COALESCE(u.is_deleted, FALSE) = FALSE
   AND COALESCE(u.is_frozen,  FALSE) = FALSE
   AND COALESCE(u.subscription_stopped, FALSE) = FALSE
 ORDER BY d.activated_at
"""


async def _nudge(sem: asyncio.Semaphore, row: dict, stage: int,
                 age: int, days_left: int, dry_run: bool, *,
                 hours: bool = False, age_hours: int = 0) -> str:
    """Одно напоминание. `hours=True` — часовая дорожка бота v2 (свой ref_key с
    суффиксом `h`, свой текст и кнопка «Инструкция»), иначе прежняя дневная."""
    unit = "h" if hours else ""
    ref_key = activation.pending_ref_key(stage, row["device_short"], unit)
    label = f"час+{stage}" if hours else f"день+{stage}"
    if dry_run:
        log.info("  [план] напоминание %s: %s (%s, %dч) ref=%s",
                 label, row["device_short"], row["plan_name"], age_hours, ref_key)
        return "would_send"
    async with sem:
        res = await notifications.notify_pending_activation(
            int(row["user_id"]), str(row["device_short"]), str(row["device_id"]),
            ref_key, age_days=age, days_left=days_left,
            age_hours=age_hours if hours else None, howto=hours,
        )
    status = str(res.get("status") or "failed")
    log.info("  напоминание %s: %s → %s (%s)",
             label, row["device_short"], status, res.get("channel") or "—")
    return "sent" if status == "ok" else status


async def _delete(pool, row: dict, age: int, dry_run: bool) -> str:
    if dry_run:
        log.info("  [план] удаление: %s (%s, %dд без активации)",
                 row["device_short"], row["plan_name"], age)
        return "would_delete"
    from stores import device_service
    try:
        async with pool.acquire() as conn:
            await device_service.delete_device(
                conn, int(row["user_id"]), str(row["device_id"]))
    except Exception as e:                                   # noqa: BLE001
        log.warning("  удаление %s не удалось: %r", row["device_short"], e)
        return "failed"
    log.info("  удалена: %s (%s, %dд без активации)",
             row["device_short"], row["plan_name"], age)
    return "deleted"


async def _free_slots_pass(pool, sem: asyncio.Semaphore,
                          counts: dict[str, int]) -> None:
    """Второй проход: «в подписке на N человек есть свободные места» (24/36/72 ч
    после активации, `FREE_SLOTS_NUDGE_HOURS`). ТОЛЬКО бот v2 (раздельное
    версионирование) — текст ведёт в мастер «📖 Инструкция по подключению»,
    которого вне гейта нет. Свой тумблер `NOTIFY_FREE_SLOTS_ENABLED` (деф. выкл
    = dry-run), чтобы включать отдельно от напоминаний об активации."""
    enabled = bool(getattr(config, "NOTIFY_FREE_SLOTS_ENABLED", False))
    hours = activation.parse_nudge_hours(
        getattr(config, "FREE_SLOTS_NUDGE_HOURS", "24,36,72"), (24, 36, 72))
    if not hours:
        return
    window = hours[-1] + _FREE_SLOTS_GRACE_H
    v2_raw = getattr(config, "BOT_V2_USERS", "")
    log.info("свободные слоты: часы=%s окно=%dч (%s)", hours, window,
             "включено" if enabled else "dry-run")
    async with pool.acquire() as conn:
        rows = [dict(r) for r in await conn.fetch(_SQL_FREE_SLOTS, window)]
        rows = [r for r in rows
                if utils.rollout_on(v2_raw, r.get("user_id"), r.get("tg_id"))]
        if not rows:
            log.info("свободные слоты: кандидатов нет")
            return
        used_map = await hwid_connections.used_slots_map(
            conn, [r["device_id"] for r in rows])
    now = utc_now()
    for row in rows:
        cap = hwid_connections.cap_for(None, row.get("user_count"))
        used = int(used_map.get(str(row["device_id"]), 0))
        if not hwid_connections.notify_free_slots(cap, used):
            counts["slots_idle"] = counts.get("slots_idle", 0) + 1
            continue
        age_h = activation.pending_age_hours(row["activated_at"], now)
        stage = activation.hour_stage(age_h, hours, _FREE_SLOTS_GRACE_H)
        if not stage:
            counts["slots_idle"] = counts.get("slots_idle", 0) + 1
            continue
        ref_key = hwid_connections.slots_ref_key(stage, row["device_short"])
        if not enabled:
            log.info("  [план] свободные места час+%d: %s (%s, %d из %d) ref=%s",
                     stage, row["device_short"], row["plan_name"], used, cap, ref_key)
            counts["slots_would_send"] = counts.get("slots_would_send", 0) + 1
            continue
        async with sem:
            res = await notifications.notify_free_slots(
                int(row["user_id"]), str(row["device_short"]),
                str(row["device_id"]), ref_key, cap=cap, used=used, howto=True)
        status = str(res.get("status") or "failed")
        log.info("  свободные места час+%d: %s (%d из %d) → %s (%s)",
                 stage, row["device_short"], used, cap, status,
                 res.get("channel") or "—")
        key = "slots_sent" if status == "ok" else f"slots_{status}"
        counts[key] = counts.get(key, 0) + 1


async def main() -> None:
    enabled = bool(getattr(config, "NOTIFY_PENDING_ACTIVATION_ENABLED", False))
    del_enabled = bool(getattr(config, "PENDING_ACTIVATION_DELETE_ENABLED", False))
    nudge_days = activation.parse_nudge_days(
        getattr(config, "PENDING_ACTIVATION_NUDGE_DAYS", "1,3,7"))
    nudge_hours = activation.parse_nudge_hours(
        getattr(config, "PENDING_ACTIVATION_NUDGE_HOURS", "2,12,24"))
    try:
        daily_hour = int(getattr(config, "PENDING_ACTIVATION_DAILY_HOUR", 11) or 0)
    except (TypeError, ValueError):
        daily_hour = 11
    # Час ежедневного уведомления задаётся в UTC.
    daily_slot = utc_now().hour == daily_hour
    try:
        delete_days = int(getattr(config, "PENDING_ACTIVATION_DELETE_DAYS", 9) or 0)
    except (TypeError, ValueError):
        delete_days = 9
    try:
        del_cap = int(getattr(config, "PENDING_ACTIVATION_DELETE_MAX_PER_RUN", 20) or 0)
    except (TypeError, ValueError):
        del_cap = 20
    dry_run = not enabled

    log.info("notify_pending_activation start: enabled=%s часы(v2)=%s дни=%s "
             "суточный слот=%s (час %s) удаление=%sд (%s, не больше %s за прогон)",
             enabled, nudge_hours, nudge_days, daily_slot, daily_hour, delete_days,
             "включено" if del_enabled else "dry-run",
             del_cap if del_cap > 0 else "без лимита")
    if dry_run:
        log.info("DRY-RUN: ничего не шлём и не удаляем "
                 "(NOTIFY_PENDING_ACTIVATION_ENABLED=true чтобы включить)")

    pool = await db.get_pool()
    sem = asyncio.Semaphore(_CONCURRENCY)
    counts: dict[str, int] = {}
    try:
        async with pool.acquire() as conn:
            rows = [dict(r) for r in await conn.fetch(_SQL_PENDING)]
        now = utc_now()
        log.info("неактивированных подписок: %d", len(rows))
        for row in rows:
            age = activation.pending_age_days(row["created_at"], now)
            age_h = activation.pending_age_hours(row["created_at"], now)
            v2 = utils.rollout_on(getattr(config, "BOT_V2_USERS", ""),
                                  row.get("user_id"), row.get("tg_id"))
            action = activation.pending_action(
                age, nudge_days=nudge_days, delete_days=delete_days)
            # Удаление — суточное (потолок за прогон остаётся суточным), поэтому
            # только в дневном слоте; в остальные часы забытую подписку просто
            # пропускаем (напоминать уже нечего — она на удалении).
            if action == "delete":
                if not daily_slot:
                    counts["idle"] = counts.get("idle", 0) + 1
                    continue
                if not activation.delete_allowed(counts.get("deleted", 0), del_cap):
                    counts["delete_deferred"] = counts.get("delete_deferred", 0) + 1
                    continue
                st = await _delete(pool, row, age, dry_run or not del_enabled)
                counts[st] = counts.get(st, 0) + 1
                continue
            if v2:
                # Бот v2 — ЧАСОВАЯ дорожка (дневную ему не шлём, иначе дубль).
                stage = activation.pending_hour_stage(age_h, nudge_hours)
                if not stage:
                    counts["idle"] = counts.get("idle", 0) + 1
                    continue
                left = max(0, delete_days - age) if delete_days > 0 else 0
                st = await _nudge(sem, row, stage, age, left, dry_run,
                                  hours=True, age_hours=age_h)
            else:
                if not action or not daily_slot:
                    counts["idle"] = counts.get("idle", 0) + 1
                    continue
                stage = int(action.split(":", 1)[1])
                left = max(0, delete_days - age) if delete_days > 0 else 0
                st = await _nudge(sem, row, stage, age, left, dry_run,
                                  age_hours=age_h)
            counts[st] = counts.get(st, 0) + 1
        await _free_slots_pass(pool, sem, counts)
        if counts.get("delete_deferred"):
            log.info("потолок удалений за прогон (%s) исчерпан — ещё %d подписок "
                     "подождут следующего прогона", del_cap, counts["delete_deferred"])
        log.info("notify_pending_activation done: %s", counts or {"idle": 0})
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
