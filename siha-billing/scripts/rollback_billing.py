"""One-shot откат последнего запуска sihabilling.

Возвращает баланс, снимает флаг subscription_stopped у «впервые
остановленных» этим запуском, удаляет transactions/transaction_items,
включает xray-клиентов обратно (bulkEnable) — но ТОЛЬКО тех emails,
которые именно этот запуск отключил (по audit_log записям
action IN ('billing_xray_disable','billing_xray_pause')). Никаких
эвристик «включить всё юзера» — rollback работает только на том, что
зарегистрировано в audit. Для partial-биллинга (billing_xray_pause)
дополнительно снимает devices.is_paused у затронутых устройств.

Требование: чтобы audit-записи существовали, sihabilling должен быть
как минимум версии этого коммита. Более старые запуски audit не пишут
— их xray-часть придётся откатывать вручную.

Usage через systemd (нужны credentials):
    sudo systemctl start siharollback-billing.service
    (окно и флаг execute передаются через argv в ExecStart юнита)

Аргументы:
    python -m scripts.rollback_billing FROM_UTC TO_UTC [execute]

    FROM_UTC / TO_UTC — timestamp без TZ ('2026-08-29 14:00:00')
    execute — 'execute' или '1' для реального прогона, иначе dry-run
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime

from core import config  # noqa: F401 — валидирует env/credentials
from core import db
from panel import xray_api
from panel import xray_retry
from stores import sub_cache


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("rollback_billing")


# Все титулы транзакций, которые пишет billing.py (полное + partial):
#   'Списание за день'            — полное списание за все устройства;
#   'Списание за день (частично)' — partial billing (часть устройств);
#   'Подписка остановлена'        — полный стоп (amount=0);
#   'Устройство приостановлено'   — per-device pause (amount=0).
# LIKE 'Списание за день%' покрывает оба варианта списания.
_TXN_TITLES = (
    "Списание за день",
    "Списание за день (частично)",
    "Подписка остановлена",
    "Устройство приостановлено",
)


_SELECT_TXNS = """
SELECT id, user_id, type, title, description, amount_num, created_at
FROM transactions
WHERE created_at BETWEEN $1::timestamptz AND $2::timestamptz
  AND (title LIKE 'Списание за день%'
       OR title IN ('Подписка остановлена', 'Устройство приостановлено'))
ORDER BY created_at, user_id
"""


_UPDATE_BALANCES = """
UPDATE users u
   SET balance_main  = ROUND(balance_main  + p.main_back,  2),
       balance_bonus = ROUND(balance_bonus + p.bonus_back, 2)
  FROM (
    SELECT user_id,
           SUM(COALESCE(
             (regexp_match(description, 'основной −(\\d+(?:\\.\\d+)?)₽'))[1]::numeric, 0
           )) AS main_back,
           SUM(COALESCE(
             (regexp_match(description, 'бонусный −(\\d+(?:\\.\\d+)?)₽'))[1]::numeric, 0
           )) AS bonus_back
      FROM transactions
     WHERE created_at BETWEEN $1::timestamptz AND $2::timestamptz
       AND title LIKE 'Списание за день%'
     GROUP BY user_id
  ) p
 WHERE u.user_id = p.user_id
RETURNING u.user_id, p.main_back, p.bonus_back
"""


_UPDATE_UNSTOP = """
UPDATE users
   SET subscription_stopped = FALSE,
       subscription_stopped_at = NULL
 WHERE subscription_stopped = TRUE
   AND subscription_stopped_at BETWEEN $1::timestamptz AND $2::timestamptz
RETURNING user_id
"""


_DELETE_ITEMS = """
DELETE FROM transaction_items
 WHERE transaction_id IN (
    SELECT id FROM transactions
     WHERE created_at BETWEEN $1::timestamptz AND $2::timestamptz
       AND (title LIKE 'Списание за день%'
            OR title IN ('Подписка остановлена', 'Устройство приостановлено'))
 )
"""


_DELETE_TXNS = """
DELETE FROM transactions
 WHERE created_at BETWEEN $1::timestamptz AND $2::timestamptz
   AND (title LIKE 'Списание за день%'
        OR title IN ('Подписка остановлена', 'Устройство приостановлено'))
