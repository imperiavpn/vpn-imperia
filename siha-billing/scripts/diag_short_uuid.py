"""ДИАГНОСТИКА short_uuid-миграции на нодах (READ-ONLY, ноя-2026).

Ничего НЕ меняет — только читает панели всех нод и сверяет id клиентов с БД, чтобы
понять:
  • у каких МИГРИРОВАННЫХ устройств (`client_uuid` задан = короткий) на какой-либо
    ноде висит ДЛИННЫЙ `device_id` (РАССИНХРОН — как у `58925EF_7DED`);
  • у каких миграция НЕПОЛНАЯ (не на всех доступных assigned-нодах короткий id);
  • сколько НЕмигрированных (`client_uuid=NULL`), из них бездействующих >порога;
  • где ещё живы `(old)`-записи (длинный id, оставленный для не-обновивших мульти);
  • ORPHAN — per-device emails на нодах, которых нет в БД.
+ сводка «на каких нодах копится длинный» → подсказка ПОЧЕМУ (баг re-provision до
  `e239f50`: ноду добавили в тариф ПОСЛЕ миграции → клиент повешен под сырым длинным).

🔒 Трогаем ТОЛЬКО per-device emails (`node_cleanup.classify_email`); lifeline/
bridge-vision/TEST/ручные — игнор.

Запуск (prod, через systemd — нужен credstore):
  sudo cp scripts/systemd/sihabackfill@.service /etc/systemd/system/ && sudo systemctl daemon-reload
  sudo systemctl start sihabackfill@diag_short_uuid
  journalctl -u sihabackfill@diag_short_uuid --since "3 min ago" --no-pager
Опц.: DIAG_INACTIVE_DAYS=30 (порог «бездействует»), DIAG_SHOW=50 (сколько детально).
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import config  # noqa: E402
from core import db, http_client  # noqa: E402
from panel import xray_api  # noqa: E402
from stores import node_cleanup, server_store  # noqa: E402

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("diag_short_uuid")


async def _panel_ids(client, server) -> dict[str, str] | None:
    """{email: vless_id} всех клиентов панели ноды (settings.clients[].id). None — сбой."""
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
            email, cid = c.get("email"), c.get("id")
            if email and cid:
                out[str(email)] = str(cid)
    return out


async def main() -> None:
    inactive_days = int(os.environ.get("DIAG_INACTIVE_DAYS", "30") or 30)
    show = int(os.environ.get("DIAG_SHOW", "50") or 50)
    now = datetime.now(UTC)
    pool = await db.get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT d.id AS device_id, d.client_uuid, d.user_id,
                          u.user_short, d.device_short, d.assigned_server_ids,
                          COALESCE(d.user_count, 1) AS user_count,
                          d.last_online_at, d.created_at, d.expires_at
                     FROM devices d JOIN users u ON u.user_id = d.user_id
                    WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
                      AND COALESCE(u.is_deleted, FALSE) = FALSE""")

        devs: dict[str, dict] = {}
        for r in rows:
            email = f"{r['user_short']}_{r['device_short']}"
            devs[email] = {
                "device_id": str(r["device_id"]),
                "client_uuid": (str(r["client_uuid"]) if r["client_uuid"] else None),
                "user_id": int(r["user_id"]),
                "email": email,
                "assigned": {int(x) for x in (r["assigned_server_ids"] or [])},
                "user_count": int(r["user_count"] or 1),
                "last_online_at": r["last_online_at"],
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
            }
        migrated = [e for e, d in devs.items() if d["client_uuid"]]
        unmigrated = [e for e, d in devs.items() if not d["client_uuid"]]
        log.info("Устройств: %d (мигрировано: %d, НЕ мигрировано: %d). Порог бездействия: %dд.",
                 len(devs), len(migrated), len(unmigrated), inactive_days)

        servers = await server_store.get_active_servers()
        servers_by_id = {int(s["id"]): s for s in servers}
        relevant: set[int] = set()
        for d in devs.values():
            relevant |= d["assigned"]
        client = await http_client.get_xray_client()
        panel_by_sid: dict[int, dict | None] = {}
        for sid in sorted(relevant):
            srv = servers_by_id.get(sid)
            panel_by_sid[sid] = (await _panel_ids(client, srv)) if srv else None
        unreachable = [sid for sid, p in panel_by_sid.items() if p is None]
        if unreachable:
            log.warning("Недоступные ноды (пропущены в сверке): %s", sorted(unreachable))

        # Множество всех emails на каждой ноде — для ORPHAN.
        all_emails_on_nodes: set[str] = set()
        for p in panel_by_sid.values():
            if p:
                all_emails_on_nodes |= set(p.keys())

        drift: list[dict] = []
        incomplete: list[dict] = []
        old_alive: list[str] = []
        drift_by_node: dict[int, int] = {}
        drift_multi = drift_single = 0
        for email, d in devs.items():
            summ = node_cleanup.diag_device(d, d["assigned"], panel_by_sid)
            if summ["old_sids"]:
                old_alive.append(email)
            if summ["drift_sids"]:
                drift.append((email, d, summ))
                for sid in summ["drift_sids"]:
                    drift_by_node[sid] = drift_by_node.get(sid, 0) + 1
                if summ["multi"]:
                    drift_multi += 1
                else:
                    drift_single += 1
            # Рассинхрон-с-длинным ТОЖЕ неполная миграция. В `incomplete` держим
            # ТОЛЬКО неполные БЕЗ явного длинного (missing/other) — рассинхрон уже
            # посчитан отдельно; «неполных всего» = len(drift)+len(incomplete).
            if summ["incomplete"] and not summ["drift_sids"]:
                incomplete.append((email, d, summ))

        # ── РАССИНХРОН (мигрированные с длинным id на какой-либо ноде) ──
        log.info("─" * 60)
        log.info("[РАССИНХРОН] мигрированных с ДЛИННЫМ id на ноде: %d (single=%d, multi=%d)",
                 len(drift), drift_single, drift_multi)
        for i, (email, d, summ) in enumerate(drift):
            if i >= show:
                log.info("  … ещё %d (DIAG_SHOW=%d)", len(drift) - show, show)
                break

            def _nm(sid):
                return (servers_by_id.get(sid) or {}).get("name") or sid
            log.info("  %s [%s] cuid=%s dev_id=%s", email,
                     "multi" if summ["multi"] else "single",
                     (d["client_uuid"] or "")[:12], d["device_id"][:12])
            log.info("      короткий ноды=%s | ДЛИННЫЙ ноды=%s | нет=%s | (old) на=%s",
                     [f"#{s}:{_nm(s)}" for s in summ["short_sids"]],
                     [f"#{s}:{_nm(s)}" for s in summ["drift_sids"]],
                     summ["missing_sids"], summ["old_sids"])
        if drift_by_node:
            log.info("  ДЛИННЫЙ копится на нодах (кол-во устройств):")
            for sid, cnt in sorted(drift_by_node.items(), key=lambda x: -x[1]):
                log.info("    #%s (%s): %d  ← если ноду добавили в тариф ПОСЛЕ миграций → баг re-provision до e239f50",
                         sid, (servers_by_id.get(sid) or {}).get("name") or sid, cnt)

        # ── НЕПОЛНАЯ миграция (без явного длинного, но не везде короткий) ──
        log.info("─" * 60)
        incomplete_total = len(drift) + len(incomplete)
        log.info("[НЕПОЛНАЯ МИГРАЦИЯ] ВСЕГО мигрированных, но НЕ на всех доступных нодах "
                 "короткий: %d (из них рассинхрон-с-ДЛИННЫМ: %d; прочее missing/other "
                 "без длинного: %d)", incomplete_total, len(drift), len(incomplete))
        for i, (email, _d, summ) in enumerate(incomplete):
            if i >= show:
                break
            log.info("  [прочее] %s короткий=%s нет=%s посторонний=%s",
                     email, summ["short_sids"], summ["missing_sids"], summ["other_sids"])

        # ── НЕмигрированные + бездействующие кандидаты ──
        inactive = [e for e in unmigrated if node_cleanup.should_delete_inactive(
            devs[e]["client_uuid"], devs[e]["last_online_at"], devs[e]["created_at"],
            devs[e]["expires_at"], now, inactive_days)]
        log.info("─" * 60)
        log.info("[НЕмигрированные] %d; из них бездействующих >%dд И без оплаты вперёд "
                 "(кандидаты на удаление): %d", len(unmigrated), inactive_days, len(inactive))

        # ── (old) живы ──
        log.info("─" * 60)
        log.info("[(old) живы] устройств с (old)-записью на нодах: %d", len(old_alive))

        # ── ORPHAN: per-device emails на нодах без устройства в БД ──
        known = set(devs.keys()) | {f"{e}(old)" for e in devs.keys()}
        orphan = [e for e in all_emails_on_nodes
                  if node_cleanup.classify_email(e) in ("device", "old") and e not in known
                  and node_cleanup.canonical_of_old(e) not in devs]
        log.info("─" * 60)
        log.info("[ORPHAN] per-device emails на нодах, которых НЕТ в БД: %d", len(orphan))
        for e in sorted(orphan)[:show]:
            log.info("    %s", e)

        log.info("─" * 60)
        log.info("ИТОГ: неполных ВСЕГО=%d (рассинхрон-с-длинным=%d + прочее=%d), "
                 "немигр-неактив=%d, (old)-живы=%d, orphan=%d. READ-ONLY — ничего не менял.",
                 incomplete_total, len(drift), len(incomplete),
                 len(inactive), len(old_alive), len(orphan))
    finally:
        await db.close_pool()


if __name__ == "__main__":
    asyncio.run(main())
