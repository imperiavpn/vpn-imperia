"""admin/edge_domains.py — роуты реестра публичных доменов (эпик разделения
доменов/IP) + read-only «версия прода» (2.1) + ОТКАТ из админки (ноя-2026).

Домены (site/tg_app/sub/cdn) + их целевые IP (ноды+мастер) + пер-тарифные
галочки. Вся валидация/анти-локаут — в чистом `stores.edge_domains` (тест=бой);
здесь тонкий HTTP-слой: auth, разбор запроса, вызов стора, audit_log.

Откат: выбор версии (prod-ok теги) + ⭐-закрепление + одна кнопка с повторным
вводом пароля → `stores.deploy_ops.trigger_rollback` (детач через systemd-run).
Граница безопасности — чистая `deploy_versions.target_allowed` (только версии из
показанного списка). SSH-откат (`scripts/ops/rollback.sh`) остаётся как фолбэк.

⚠️ Отдельно от существующего таба «Домены» (там `domain_pool` — per-inbound
host-оверрайды). Это РАЗНЫЕ сущности.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess

from fastapi import APIRouter, Request

from api.admin._common import (
    _admin_pwd_hash,
    _is_authed,
    _need_login_json,
    audit_log,
    config,
    log,
    security_utils,
)
from core import cloudflare
from stores import deploy_ops, deploy_versions
from stores import edge_domains as ed
from stores import master_ips as mip
from stores import edge_master, edge_preflight, edge_proxy, node_orchestrator, server_store

router = APIRouter(prefix="/admin", tags=["admin"])


# ───────────────────────── Реестр доменов (CRUD) ─────────────────────────────
@router.get("/api/edge-domains")
async def api_edge_domains_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await ed.list_domains(conn)
        # Распределение устройств по sub-доменам (round-robin) — ОДИН агрегат на все.
        # fail-soft: нет колонки (миграция не прошла) → без счётчиков.
        counts: dict = {}
        try:
            rows = await conn.fetch(
                "SELECT sub_edge_domain_id AS id, COUNT(*) AS n FROM devices "
                "WHERE sub_edge_domain_id IS NOT NULL GROUP BY sub_edge_domain_id")
            counts = {r["id"]: int(r["n"]) for r in rows}
        except Exception as e:  # noqa: BLE001
            log.warning("edge_domains device-count failed: %s", e)
        master_rows = await mip.list_ips(conn)   # реестр IP мастера (с флагами)
    # desired A-records для показа (особенно Selectel-домены — вбиваются вручную).
    for d in items:
        d["a_records"] = ed.desired_a_records(d.get("targets") or [])
        d["has_plans"] = ed.purpose_has_plans(d.get("purpose"))
        if d.get("purpose") == "sub":          # сколько устройств сейчас на этом домене
            d["device_count"] = counts.get(d["id"], 0)
    # IP мастера для авто-A-записей = INBOUND из реестра master_ips; пусто → фолбэк на
    # business_settings EDGE_MASTER_IPS (легаси). master_ip_rows — полный реестр для UI.
    _inbound = mip.inbound_ips(master_rows)
    return {"status": "ok", "items": items,
            "master_ips": _inbound or ed.parse_ip_list(config.EDGE_MASTER_IPS),
            "master_ip_rows": master_rows}


@router.get("/api/master-ips")
async def api_master_ips_list(request: Request):
    """Реестр публичных IP мастера с флагами (inbound/outbound/routing)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        rows = await mip.list_ips(conn)
    # Пусто → предложить IP из легаси EDGE_MASTER_IPS (чтобы было с чего начать).
    legacy = ed.parse_ip_list(config.EDGE_MASTER_IPS)
    return {"status": "ok", "items": rows, "legacy_ips": legacy}


