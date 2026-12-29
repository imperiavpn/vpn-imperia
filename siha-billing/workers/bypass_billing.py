"""Phase 5 — месячный биллинг БС/обход-тарифов (sihabypass.timer, раз в день).

Отдельная ветка от подневного `stores/billing.py` (там `billing_period='month'`
исключён из `_BULK_BILLING_SQL`). Решения — чистая
`stores.bypass.plan_monthly_actions` (тестируемый путь = боевой). Dry-run по
умолчанию (`BYPASS_BILLING_ENABLED=false`): считает renew/expire/keep, но НЕ
списывает и не отключает.

Механика (реальный прогон):
  • renew  — списать цену по сетке (main→bonus), `expires_at`=next_monthly_expiry,
             `is_paused=FALSE`, re-enable клиента в панели (best-effort);
  • expire — `is_paused=TRUE` + bulkDisable в панели (hard-stop);
  • keep   — ещё оплачено, ничего не делаем.

Объём месячных подписок мал → пер-устройственный цикл (не bulk-SQL как подневный).
"""
from __future__ import annotations

from core.log_setup import configure_logging
import asyncio
import logging
from datetime import UTC, datetime

from core import config, db
from stores import bypass, bypass_settings, short_uuid, users_store

log = logging.getLogger("bypass_billing")

_SELECT = """
    SELECT d.id AS device_id, d.user_id, d.client_uuid,
           d.expires_at,
           COALESCE(d.auto_renew, TRUE) AS auto_renew,
           COALESCE(d.is_paused, FALSE) AS was_paused,
           COALESCE(d.delete_on_expiry, FALSE) AS delete_on_expiry,
           COALESCE(d.user_count, 1) AS user_count,
           COALESCE(d.data_quota_gb_bonus, 0) AS bonus,
           d.assigned_server_ids,
           p.name AS plan_name,
           p.data_quota_gb, p.quota_tiers, p.price_tiers,
           (COALESCE(u.balance_main, 0) + COALESCE(u.balance_bonus, 0)) AS balance,
           u.user_short, d.device_short
      FROM devices d
      JOIN plans p ON p.id = d.plan_id
      JOIN users u ON u.user_id = d.user_id
     WHERE COALESCE(p.billing_period, 'day') = 'month'
       -- Заморозка по спору (Platega Disputed): пока спор идёт, месячные тоже НЕ
       -- трогаем (не продлеваем/не экспарим/не списываем). Разморозка → обычный ход.
       AND COALESCE(u.is_frozen, FALSE) = FALSE
       -- DEBUG-ключи (админ-проверка выдачи) не продлеваются/не экспарятся.
       AND COALESCE(d.is_debug, FALSE) = FALSE
       -- Ленивая активация: pending-подписка (activated_at IS NULL — не оплачена,
       -- спишется при первом /sub) не продлевается/не экспарится. Флаг OFF → все
       -- activated_at NOT NULL (бэкофилл migrate) → без изменений поведения.
       AND d.activated_at IS NOT NULL
       -- БОНУС/пробные (is_bonus) месячные НЕ трогаем: их жизненным циклом рулит
       -- bonus-пайплайн — sihabonus (почасово, bonus_lifecycle) + daily backstop
       -- (_CONVERT_BONUS_SQL). Он в час/день истечения КОНВЕРТИТ устройство в
       -- тариф-приёмник (is_bonus→FALSE, plan_id=приёмник, expires_at=NOW()), и
       -- только ПОСЛЕ этого sihabypass видит его как обычное месячное и списывает
       -- за месяц. Без этого гейта sihabypass мог ПРОДЛИТЬ ещё-бонусное устройство
       -- как его бонус-тариф (без конверсии) — боевой баг с месячными пробными.
       AND COALESCE(d.is_bonus, FALSE) = FALSE
"""

_GB_BYTES = 1024 ** 3


async def run_bypass_billing() -> dict:
    """Compatibility entry point. No database or panel calls after the switch to orders."""
    log.info("Legacy periodic charges disabled: run_bypass_billing")
    return {"status":"disabled","charged":0}


def _carry_item(r: dict) -> dict | None:
    """Из строки устройства → данные для сброса/переноса (email, квота тира,
    текущий пакет). None если у устройства нет user_short/device_short."""
    if not (r.get("user_short") and r.get("device_short")):
        return None
    return {
        "device_id": r["device_id"],
        # vless-id на нодах = COALESCE(client_uuid, device_id): мигрированный короткий
        # id не должен вернуться к длинному device_id при месячном re-add обхода.
        "vless_id": short_uuid.effective_vless_id(r["device_id"], r.get("client_uuid")),
        "email": users_store.email_for_device(r["user_short"], r["device_short"]),
        "base_gb": bypass.tier_quota_gb(
            r["user_count"], users_store._parse_price_tiers(r["quota_tiers"]),
            r["data_quota_gb"]),
        "bonus": int(r["bonus"] or 0),
        # exit-серверы (non-origin) устройства — для per-exit провижена origin
        # (авто-дубли + СВОБОДА), origin отфильтруется в _reset_and_carry.
        "assigned": [int(x) for x in (r.get("assigned_server_ids") or [])],
    }


