"""Разовый хил: мигрированные (short_uuid) устройства, повешенные на ноду под
ДЛИННЫМ `device_id` вместо короткого `client_uuid`.

Контекст (окт-2026): до фикса `e239f50` пути ре-провижна (`resync`/`rebalance` при
добавлении ноды в тариф и др.) вешали клиента под сырым `device_id`. У мигрированного
устройства `client_uuid` короткий, а `device_id` длинный → на ДОБАВЛЕННОЙ ПОСЛЕ
миграции ноде клиент оказался под длинным id. Его приложение несёт короткий id →
через эту ноду не аутентифицируется (но работает через ОСТАЛЬНЫЕ назначенные ноды —
не выпадает). `e239f50`/`_add_migrated_client` чинят будущие добавления; этот скрипт —
разовая чистка уже повешенных неправильно.

Что делает: по каждой активной назначенной ноде читает РЕАЛЬНЫЙ vless-id клиента
(`settings.clients[].id`) и сравнивает с `client_uuid`. Рассинхрон (id на ноде ≠
client_uuid) у МИГРИРОВАННОГО устройства → баг. Чинит ТОЛЬКО рассинхронные ноды (верно
висящих и немигрированных НЕ трогает): снимает канонический email на этой ноде +
`device_service._add_migrated_client` воспроизводит пост-миграционную раскладку —
`email`→короткий `client_uuid`, а для МУЛЬТИ-подписки (user_count>1) ещё
`email(old)`→длинный `device_id` (чтобы не обновившие приложение участники тоже
получили ноду), с правильным тарифом/лимитами (как `migrate_node_uuid`).

Только `client_uuid IS NOT NULL` (мигрированные). Немигрированные (эффективный id =
device_id) НЕ трогаем — у них длинный id на ноде КОРРЕКТЕН, долечит ленивая миграция
на /sub. Идемпотентно: где id уже совпадает — пропуск.

Запуск (prod, через systemd — иначе config.py не получит секреты из credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  # DRY-RUN (только отчёт о рассинхроне, НИЧЕГО не меняет):
  sudo systemctl start sihabackfill@heal_short_uuid_nodes
  journalctl -u sihabackfill@heal_short_uuid_nodes --since "2 min ago" --no-pager
  # ПРИМЕНИТЬ:
  sudo systemctl set-environment HEAL_APPLY=true
  sudo systemctl start sihabackfill@heal_short_uuid_nodes
  sudo systemctl unset-environment HEAL_APPLY
  journalctl -u sihabackfill@heal_short_uuid_nodes --since "2 min ago" --no-pager
"""

import asyncio
import logging
import os
import sys
from pathlib import Path

# scripts/ → корень проекта на уровень выше.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db, http_client  # noqa: E402
from panel import xray_api  # noqa: E402
from stores import device_service, server_store, short_uuid  # noqa: E402

logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("heal_short_uuid_nodes")


async def _panel_ids(client, server) -> dict[str, str] | None:
    """{email: vless_id} всех клиентов панели (из settings.clients[].id). None —
    если нет авторизации/сбой (сервер пропускаем, НЕ считаем рассинхроном)."""
    try:
        base_url = xray_api._base_url(server)
        auth = await xray_api.get_auth_kwargs(client, server)
        if not auth:
            return None
        inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server["name"])
    except Exception as e:  # noqa: BLE001
        log.warning("панель %s недоступна: %s", server.get("name"), e)
        return None
    out: dict[str, str] = {}
    for inb in inbounds or []:
        settings = xray_api._parse_json_field(inb.get("settings")) or {}
        for c in settings.get("clients") or []:
            email = c.get("email")
            cid = c.get("id")
            if email and cid:
                out[email] = str(cid)
    return out