@router.post("/api/master-ips/save")
async def api_master_ips_save(request: Request):
    """Заменить весь набор IP мастера (валидируя инварианты: ≥1 inbound и ≥1 outbound;
    один IP → обе галочки). Тело: {ips: [{ip, inbound, outbound, routing?, note?}]}."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    rows = (body or {}).get("ips") or []
    async with request.app.state.db.acquire() as conn:
        ok, err = await mip.save_ips(conn, rows)
        if ok:
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "master_ips.save",
                target=f"n={len(rows)}",
                details={"inbound": mip.inbound_ips(rows),
                         "outbound": mip.outbound_ips(rows)})
    if not ok:
        return {"status": "error", "msg": err}
    return {"status": "ok"}


@router.post("/api/edge-domain/fill-from-nodes")
async def api_edge_domain_fill_from_nodes(request: Request):
    """«Пустить через ноды»: авто-добавить целевые IP домена из инвентаря нод
    (`node_targets_for_domain`). site/tg_app → все включённые ноды (вкл. origin) +
    IP мастера (`EDGE_MASTER_IPS`); sub/cdn → включённые ноды без origin. ADD
    идемпотентный (существующие цели не трогаем, лишнее удаляется вручную). Для 80
    нод — один клик вместо ручного ввода."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    async with request.app.state.db.acquire() as conn:
        # IP мастера для A-записей = INBOUND из реестра master_ips; пусто → легаси
        # EDGE_MASTER_IPS. Заблокированный IP со снятой галочкой «входящий» в DNS не попадёт.
        master_ips = (await mip.get_inbound_master_ips(conn)) or ed.parse_ip_list(config.EDGE_MASTER_IPS)
        d = await ed.get_domain(conn, int(data["domain_id"]))
        if not d:
            return {"status": "error", "msg": "домен не найден"}
        servers = await server_store.list_servers(conn)
        targets, skipped = ed.node_targets_for_domain(
            servers, d["purpose"], master_ips=master_ips)
        existing = {t["ip"] for t in (d.get("targets") or [])}
        added = 0
        for t in targets:
            if t["ip"] not in existing:
                await ed.add_target(conn, int(d["id"]), ip=t["ip"], server_id=t["server_id"])
                added += 1
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.fill_from_nodes",
            target=f"edge_domain={d['id']}",
            details={"added": added, "skipped": len(skipped), "purpose": d["purpose"]})
    msg = f"Добавлено {added} IP ({ed.fill_rule_label(d['purpose'])}). Всего целей: {len(existing) + added}."
    if skipped:
        names = ", ".join(s["name"] for s in skipped[:5])
        msg += f" Пропущено нод без IP-host: {len(skipped)} ({names}) — добавь вручную."
    if ed._purpose_includes_master(d["purpose"]) and not master_ips:
        msg += " IP мастера не заданы (EDGE_MASTER_IPS в Файлах) — мастер не добавлен."
    return {"status": "ok", "added": added, "skipped": skipped, "msg": msg}


@router.post("/api/edge-domain/save")
async def api_edge_domain_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    name = ed.normalize_domain(data.get("name"))
    purpose = (data.get("purpose") or "").strip()
    provider = (data.get("dns_provider") or "manual").strip()
    proxied = bool(data.get("proxied"))
    enabled = bool(data.get("enabled", True))
    notes = data.get("notes") or ""
    master_cert_dir = data.get("master_cert_dir") or ""
    cname_target = data.get("cname_target") or ""
    serve_lk = bool(data.get("serve_lk"))
    if not ed.valid_domain(name):
        return {"status": "error", "msg": "Неверное имя домена (пример: cdn1.edge.invalid)"}
    if not ed.valid_purpose(purpose):
        return {"status": "error", "msg": "Неверное назначение"}
    if not ed.valid_provider(provider):
        return {"status": "error", "msg": "Неверный DNS-провайдер"}
    if cname_target and not ed.valid_domain(cname_target):
        return {"status": "error", "msg": "Неверная цель CNAME (должен быть хост, напр. cdn.provider.net)"}
    # proxied имеет смысл только у Cloudflare (у Selectel/manual A-записи ручные).
    if provider != "cloudflare":
        proxied = False
    try:
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                await ed.update_domain(
                    conn, int(data["id"]), purpose=purpose, dns_provider=provider,
                    proxied=proxied, enabled=enabled, notes=notes,
                    master_cert_dir=master_cert_dir, cname_target=cname_target,
                    serve_lk=serve_lk)
                did = int(data["id"])
                act = "edge_domain.update"
            else:
                did = await ed.create_domain(
                    conn, name=name, purpose=purpose, dns_provider=provider,
                    proxied=proxied, notes=notes, master_cert_dir=master_cert_dir,
                    cname_target=cname_target, serve_lk=serve_lk)
                act = "edge_domain.create"
            await audit_log.log_action(
                conn, audit_log.admin_who(request), act,
                target=f"edge_domain={did}",
                details={"name": name, "purpose": purpose, "dns_provider": provider})
        return {"status": "ok", "id": did}
    except Exception as e:                                # noqa: BLE001
        log.warning("edge_domain save fail: %s", e)
        # UNIQUE(name) и т.п. — отдаём краткую ошибку юзеру.
        return {"status": "error", "msg": "Не удалось сохранить (дубль имени?)"}


