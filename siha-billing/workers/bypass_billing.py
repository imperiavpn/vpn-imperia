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
    enabled = bool(config.BYPASS_BILLING_ENABLED)
    now = datetime.now(UTC)
    prices = bypass_settings.tier_prices()
    pool = await db.get_pool()
    # Ленивая активация: приостановленные месячные подписки НЕ воскрешаем ночным
    # прогоном — возобновление ТОЛЬКО по первому /sub (resume_device_on_sub). См.
    # bypass.plan_monthly_actions(deferred=) → action 'hold' для was_paused.
    deferred = bool(config.DEFERRED_ACTIVATION_ENABLED)
    stats = {"total": 0, "keep": 0, "renew": 0, "expire": 0, "hold": 0,
             "delete": 0, "charged": 0.0, "dry_run": not enabled}

    async with pool.acquire() as conn:
        drows = [dict(r) for r in await conn.fetch(_SELECT)]
        stats["total"] = len(drows)
        actions = bypass.plan_monthly_actions(drows, now, prices, deferred=deferred)

        renew_emails: list[str] = []
        renew_items: list[dict] = []   # для месячного сброса трафика + переноса пакета
        expire_ids: list[str] = []
        expire_new: list[dict] = []    # ВПЕРВЫЕ останавливаемые → запись в историю
        delete_rows: list[dict] = []   # отложенное удаление (delete_on_expiry) по истечении
        for a, r in zip(actions, drows, strict=True):
            stats[a["action"]] = stats.get(a["action"], 0) + 1
            if a["action"] == "delete":
                # Подписка помечена «Удалить» (delete_on_expiry) и оплаченный месяц
                # кончился → удаляем (xray-очистка + история) вместо паузы.
                delete_rows.append(r)
                continue
            if a["action"] == "renew":
                if enabled:
                    _rtitle, _rdesc = bypass.monthly_renew_note(
                        r.get("plan_name"), r.get("device_short"),
                        r.get("user_count"))
                    async with conn.transaction():
                        charged = await users_store.charge_activation(
                            conn, a["user_id"], float(a["charge"]),
                            _rtitle, _rdesc,
                        )
                        await conn.execute(
                            "UPDATE devices SET expires_at = $1, is_paused = FALSE "
                            "WHERE id = $2",
                            a["new_expiry"], a["device_id"],
                        )
                    stats["charged"] += charged
                    it = _carry_item(r)
                    if it:
                        renew_emails.append(it["email"])
                        renew_items.append(it)
            elif a["action"] == "expire":
                expire_ids.append(a["device_id"])
                # История — только для впервые останавливаемых (иначе давно истёкшее
                # устройство писало бы запись каждый ежедневный прогон воркера).
                if not r.get("was_paused"):
                    expire_new.append(r)

        if enabled and expire_ids:
            await conn.execute(
                "UPDATE devices SET is_paused = TRUE WHERE id = ANY($1::text[])",
                expire_ids,
            )
            # Запись «Месячная подписка остановлена» в историю (даже без денег /
            # при снятом автопродлении) — чтобы стоп был виден в ЛК.
            for er in expire_new:
                _title, _desc = bypass.monthly_expire_note(
                    er.get("device_short"), bool(er.get("auto_renew", True)))
                await conn.execute(
                    "INSERT INTO transactions (user_id, type, title, description) "
                    "VALUES ($1, 'action', $2, $3)",
                    int(er["user_id"]), _title, _desc)
            try:
                await users_store.pause_devices_xray_disable(conn, expire_ids)
            except Exception as e:  # best-effort: БД помечена, панель досинкается reconcile
                log.warning("pause on expire fail: %s", e)
            # Сброс кэша /sub у остановленных месячных — как в подневном run_billing
            # (иначе при длинном TTL кэша клиент получал бы рабочую конфигурацию до
            # истечения TTL, хотя подписка уже остановлена). O(1) invalidate_response.
            try:
                from stores import sub_cache
                for _eid in expire_ids:
                    await sub_cache.invalidate_response(str(_eid))
            except Exception as e:  # noqa: BLE001 — флаш не критичен
                log.warning("bypass expire: сброс кэша /sub не удался: %s", e)

        # Отложенное удаление месячных (delete_on_expiry) по истечении оплаченного
        # месяца → delete_device (та же очистка, что в ЛК/боте: xray + снапшот + история).
        if enabled and delete_rows:
            from stores import device_service
            for dr in delete_rows:
                try:
                    await device_service.delete_device(
                        conn, int(dr["user_id"]), dr["device_id"])
                except Exception as e:
                    log.warning("delete_on_expiry (monthly) fail dev=%s: %s",
                                dr.get("device_id"), e)

    # re-enable продлённых — вне acquire (сетевой HTTP), best-effort.
    if enabled and renew_emails:
        try:
            from panel import xray_api
            from stores import server_store
            for s in await server_store.get_active_servers():
                try:
                    await xray_api.bulk_enable_clients(s, renew_emails)
                except Exception as e:
                    log.warning("re-enable on %s fail: %s", s.get("name"), e)
        except Exception as e:
            log.warning("re-enable renewed fail: %s", e)

    # Месячный сброс трафика на origin + перенос докупленного пакета (Вариант A).
    # Панель НЕ сбрасываем автоматически («Никогда») — делаем тут, СНАЧАЛА прочитав
    # used, потом remove+add (обнуляет счётчик) с новым totalGB = квота + перенос.
    # Бекенд-статистика (30/60д, lifetime) не страдает: коллектор reset-safe.
    if enabled and config.SUB_CDN_ENABLED and renew_items:
        await _reset_and_carry(renew_items)

    if not enabled:
        log.info("DRY-RUN (BYPASS_BILLING_ENABLED=false): решения посчитаны, "
                 "ничего не списано/не отключено")
        for a, r in zip(actions, drows, strict=True):
            log.info("[dry-run] dev=%s action=%s expires=%s",
                     r["device_id"], a["action"], r.get("expires_at"))
        if config.SUB_CDN_ENABLED:
            await _dry_run_carry_preview(drows)
    log.info("bypass billing done: %s", stats)
    return stats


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