async def main() -> None:
    apply = str(os.environ.get("HEAL_APPLY", "")).strip().lower() in ("1", "true", "yes", "on")
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT d.id, d.client_uuid, u.user_short, d.device_short,
                          d.assigned_server_ids,
                          COALESCE(d.user_count, 1)            AS user_count,
                          COALESCE(p.is_bypass, FALSE)         AS is_bypass,
                          p.data_quota_gb, p.quota_tiers,
                          COALESCE(d.data_quota_gb_bonus, 0)   AS bonus_gb,
                          COALESCE(p.name, 'Standard')         AS tariff
                     FROM devices d
                     JOIN users u ON u.user_id = d.user_id
                     LEFT JOIN plans p ON p.id = d.plan_id
                    WHERE d.client_uuid IS NOT NULL
                      AND u.user_short IS NOT NULL AND d.device_short IS NOT NULL
                      AND COALESCE(u.is_deleted, FALSE) = FALSE"""
            )
            origin_ids = set(await server_store.origin_server_ids(conn))

        # email → детали устройства
        devs: dict[str, dict] = {}
        for r in rows:
            email = f"{r['user_short']}_{r['device_short']}"
            devs[email] = {
                "id": r["id"],
                "cuid": str(r["client_uuid"]),
                "assigned": {int(x) for x in (r["assigned_server_ids"] or [])},
                "user_count": int(r["user_count"] or 1),
                "is_bypass": bool(r["is_bypass"]),
                "data_quota_gb": r["data_quota_gb"],
                "quota_tiers": r["quota_tiers"],
                "bonus_gb": int(r["bonus_gb"] or 0),
                "tariff": r["tariff"],
            }
        multi = sum(1 for d in devs.values() if short_uuid.migration_is_multi(d["user_count"]))
        log.info("Мигрированных устройств: %d (из них мульти user_count>1: %d). apply=%s",
                 len(devs), multi, apply)

        servers = await server_store.get_active_servers()
        servers_by_id = {int(s["id"]): s for s in servers}
        relevant: set[int] = set()
        for d in devs.values():
            relevant |= d["assigned"]

        client = await http_client.get_xray_client()
        panel_ids: dict[int, dict[str, str]] = {}
        for sid in sorted(relevant):
            srv = servers_by_id.get(sid)
            if srv:
                ids = await _panel_ids(client, srv)
                if ids is not None:
                    panel_ids[sid] = ids

        # Рассинхрон: email есть на ноде (sid ∈ assigned) под id ≠ client_uuid.
        # (email НЕТ на ноде → «missing», его доаддит reconcile/rebalance штатно — не наш кейс.)
        drift_by_email: dict[str, set[int]] = {}
        for email, d in devs.items():
            for sid in sorted(d["assigned"]):
                ids = panel_ids.get(sid)
                if ids is None:
                    continue  # сервер недоступен/не активен — не трогаем
                pid = ids.get(email)
                if pid is not None and pid != d["cuid"]:
                    drift_by_email.setdefault(email, set()).add(sid)

        total_drift = sum(len(v) for v in drift_by_email.values())
        by_node: dict[int, int] = {}
        for nodes in drift_by_email.values():
            for sid in nodes:
                by_node[sid] = by_node.get(sid, 0) + 1
        log.info("Рассинхрон id (нода ≠ client_uuid): %d записей, %d устройств, %d нод.",
                 total_drift, len(drift_by_email), len(by_node))
        for sid, cnt in sorted(by_node.items()):
            nm = (servers_by_id.get(sid) or {}).get("name") or sid
            log.info("  нода #%s (%s): %d", sid, nm, cnt)
        shown = 0
        for email, nodes in drift_by_email.items():
            if shown >= 50:
                log.info("  … ещё %d устройств (показаны первые 50)", len(drift_by_email) - 50)
                break
            d = devs[email]
            kind = "мульти" if short_uuid.migration_is_multi(d["user_count"]) else "single"
            log.info("  %s [%s] ноды=%s → id должно=%s", email, kind, sorted(nodes), d["cuid"])
            shown += 1

        if not drift_by_email:
            log.info("Рассинхрона нет — чинить нечего.")
            return
        if not apply:
            log.info("DRY-RUN: ничего не менял. Для чистки — HEAL_APPLY=true (см. docstring).")
            return

        # APPLY: по каждому устройству снять канонический email на рассинхронных нодах +
        # воспроизвести пост-миграционную раскладку (short + email(old) для мульти).
        healed = 0
        for email, nodes in drift_by_email.items():
            d = devs[email]
            limits = device_service._rotate_bypass_limits(
                d["is_bypass"], d["user_count"], d["quota_tiers"],
                d["data_quota_gb"], d["bonus_gb"])
            bypass_exits = (nodes - origin_ids) if d["is_bypass"] else None
            try:
                await xray_api.remove_client_by_email(email, servers_filter=nodes)
                await device_service._add_migrated_client(
                    d["id"], email, nodes,
                    client_uuid=d["cuid"], user_count=d["user_count"],
                    tariff=d["tariff"], limits=limits,
                    bypass_exits=bypass_exits, actor="heal")
                healed += 1
            except Exception as e:  # noqa: BLE001
                log.warning("heal %s nodes=%s fail: %s", email, sorted(nodes), e)
        log.info("ГОТОВО: вылечено устройств %d / %d. Проверь панель нод — записи теперь "
                 "под коротким id (+ email(old) для мульти).", healed, len(drift_by_email))
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