async def _origin_used() -> tuple[list[int], dict[str, int]]:
    """(origin_ids, used_by_email) — суммарный used (up+down, байты) по всем
    origin-нодам. Пустой origin_ids → ([], {})."""
    from panel import xray_api
    from stores import server_store

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        origin_ids = await server_store.origin_server_ids(conn)
    if not origin_ids:
        return [], {}
    origins = [s for s in await server_store.get_active_servers()
               if s.get("id") in origin_ids]
    used_by_email: dict[str, int] = {}
    for s in origins:
        try:
            tr = await xray_api.get_client_traffics(s)
        except Exception as e:
            log.warning("get_client_traffics %s fail: %s", s.get("name"), e)
            continue
        for email, v in tr.items():
            used_by_email[email] = used_by_email.get(email, 0) + \
                int(v.get("up", 0) or 0) + int(v.get("down", 0) or 0)
    return list(origin_ids), used_by_email


async def _dry_run_carry_preview(drows: list[dict]) -> None:
    """Read-only превью сброса/переноса для ВСЕХ месячных устройств (dry-run):
    показывает, сколько бы перенеслось, если сбросить сейчас. Ничего не пишет."""
    from stores import bypass as _bp
    origin_ids, used_by_email = await _origin_used()
    if not origin_ids:
        log.info("[dry-run carry] origin-нод нет — превью переноса недоступно")
        return
    for r in drows:
        it = _carry_item(r)
        if not it or int(it["base_gb"] or 0) <= 0:
            continue
        used_gb = used_by_email.get(it["email"], 0) // _GB_BYTES
        new_bonus = _bp.carry_bonus_gb(used_gb, it["base_gb"], it["bonus"])
        log.info("[dry-run carry] dev=%s email=%s used=%dГБ квота=%d пакет %d→%d "
                 "(при сбросе totalGB=%d)", it["device_id"], it["email"], used_gb,
                 it["base_gb"], it["bonus"], new_bonus, it["base_gb"] + new_bonus)


async def _reset_and_carry(renew_items: list[dict]) -> None:
    """Месячный сброс трафика продлённых устройств на origin + перенос пакета.

    Порядок важен: СНАЧАЛА читаем used (панельный счётчик за прошлый месяц),
    считаем перенос `bypass.carry_bonus_gb`, обновляем `data_quota_gb_bonus`,
    ПОТОМ remove+add на origin (обнуляет счётчик) с новым totalGB = квота +
    перенос. Только устройства с реальной квотой (base_gb>0). Best-effort:
    ошибка по одному не роняет остальных."""
    from panel import xray_api
    from stores import bypass as _bp

    pool = await db.get_pool()
    origin_ids, used_by_email = await _origin_used()
    if not origin_ids:
        return

    for it in renew_items:
        base_gb = int(it["base_gb"] or 0)
        if base_gb <= 0:
            continue  # безлимитный тариф — квоты/переноса нет
        used_gb = used_by_email.get(it["email"], 0) // _GB_BYTES
        new_bonus = _bp.carry_bonus_gb(used_gb, base_gb, it["bonus"])
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE devices SET data_quota_gb_bonus = $1 WHERE id = $2",
                    new_bonus, it["device_id"],
                )
            _exits = set(it.get("assigned") or []) - set(origin_ids)
            await xray_api.remove_client_by_email(
                it["email"], servers_filter=origin_ids)
            await xray_api.add_client_to_all_servers(
                it.get("vless_id") or it["device_id"], it["email"],
                servers_filter=origin_ids,
                limits=_bp.bypass_limits(base_gb, new_bonus),
                bypass_assigned_exits=_exits,
            )
            log.info("reset+carry dev=%s used=%dГБ квота=%d пакет %d→%d "
                     "(totalGB=%d)", it["device_id"], used_gb, base_gb,
                     it["bonus"], new_bonus, base_gb + new_bonus)
        except Exception as e:
            log.warning("reset+carry dev=%s fail: %s", it["device_id"], e)


async def main() -> None:
    try:
        await run_bypass_billing()
    finally:
        await db.close_pool()


if __name__ == "__main__":
    configure_logging(level=logging.INFO)
    asyncio.run(main())