@router.post("/api/edge-domain/delete")
async def api_edge_domain_delete(request: Request):
    """Удалить домен. СТРОГО: сначала СНИМАЕМ всё, что создали (A-записи Cloudflare +
    edge-блоки нод + master-блок). Если ХОТЬ ОДНА задача снятия провалилась — ошибку НЕ
    глотаем, строку НЕ удаляем (иначе на мёртвый домен останутся висеть A-записи/блоки).
    Строка удаляется ТОЛЬКО когда снятие A-записей И снятие раскатки (ноды+мастер) прошли
    успешно. Параметры: `cleanup=false` — снести лишь строку БД (ничего не снимать);
    `force=true` — удалить строку несмотря на провал снятия (осознанный обход — мусор
    снимешь вручную)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    cleanup = data.get("cleanup", True) is not False
    force = bool(data.get("force"))
    removed: dict = {"dns": None, "nodes": [], "master": None}
    errors: list[str] = []
    async with request.app.state.db.acquire() as conn:
        d = await ed.get_domain(conn, int(data["id"]))
    if not d:
        return {"status": "error", "msg": "домен не найден"}

    if cleanup:
        name = d["name"]
        targets = ed.cert_targets(d.get("targets") or [])
        # 1) DNS: снять A/CNAME-записи. Только Cloudflare — у Selectel/manual DNS ручной,
        #    снять программно нельзя (не наша задача → не блокируем, но предупреждаем).
        if d.get("dns_provider") == "cloudflare":
            try:
                dr = await cloudflare.delete_domain_records(name, dry_run=False)
            except Exception as e:  # noqa: BLE001 — не бросает, но на всякий
                dr = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            removed["dns"] = {"ok": bool(dr.get("ok")),
                              "removed": len((dr.get("plan") or {}).get("delete") or []),
                              "msg": dr.get("error") or ""}
            if not dr.get("ok"):
                errors.append(f"A-записи Cloudflare не сняты: {dr.get('error') or 'ошибка CF'}")
        else:
            removed["dns"] = {"ok": None,
                              "msg": f"провайдер «{d.get('dns_provider')}» — A-записи снимаются вручную в панели DNS"}

        # 2) Ноды: снять edge-блоки. Без NODE_SSH_ENABLED живьём ничего не разворачивали
        #    → снимать нечего (не блокируем).
        node_targets = [t for t in targets if not t["is_master"]]
        if node_targets and not config.NODE_SSH_ENABLED:
            removed["nodes"] = [{"ip": t["ip"], "ok": None, "msg": "SSH выкл — live-блоков нет"}
                                for t in node_targets]
        else:
            for t in node_targets:
                try:
                    r = await node_orchestrator.push_edge_site(
                        t["server_id"], name, purpose=d["purpose"],
                        sub_path=config.SUB_PATH, master_addr=config.EDGE_MASTER_ADDR,
                        cert_pem="", key_pem="", dry_run=False, remove=True)
                    ok = bool(r.get("ok"))
                    removed["nodes"].append({"ip": t["ip"], "ok": ok,
                                             "msg": r.get("error") or ""})
                    if not ok:
                        errors.append(f"нода {t['ip']}: {r.get('error') or 'edge-блок не снят'}")
                except Exception as e:  # noqa: BLE001
                    removed["nodes"].append({"ip": t["ip"], "ok": False, "msg": type(e).__name__})
                    errors.append(f"нода {t['ip']}: {type(e).__name__}")

        # 3) Мастер-блок (если мастер — цель домена).
        if any(t["is_master"] for t in targets):
            mr = await edge_master.remove_master_block(name)
            removed["master"] = {"ok": bool(mr.get("ok")), "msg": mr.get("msg") or ""}
            if not mr.get("ok"):
                errors.append(f"master-блок не снят: {mr.get('msg') or 'ошибка nginx'}")

    # СТРОГО: любая проваленная задача снятия → НЕ удаляем строку (если не force).
    if cleanup and errors and not force:
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "edge_domain.delete_blocked",
                target=f"edge_domain={d['id']}", details={"errors": errors[:6]})
        return {"status": "error", "removed": removed, "errors": errors, "can_force": True,
                "msg": "Домен НЕ удалён — снятие не прошло: " + "; ".join(errors[:4])
                       + ". Устраните причину и повторите, либо «Удалить принудительно»."}

    async with request.app.state.db.acquire() as conn:
        await ed.delete_domain(conn, int(data["id"]))
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.delete",
            target=f"edge_domain={data['id']}",
            details={"cleanup": cleanup, "force": force, "forced_over_errors": len(errors),
                     "nodes_ok": sum(1 for n in removed["nodes"] if n.get("ok"))})
    return {"status": "ok", "removed": removed, "errors": errors,
            "forced": bool(errors and force)}


@router.post("/api/edge-domain/target/add")
async def api_edge_domain_target_add(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    ip = (data.get("ip") or "").strip()
    if not ed.valid_ip(ip):
        return {"status": "error", "msg": "Неверный IP"}
    sid = data.get("server_id")
    sid = int(sid) if sid not in (None, "", "master") else None
    async with request.app.state.db.acquire() as conn:
        await ed.add_target(conn, int(data["domain_id"]), ip=ip, server_id=sid)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.target.add",
            target=f"edge_domain={data['domain_id']}",
            details={"ip": ip, "server_id": sid})
    return {"status": "ok"}


@router.post("/api/edge-domain/target/remove")
async def api_edge_domain_target_remove(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    ip = (data.get("ip") or "").strip()
    async with request.app.state.db.acquire() as conn:
        ok = await ed.remove_target(conn, int(data["domain_id"]), ip)
        if not ok:
            # Анти-локаут: это была последняя цель домена.
            return {"status": "error",
                    "msg": "Нельзя снять последнюю A-запись домена (иначе он станет недоступен)"}
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.target.remove",
            target=f"edge_domain={data['domain_id']}", details={"ip": ip})
    return {"status": "ok"}


@router.post("/api/edge-domain/plans")
async def api_edge_domain_plans(request: Request):
    """Переустановить пер-тарифные галочки (sub/cdn): через какой домен слать /sub
    для тарифа. Пусто → домен доступен всем тарифам."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    plan_ids = data.get("plan_ids") or []
    async with request.app.state.db.acquire() as conn:
        await ed.set_plans(conn, int(data["domain_id"]), plan_ids)
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.plans",
            target=f"edge_domain={data['domain_id']}",
            details={"plan_ids": [int(p) for p in plan_ids]})
    return {"status": "ok"}


