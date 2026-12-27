"""ДИАГНОСТИКА ХОСТА И ПУТИ ССЫЛКИ ПОДПИСКИ (READ-ONLY, дек-2026).

Отвечает на вопрос «почему клиенту отдалась ссылка не с того домена / не с тем
путём». Ничего НЕ меняет — только читает конфиг и БД и печатает цепочку решения
РОВНО в том порядке, в каком её проходит боевой `device_service._sub_url`:

  1) `SUB_HOST_CDN_ENABLED` + `SUB_PATH` — без них ЛЮБАЯ ссылка легаси
     `<CABINET_BASE_URL>/sub/<id>` (домены тарифов не читаются вовсе);
     печатаем и СЫРОЕ значение SUB_PATH — `_valid_sub_path` молча отбрасывает
     всё, что не РОВНО 8 букв/цифр;
  2) реестр edge-доменов (`purpose=sub`) и их привязки к тарифам — ПРИОРИТЕТ;
  3) легаси CDN-фронты с ролью «для ссылки подписки» (`role_sub`) и их тарифы —
     ⚠️ галочки «для каких тарифов» на фронте работают ТОЛЬКО вместе с этой
     ролью; роль снята → фронт как хост подписки не используется;
  4) по каждому тарифу — что получит НОВОЕ устройство;
  5) по устройствам — закреплённый (sticky) домен и ИТОГОВАЯ ссылка.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo systemctl start sihabackfill@diag_sub_url
  journalctl -u sihabackfill@diag_sub_url --since "3 min ago" --no-pager

Опц.: DIAG_DEVICE=<device_id|device_short> (разобрать конкретную подписку),
      DIAG_USER=<user_id|tg_id> (все подписки юзера),
      DIAG_SHOW=10 (сколько последних устройств печатать без фильтров).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import business_settings as bs  # noqa: E402
from core import config, db  # noqa: E402
from stores import bypass, cdn_fronts_store, device_service, edge_domains  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_sub_url")


def _plan_names(conn_rows, ids) -> str:
    names = [conn_rows.get(int(i), f"#{i}") for i in (ids or [])]
    return ", ".join(names) if names else "ВСЕ тарифы (привязок нет)"


async def main() -> None:
    show = int(os.getenv("DIAG_SHOW", "10") or 10)
    want_dev = (os.getenv("DIAG_DEVICE") or "").strip()
    want_user = (os.getenv("DIAG_USER") or "").strip()

    log.info("=" * 70)
    log.info("1) КОНФИГ (как его видит ЭТОТ процесс)")
    raw_path = bs.get_str("SUB_PATH", None)
    eff_path = config.SUB_PATH
    enabled = bool(config.SUB_HOST_CDN_ENABLED)
    log.info("   SUB_HOST_CDN_ENABLED = %s", enabled)
    log.info("   SUB_PATH: в business_settings = %r → эффективный = %r",
             raw_path, eff_path)
    if raw_path and not eff_path:
        log.warning("   ⚠️ SUB_PATH отброшен: нужно РОВНО 8 букв/цифр ASCII "
                    "(сейчас %d симв.)", len(raw_path.strip()))
    log.info("   SUB_EDGE_DOMAINS_ENABLED = %s", config.SUB_EDGE_DOMAINS_ENABLED)
    log.info("   SUB_CDN_ROLES_ENABLED    = %s",
             getattr(config, "SUB_CDN_ROLES_ENABLED", "—"))
    log.info("   CABINET_BASE_URL = %s", config.CABINET_BASE_URL)
    if not (enabled and eff_path):
        log.warning("   ⚠️ ИТОГ: новый путь ВЫКЛЮЧЕН → ВСЕ ссылки (бот, ЛК, "
                    "админка, мастер инструкции) отдаются легаси "
                    "%s/sub/<id>, домены тарифов НЕ читаются.",
                    config.CABINET_BASE_URL.rstrip("/"))

    pool = await db.get_pool()
    async with pool.acquire() as conn:
        plans = {int(r["id"]): r["name"] for r in
                 await conn.fetch("SELECT id, name FROM plans ORDER BY id")}

        log.info("=" * 70)
        log.info("2) EDGE-ДОМЕНЫ purpose=sub (приоритет над CDN-фронтами)")
        try:
            doms = await edge_domains.list_domains(conn)
        except Exception as e:  # noqa: BLE001
            doms = []
            log.warning("   не смог прочитать реестр: %r", e)
        subs = [d for d in doms if (d.get("purpose") == "sub")]
        if not subs:
            log.info("   (нет ни одного)")
        for d in subs:
            log.info("   • %s | enabled=%s | тарифы: %s", d.get("name"),
                     d.get("enabled"), _plan_names(plans, d.get("plan_ids")))

        log.info("=" * 70)
        log.info("3) CDN-ФРОНТЫ с ролью «для ссылки подписки» (role_sub)")
        fronts = await cdn_fronts_store.list_fronts(conn, enabled_only=True)
        role_sub = bypass.sub_role_fronts(fronts)
        if not role_sub:
            log.info("   (ни у одного включённого фронта роли нет)")
        for f in role_sub:
            log.info("   • %s | тарифы: %s", f.get("domain"),
                     _plan_names(plans, f.get("plan_ids")))
        no_role = [f for f in fronts
                   if f.get("domain") and not f.get("role_sub") and f.get("plan_ids")]
        for f in no_role:
            log.warning("   ⚠️ %s: галочки тарифов стоят (%s), но роль «для ссылки "
                        "подписки» СНЯТА → как хост /sub не используется",
                        f.get("domain"), _plan_names(plans, f.get("plan_ids")))

        log.info("=" * 70)
        log.info("4) ЧТО ПОЛУЧИТ НОВОЕ УСТРОЙСТВО КАЖДОГО ТАРИФА")
        for pid, pname in plans.items():
            try:
                pd = await edge_domains.sub_domains_for_plan(conn, pid)
            except Exception:  # noqa: BLE001
                pd = []
            pf = bypass.fronts_for_plan(role_sub, pid)
            if pd:
                src = "edge-домены: " + ", ".join(x.get("name") for x in pd)
            elif pf:
                src = "CDN-фронты role_sub: " + ", ".join(x.get("domain") for x in pf)
            else:
                src = "НЕТ домена → мастер " + config.CABINET_BASE_URL
            log.info("   • %-22s → %s", f"{pname} (#{pid})", src)

        log.info("=" * 70)
        log.info("5) ИТОГОВЫЕ ССЫЛКИ УСТРОЙСТВ")
        if want_dev:
            # Принимаем и полный device_id, и короткий device_short («2B65») —
            # владелец видит в боте/админке именно короткий.
            rows = await conn.fetch(
                "SELECT id, user_id, plan_id, device_short, sub_edge_domain_id, "
                "sub_front_id FROM devices "
                " WHERE id = $1 OR UPPER(device_short) = UPPER($1)", want_dev)
        elif want_user:
            rows = await conn.fetch(
                "SELECT d.id, d.user_id, d.plan_id, d.device_short, "
                "       d.sub_edge_domain_id, d.sub_front_id "
                "  FROM devices d JOIN users u ON u.user_id = d.user_id "
                " WHERE u.user_id::text = $1 OR u.tg_id::text = $1 "
                " ORDER BY d.created_at DESC", want_user)
        else:
            rows = await conn.fetch(
                "SELECT id, user_id, plan_id, device_short, sub_edge_domain_id, "
                "sub_front_id FROM devices ORDER BY created_at DESC LIMIT $1", show)
        if not rows:
            log.info("   (ничего не нашлось по фильтру)")
        for r in rows:
            url = await device_service._sub_url(r["id"], conn)
            log.info("   • %s (user=%s, тариф=%s) sticky: edge=%s front=%s",
                     r["device_short"], r["user_id"],
                     plans.get(int(r["plan_id"]), "—") if r["plan_id"] else "—",
                     r["sub_edge_domain_id"], r["sub_front_id"])
            log.info("     → %s", url)
    log.info("=" * 70)


if __name__ == "__main__":
    asyncio.run(main())