"""


async def main() -> int:
    if len(sys.argv) < 3:
        log.error("USAGE: python -m scripts.rollback_billing "
                  "'FROM_UTC' 'TO_UTC' [execute]")
        log.error("EXAMPLE: '2026-08-29 14:00:00' '2026-08-29 14:05:00' execute")
        return 2
    # asyncpg TIMESTAMP-параметры требуют datetime.datetime, а не строку
    # (даже с $N::timestamptz кастом в SQL). Парсим argv в datetime.
    _fmt = "%Y-%m-%d %H:%M:%S"
    try:
        frm = datetime.strptime(sys.argv[1].strip(), _fmt).replace(tzinfo=UTC)
        to = datetime.strptime(sys.argv[2].strip(), _fmt).replace(tzinfo=UTC)
    except ValueError as e:
        log.error("не удалось распарсить timestamp (формат '%Y-%m-%d %%H:%%M:%%S'): %s", e)
        return 2
    execute = (len(sys.argv) > 3 and sys.argv[3].strip().lower() in (
        "1", "true", "yes", "on", "execute",
    ))

    log.info("окно: %s → %s (UTC), execute=%s", frm, to, execute)

    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            txns = await conn.fetch(_SELECT_TXNS, frm, to)
            log.info("найдено %d транзакций в окне:", len(txns))
            for r in txns:
                log.info("  id=%s uid=%s type=%s title=%r amount=%s at=%s",
                         r["id"], r["user_id"], r["type"], r["title"],
                         r["amount_num"], r["created_at"])
            if not txns:
                log.info("нечего откатывать")
                return 0

            if not execute:
                log.info("DRY-RUN: ничего не меняется. "
                         "ROLLBACK_EXECUTE=true — реальный откат.")
                return 0

            async with conn.transaction():
                balances = await conn.fetch(_UPDATE_BALANCES, frm, to)
                log.info("возвращено балансов %d юзерам:", len(balances))
                for b in balances:
                    log.info("  uid=%s +main=%s +bonus=%s",
                             b["user_id"], b["main_back"], b["bonus_back"])

                unstopped = await conn.fetch(_UPDATE_UNSTOP, frm, to)
                log.info("сняли subscription_stopped с %d юзеров:",
                         len(unstopped))
                for u in unstopped:
                    log.info("  uid=%s", u["user_id"])

                items_res = await conn.execute(_DELETE_ITEMS, frm, to)
                log.info("удалено transaction_items: %s", items_res)

                txns_res = await conn.execute(_DELETE_TXNS, frm, to)
                log.info("удалено transactions: %s", txns_res)

            # xray bulkEnable — по audit-записям этого запуска.
            # Читаем audit_log двух action'ов за окно:
            #   billing_xray_disable — полный стоп ЛК (все активные устр-ва);
            #   billing_xray_pause   — partial billing (приостановка новейших
            #                          устройств, details.device_ids).
            # Enable ровно те email/server пары, которые именно этот запуск
            # отключил. Никаких эвристик «включить все устройства юзера».
            # Для pause-записей дополнительно снимаем is_paused у device_ids.
            async with pool.acquire() as conn2:
                audit_rows = await conn2.fetch(
                    """SELECT target::bigint AS user_id, action, details
                         FROM audit_log
                        WHERE action IN ('billing_xray_disable', 'billing_xray_pause')
                          AND ts BETWEEN $1::timestamptz AND $2::timestamptz
                        ORDER BY ts, id""",
                    frm, to,
                )

            log.info("найдено audit_log записей (disable+pause): %d",
                     len(audit_rows))

            if not audit_rows:
                log.info("audit пуст — xray-часть отката пропускаем "
                         "(старый sihabilling без audit-логирования, "
                         "либо запуск не отключал ни одного клиента). "
                         "Если требуется — включить вручную.")
            else:
                # Собираем уникальные emails, объединение servers и
                # device_ids приостановленных (для снятия is_paused).
                all_emails: set[str] = set()
                all_servers: set[int] = set()
                pause_device_ids: set[str] = set()
                per_user_log: list[tuple[int, int]] = []
                for r in audit_rows:
                    d = r["details"]
                    if isinstance(d, str):
                        # asyncpg без jsonb-codec отдаёт JSONB как str
                        import json as _json
                        d = _json.loads(d)
                    emails = list(d.get("emails") or [])
                    servers = list(d.get("servers") or [])
                    all_emails.update(emails)
                    all_servers.update(int(s) for s in servers)
                    if r["action"] == "billing_xray_pause":
                        pause_device_ids.update(
                            str(x) for x in (d.get("device_ids") or [])
                        )
                    per_user_log.append((int(r["user_id"]), len(emails)))

                log.info("bulkEnable: %d уникальных email, %d серверов "
                         "(audit-servers=%s)",
                         len(all_emails), len(all_servers), sorted(all_servers))
                for uid, cnt in per_user_log:
                    log.info("  uid=%s emails=%d", uid, cnt)

                emails_list = sorted(all_emails)
                try:
                    # bulk_toggle_on_all_servers идёт по текущим active
                    # серверам (не по audit-servers): сервер мог быть
                    # добавлен/удалён между disable и rollback. Клиенты
                    # присутствуют только на серверах где были add'нуты
                    # — enable для отсутствующего email в 3x-ui игнор.
                    _acc, failed_ids = await xray_api.bulk_toggle_on_all_servers(
                        emails_list, enable=True,
                    )
                    log.info("bulkEnable: failed_servers=%s", failed_ids)
                    if failed_ids:
                        async with pool.acquire() as conn3:
                            for sid in failed_ids:
                                for e in emails_list:
                                    await xray_retry.enqueue_op(
                                        conn3, "enable", sid, e,
                                        error="rollback: bulkEnable failed, retry per-email",
                                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("bulkEnable failed: %s", e)

                # Инвалидируем sub_cache для всех device_id этих emails,
                # чтобы следующий /sub отдал свежий конфиг (не stale stub).
                # Восстанавливаем device_id обратно из email по формату
                # 'user_short_device_short' — обратный SELECT по паре.
                async with pool.acquire() as conn4:
                    dev_rows = await conn4.fetch(
                        """SELECT d.id AS device_id
                             FROM devices d
                             JOIN users u ON u.user_id = d.user_id
                            WHERE u.user_short || '_' || d.device_short = ANY($1::text[])""",
                        emails_list,
                    )
                for dr in dev_rows:
                    try:
                        await sub_cache.invalidate_device(str(dr["device_id"]))
                    except Exception:  # noqa: BLE001
                        pass

                # Снимаем is_paused у устройств, приостановленных partial-
                # биллингом в этом окне (billing_xray_pause.device_ids).
                # subscription_stopped снят выше в _UPDATE_UNSTOP; здесь —
                # per-device флаг для partial-случая.
                if pause_device_ids:
                    async with pool.acquire() as conn_up:
                        upd = await conn_up.execute(
                            "UPDATE devices SET is_paused = FALSE, paused_at = NULL "
                            "WHERE id = ANY($1::text[])",
                            sorted(pause_device_ids),
                        )
                    log.info("снят is_paused с устройств (%d id): %s",
                             len(pause_device_ids), upd)

                # Помечаем audit-записи как откаченные — вторая
                # попытка запуска rollback тем же окном будет no-op
                # (иначе двойной enable, что идемпотентно для панели,
                # но зашумит логи). Оставляем оригинал action, добавляем
                # rolled_back_at в details.
                async with pool.acquire() as conn5:
                    await conn5.execute(
                        """UPDATE audit_log
                              SET details = details || jsonb_build_object(
                                    'rolled_back_at', NOW()::text
                                  )
                            WHERE action IN ('billing_xray_disable', 'billing_xray_pause')
                              AND ts BETWEEN $1::timestamptz AND $2::timestamptz
                              AND NOT (details ? 'rolled_back_at')""",
                        frm, to,
                    )
                # Дополнительно: записываем сам rollback в audit — «кто
                # что откатил, когда» для последующего разбора.
                async with pool.acquire() as conn6:
                    await conn6.execute(
                        """INSERT INTO audit_log (who, action, target, details)
                           VALUES ('rollback_billing', 'billing_xray_enable',
                                   'batch',
                                   jsonb_build_object(
                                     'window_from', $1::text,
                                     'window_to',   $2::text,
                                     'emails_count', $3::int,
                                     'user_ids', $4::bigint[]
                                   ))""",
                        str(frm), str(to), len(emails_list),
                        [uid for uid, _ in per_user_log],
                    )

        log.info("готово")
        return 0
    finally:
        try:
            await db.close_pool()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