# ──────────── Раскатка серта+прокси на ноды (LIVE-INFRA, dry-run деф.) ────────
@router.post("/api/edge-domain/deploy")
async def api_edge_domain_deploy(request: Request):
    """Раскатать (серт+nginx-прокси) edge-домен на его ЦЕЛЕВЫЕ НОДЫ. Серт берётся с
    МАСТЕРА (выпуск на мастере + раздача), конфиг строит edge_proxy, запись — node-agent
    `set-edge-site` (nginx -t + откат). dry_run=True (деф.) — ноды только показывают, что
    изменят. remove=True — снять. За NODE_SSH_ENABLED. Мастер (цель без server_id)
    настраивается ОТДЕЛЬНО (рунбук sub-cdn-host.md) — тут только ноды."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = data.get("dry_run", True) is not False
    remove = bool(data.get("remove"))
    async with request.app.state.db.acquire() as conn:
        d = await ed.get_domain(conn, int(data["domain_id"]))
    if not d:
        return {"status": "error", "msg": "домен не найден"}
    master_addr = config.EDGE_MASTER_ADDR
    if not remove and not master_addr:
        return {"status": "error",
                "msg": "Не задан EDGE_MASTER_ADDR (стабильный адрес мастера для proxy_pass) "
                       "в business_settings — иначе петля. Пример: stability.service.invalid"}
    # Серт мастера (только для раскатки). master_cert_dir (пер-домен) важнее дефолта.
    cert_pem = key_pem = ""
    if not remove:
        fc, kp = edge_proxy.master_cert_paths(
            d["name"], d.get("master_cert_dir") or "", config.EDGE_CERT_MASTER_TMPL)
        try:
            with open(fc, encoding="utf-8") as f:
                cert_pem = f.read()
            with open(kp, encoding="utf-8") as f:
                key_pem = f.read()
        except Exception as e:  # noqa: BLE001
            return {"status": "error",
                    "msg": f"Серт мастера не прочитан ({fc}): {type(e).__name__}. Выпусти серт "
                           f"на мастере или задай «путь серта на мастере» в карточке домена."}
    # Цели — только НОДЫ (server_id не NULL); мастер настраивается отдельно.
    node_targets = [t for t in ed.cert_targets(d.get("targets") or []) if not t["is_master"]]
    had_master = any(t["is_master"] for t in ed.cert_targets(d.get("targets") or []))
    if not node_targets:
        return {"status": "error",
                "msg": "Нет целевых НОД (только мастер/пусто). Добавь ноды в цели домена."}
    serve_lk = bool(d.get("serve_lk"))
    results = []
    for t in node_targets:
        r = await node_orchestrator.push_edge_site(
            t["server_id"], d["name"], purpose=d["purpose"],
            sub_path=config.SUB_PATH, master_addr=master_addr,
            cert_pem=cert_pem, key_pem=key_pem, dry_run=dry, remove=remove,
            serve_lk=serve_lk)
        results.append({"ip": t["ip"], **r})
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.deploy",
            target=f"edge_domain={d['id']}",
            details={"dry_run": dry, "remove": remove, "nodes": len(node_targets),
                     "ok": sum(1 for r in results if r.get("ok"))})
    out = {"status": "ok", "results": results}
    # Мастер — тоже цель: настраиваем его server-блок АВТО (edge_master, бэкенд на мастере).
    # Раньше было «делай руками по sub-cdn-host.md». dry_run — только анонс.
    if had_master:
        if dry:
            out["master_note"] = "Мастер в целях: при живой раскатке server-блок на мастере настроится авто."
        elif remove:
            mr = await edge_master.remove_master_block(d["name"])
            out["master_note"] = ("master-блок снят с мастера" if mr.get("ok")
                                   else f"master-блок НЕ снят: {mr.get('msg')}")
        else:
            mr = await edge_master.sync_master_block(
                d["name"], purpose=d["purpose"], sub_path=config.SUB_PATH,
                master_cert_dir=d.get("master_cert_dir") or "", serve_lk=serve_lk)
            out["master_note"] = ("✅ master-блок настроен (серт домена + proxy на sihaweb)"
                                  if mr.get("ok")
                                  else f"⚠️ master-блок НЕ настроен: {mr.get('msg')}")
    return out


# ──────────── Pre-flight: проверка нод ДО постановки A-записей ───────────────
@router.post("/api/edge-domain/preflight")
async def api_edge_domain_preflight(request: Request):
    """Проверить, что проксирование edge-домена через КАЖДУЮ цель работает: верный
    серт (SNI домена, не маскировка) + запрос доходит до мастера (не 502/не петля).
    curl с мастера `--resolve <domain>:443:<ip>`. `scope`: 'targets' (деф. — текущие
    цели/A-записи) | 'candidates' (что добавит «Пустить через ноды»). Ловит
    мульти-IP/битый-серт/петлю ДО того, как клиенты попадут на сломанную ноду."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    scope = (data.get("scope") or "targets").strip()
    master_ips = ed.parse_ip_list(config.EDGE_MASTER_IPS)
    async with request.app.state.db.acquire() as conn:
        d = await ed.get_domain(conn, int(data["domain_id"]))
        if not d:
            return {"status": "error", "msg": "домен не найден"}
        servers = await server_store.list_servers(conn)
    name_by_sid = {int(s["id"]): (s.get("name") or s.get("host") or f"#{s['id']}")
                   for s in servers}
    if scope == "candidates":
        cand, _sk = ed.node_targets_for_domain(servers, d["purpose"], master_ips=master_ips)
        targets = ed.cert_targets(cand)
    else:
        targets = ed.cert_targets(d.get("targets") or [])
    if not targets:
        return {"status": "error",
                "msg": "Нет целей для проверки. Добавь цели домена или проверь кандидатов (scope=candidates)."}
    for t in targets:
        t["name"] = "мастер" if t["is_master"] else name_by_sid.get(t.get("server_id"), t["ip"])
    results = await edge_preflight.run_preflight(
        d["name"], targets, purpose=d["purpose"], sub_path=config.SUB_PATH)
    summary = edge_preflight.summarize(results)
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.preflight",
            target=f"edge_domain={d['id']}",
            details={"scope": scope, **summary})
    return {"status": "ok", "results": results, "summary": summary,
            "scope": scope, "probe": edge_preflight.probe_path(d["purpose"], config.SUB_PATH)}


# ──────────── 2.4-CF: автопуш A-записей в Cloudflare (dry-run деф.) ───────────
@router.post("/api/edge-domain/dns-push")
async def api_edge_domain_dns_push(request: Request):
    """Пушнуть A-записи edge-домена в Cloudflare (list/create/update/delete по
    реестру целей). ТОЛЬКО `dns_provider='cloudflare'` (Selectel/manual — вручную).
    План считает чистая `cloudflare.reconcile_a_records`; dry_run=True (деф.) — только
    показать. Токен `CF_API_TOKEN` (credstore). proxied — из карточки домена."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = data.get("dry_run", True) is not False
    async with request.app.state.db.acquire() as conn:
        d = await ed.get_domain(conn, int(data["domain_id"]))
    if not d:
        return {"status": "error", "msg": "домен не найден"}
    if d.get("dns_provider") != "cloudflare":
        return {"status": "error",
                "msg": "Автопуш только для Cloudflare-доменов (у Selectel/manual A-записи вручную)."}
    cname = (d.get("cname_target") or "").strip()
    if cname:
        # CNAME-режим: ведём ОДИН CNAME → cname_target (A-записи несовместимы → сносятся).
        r = await cloudflare.push_domain_cname(
            d["name"], cname, proxied=bool(d.get("proxied")), dry_run=dry)
    else:
        desired = ed.desired_a_records(d.get("targets") or [])
        if not desired:
            return {"status": "error", "msg": "Нет целевых IP у домена — добавь цели (или задай CNAME)."}
        r = await cloudflare.push_domain_a_records(
            d["name"], desired, proxied=bool(d.get("proxied")), dry_run=dry)
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.dns_push",
            target=f"edge_domain={d['id']}",
            details={"dry_run": dry, "ok": r.get("ok"), "zone": r.get("zone"),
                     "plan": r.get("plan"), "applied": r.get("applied")})
    return {"status": "ok" if r.get("ok") else "error",
            "result": r, "msg": cloudflare.summary_line(r)}


# ──────────── Выпуск серта домена на МАСТЕРЕ (Let's Encrypt, из админки) ──────
_ISSUE_CERT_SH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "scripts", "issue_sub_cert.sh")


@router.post("/api/edge-domain/issue-cert")
async def api_edge_domain_issue_cert(request: Request):
    """Выпустить Let's Encrypt серт домена НА МАСТЕРЕ (`issue_sub_cert.sh --cert-only`:
    certbot DNS-01 Cloudflare, без nginx-блока). На успехе проставляет
    `master_cert_dir` домена → «Раскатать серт+прокси» найдёт серт. dry_run — проверка.
    Нужен `/etc/letsencrypt/cloudflare.ini` (CF-токен) ИЛИ CERTBOT_WEBROOT на мастере."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = bool(data.get("dry_run"))
    async with request.app.state.db.acquire() as conn:
        d = await ed.get_domain(conn, int(data["domain_id"]))
    if not d:
        return {"status": "error", "msg": "домен не найден"}
    if not os.path.isfile(_ISSUE_CERT_SH):
        return {"status": "error", "msg": f"скрипт не найден: {_ISSUE_CERT_SH}"}
    argv = ["bash", _ISSUE_CERT_SH, "--domain", d["name"], "--cert-only"]
    if dry:
        argv.append("--dry-run")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=180)  # DNS-01 propagation
    except TimeoutError:
        proc.kill()
        return {"status": "error", "msg": "таймаут certbot (180с)"}
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "msg": f"запуск certbot: {type(e).__name__}: {e}"}
    text = (out or b"").decode("utf-8", "replace")
    res: dict = {}
    for ln in text.splitlines():            # последняя JSON-строка вывода скрипта
        s = ln.strip()
        if s.startswith("{"):
            try:
                res = json.loads(s)
            except ValueError:
                pass
    ok = bool(res.get("ok"))
    # Живой успех с резолвленным каталогом → проставить master_cert_dir домена.
    if ok and not dry and res.get("cert_dir"):
        try:
            async with request.app.state.db.acquire() as conn:
                await ed.set_master_cert_dir(conn, int(d["id"]), res["cert_dir"])
        except Exception as e:  # noqa: BLE001
            log.warning("set master_cert_dir fail dom=%s: %s", d["id"], e)
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "edge_domain.issue_cert",
            target=f"edge_domain={d['id']}",
            details={"ok": ok, "dry": dry, "cert_dir": res.get("cert_dir")})
    return {"status": "ok" if ok else "error", "result": res,
            "msg": res.get("msg") or (text[-500:] if not res else "нет ответа скрипта")}


# ───────────────────────── 2.1: версия прода (read-only) ─────────────────────
def _repo_root() -> str:
    start = os.path.dirname(os.path.abspath(__file__))
    try:
        r = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return "/opt/vpn_billing/backend"


def _git(root: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", root, *args],
                           capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


@router.get("/api/system/version")
async def api_system_version(request: Request):
    """Какой код сейчас на проде (read-only): коммит/ветка/последний prod-ok тег/
    точка отката/грязное ли дерево. Данные пишет scripts/ops/deploy.sh. НИЧЕГО не
    меняет (деплой — только из шелла через scripts/ops/*, не из админки)."""
    if not _is_authed(request):
        return _need_login_json()
    root = _repo_root()
    commit = _git(root, "rev-parse", "--short", "HEAD")
    commit_full = _git(root, "rev-parse", "HEAD")
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    subject = _git(root, "log", "-1", "--format=%s")
    committed_at = _git(root, "log", "-1", "--format=%ci")
    prod_ok = _git(root, "describe", "--tags", "--match", "prod-ok-*", "--abbrev=0")
    dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=no"))
    rollback = ""
    try:
        with open(os.path.join(root, ".deploy", "rollback_point")) as f:
            rollback = (f.read().strip() or "")[:12]
    except Exception:  # noqa: BLE001
        rollback = ""
    return {
        "status": "ok",
        "commit": commit, "commit_full": commit_full, "branch": branch,
        "subject": subject, "committed_at": committed_at,
        "prod_ok_tag": prod_ok, "dirty": dirty, "rollback_point": rollback,
    }


# ───────────────────────── Откат из админки (ноя-2026) ───────────────────────
@router.get("/api/rollback/versions")
async def api_rollback_versions(request: Request):
    """Список версий для отката: последние `ADMIN_ROLLBACK_KEEP` prod-ok тегов +
    ВСЕ ⭐-закреплённые. Плюс флаг `enabled` (ADMIN_ROLLBACK_ENABLED) и текущий
    коммит прода (чтобы UI пометил «вы здесь» и не предлагал откат на себя)."""
    if not _is_authed(request):
        return _need_login_json()
    root = deploy_ops.repo_root()
    keep = int(getattr(config, "ADMIN_ROLLBACK_KEEP", 5) or 5)
    try:
        shown = deploy_ops.shown_versions(root, keep=keep)
        head = deploy_ops._git_out(root, "rev-parse", "--short", "HEAD")
        head_full = deploy_ops._git_out(root, "rev-parse", "HEAD")
    except Exception as e:  # noqa: BLE001
        log.warning("rollback/versions failed: %s", e)
        return {"status": "error", "msg": "не удалось прочитать версии"}
    # Пометить версию, на которой прод прямо сейчас (её откат — no-op).
    for v in shown:
        v["is_current"] = bool(head) and (v.get("sha", "")[:len(head)] == head
                                          or head[:len(v.get("sha", ""))] == v.get("sha", ""))
    return {
        "status": "ok",
        "enabled": bool(getattr(config, "ADMIN_ROLLBACK_ENABLED", False)),
        "keep": keep,
        "head": head, "head_full": head_full,
        "versions": shown,
    }


@router.post("/api/rollback/pin")
async def api_rollback_pin(request: Request):
    """Поставить/снять ⭐ на версии (toggle). ⭐ НИКОГДА не удаляется из архива
    прунингом. Тег обязан быть реальным prod-ok тегом."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    tag = str((body or {}).get("tag", "")).strip()
    root = deploy_ops.repo_root()
    try:
        now, pinned = deploy_ops.toggle_pin(root, tag)
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:  # noqa: BLE001
        log.warning("rollback/pin failed: %s", e)
        return {"status": "error", "msg": "не удалось изменить закрепление"}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "rollback.pin",
            target=f"tag={tag}", details={"pinned": now, "count": len(pinned)})
    return {"status": "ok", "tag": tag, "pinned": now, "pinned_list": pinned}


@router.post("/api/rollback/run")
async def api_rollback_run(request: Request):
    """Запустить откат на выбранную версию. Защита (все слои обязательны):
      1. ADMIN_ROLLBACK_ENABLED (гейт в .env — осознанное включение);
      2. повторный ввод admin-пароля (bcrypt, constant-time);
      3. target ∈ показанный список (чистая `target_allowed` — анти-RCE);
      4. audit_log на КАЖДУЮ попытку (успех/отказ/причина).
    Запуск — детачем (rollback.sh рестартит в т.ч. sihaadmin). SSH-откат
    (`scripts/ops/rollback.sh`) — фолбэк, когда админка недоступна/пароль забыт."""
    if not _is_authed(request):
        return _need_login_json()
    if not bool(getattr(config, "ADMIN_ROLLBACK_ENABLED", False)):
        return {"status": "error",
                "msg": "Откат из админки выключен (ADMIN_ROLLBACK_ENABLED в .env). "
                       "Используй SSH: sudo scripts/ops/rollback.sh --list"}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    target = str((body or {}).get("target", "")).strip()
    password = str((body or {}).get("password", "") or "")
    root = deploy_ops.repo_root()

    async def _audit(ok: bool, reason: str, unit: str = ""):
        try:
            async with request.app.state.db.acquire() as conn:
                await audit_log.log_action(
                    conn, audit_log.admin_who(request), "rollback.run",
                    target=f"target={target}",
                    details={"ok": ok, "reason": reason, "unit": unit})
        except Exception as e:  # noqa: BLE001
            log.warning("rollback.run audit failed: %s", e)

    # 2) пароль (bcrypt вне event loop)
    if not await security_utils.admin_password_check_async(password, _admin_pwd_hash):
        await _audit(False, "bad_password")
        return {"status": "error", "msg": "Неверный пароль."}
    # 3) target — только из показанного списка (граница безопасности)
    keep = int(getattr(config, "ADMIN_ROLLBACK_KEEP", 5) or 5)
    shown = deploy_ops.shown_versions(root, keep=keep)
    if not deploy_versions.target_allowed(target, shown):
        await _audit(False, "target_not_allowed")
        return {"status": "error",
                "msg": "Версия недоступна для отката (нет в списке последних/⭐)."}
    # 4) запуск детачем
    ok, unit, msg = deploy_ops.trigger_rollback(root, target)
    await _audit(ok, "launched" if ok else "launch_failed", unit)
    if not ok:
        return {"status": "error", "msg": msg, "unit": unit}
    log.warning("ADMIN ROLLBACK launched by %s → %s (unit %s)",
                audit_log.admin_who(request), target, unit)
    return {"status": "ok", "unit": unit,
            "msg": f"Откат на {target} запущен. Прод перезапустится через ~минуту. "
                   f"Диагностика: journalctl -u {unit} -f"}
