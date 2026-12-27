"""admin/servers.py — роуты группы «servers».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Request

from api.admin._common import (
    _is_authed,
    _need_login_json,
    _parse_port_hop,
    _parse_server_ids_list,
    audit_log,
    device_service,
    domain_store,
    error_log,
    inbound_overrides_store,
    log,
    security_utils,
    server_store,
    sub_cache,
    users_store,
    xray_api,
    xray_retry,
)
from stores import bypass  # Phase 5 — чистая логика обхода (normalize_price_tiers)
from stores import cdn_fronts_store  # Phase 5 — CDN-фронты (админ-CRUD)
from stores import cdn_templates  # Фаза 2 шаблонов — node_stream для синка инбаундов
from stores import conn_templates  # Шаблоны подключений — enabled_inbound_specs для apply
from stores import short_uuid  # short_uuid — эффективный vless-id + email(old) для мульти
from core import config as node_cfg  # M4/M5 — фича-флаг NODE_SSH_ENABLED
from core import node_ssh  # M4/M5 — прямые глаголы ноды (status/migrate-sockets)
from stores import node_orchestrator  # M4/M5 — make_exit / link_origin

router = APIRouter(prefix="/admin", tags=["admin"])


# Реестр фоновых задач админки (защита от сборки GC незавершённых
# fire-and-forget задач — см. api/web.py::_PULL_GC_TASKS).
_BG_TASKS: set = set()
# M5: разрешённые провижн-операции карточки сервера (SSH-оркестрация M4).
# make-exit/link-origin — оркестратор (многошаговые); migrate-sockets/status —
# прямой глагол на ноде через forced-command обёртку.
_PROVISION_VERBS = frozenset({"make-exit", "link-origin", "make-lifeline", "migrate-sockets", "status"})


async def _enqueue_resync_plans(plan_ids) -> int:
    """Fire-and-forget enqueue липкого ресинка assigned для набора тарифов
    (пропагация изменения конфигурации). Дедуп по plan_id. Fail-soft: enqueue
    никогда не роняет сохранение (arq_client.enqueue уже глотает ошибки)."""
    uniq = {int(p) for p in (plan_ids or [])}
    if not uniq:
        return 0
    from core import arq_client
    n = 0
    for pid in uniq:
        if await arq_client.enqueue("resync_plan_assignments", plan_id=pid):
            n += 1
    return n


@router.get("/api/servers")
async def api_servers(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        servers = await server_store.list_servers(conn)
    return {"status": "ok", "servers": servers}

async def _maybe_realip_sync(actor: str) -> None:
    """Best-effort пересбор master-nginx real_ip после изменения серверов. НЕ роняет
    вызывающего (гейт MASTER_REAL_IP_AUTOSYNC_ENABLED внутри; при OFF — быстрый no-op)."""
    try:
        from stores import master_realip
        r = await master_realip.sync_real_ip_conf(actor=actor)
        if r.get("changed") and not r.get("ok"):
            log.warning("real_ip autosync after %s: %s", actor, r.get("msg"))
    except Exception as e:  # noqa: BLE001
        log.warning("real_ip autosync error after %s: %s", actor, e)


@router.post("/api/nodes/realip-sync")
async def api_nodes_realip_sync(request: Request):
    """Пересобрать master-nginx real_ip-сниппет (set_real_ip_from по IP нод) +
    nginx -t + reload. dry_run — показать, что запишет. За MASTER_REAL_IP_AUTOSYNC_ENABLED.
    Нужен, чтобы заход через ноду не ломал admin-whitelist (master видел бы IP ноды)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = bool(data.get("dry_run"))
    from stores import master_realip
    who = audit_log.admin_who(request)
    r = await master_realip.sync_real_ip_conf(dry_run=dry, actor=who)
    await audit_log.log_action_bounded(
        request.app.state.db, who, "nodes.realip_sync",
        details={"ok": r.get("ok"), "count": r.get("count"), "dry": dry},
        timeout=node_cfg.NODE_AUDIT_TIMEOUT)
    return {"status": "ok" if r.get("ok") else "error", "result": r, "msg": r.get("msg")}


@router.post("/api/server/save")
async def api_server_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    if not data.get("name") or not data.get("host"):
        return {"status": "error", "msg": "Укажите как минимум имя и host"}
    # Sprint 2.C.4: SSRF guard. Защита от добавления внутренних IP (loopback,
    # private) как «VPN-нод» — иначе xray_api пошлёт креды/токены на 127.0.0.1
    # или Hetzner-internal, и атакующий сможет читать metadata-service.
    safe, reason = security_utils.is_safe_external_host(str(data["host"]))
    if not safe:
        log.warning("SSRF reject host=%s: %s", data["host"], reason)
        return {"status": "error", "msg": f"Host отклонён: {reason}"}
    # Членство в пулах (обратная сторона пул-редактора). None = поле не
    # прислали (не трогаем членство); список = REPLACE.
    pool_ids = data.get("pool_ids")
    if pool_ids is not None:
        pool_ids = [int(x) for x in pool_ids]
    try:
        _affected_plans: set[int] = set()
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                sid = int(data["id"])
                await server_store.update_server(conn, sid, data)
                # Sprint 4.A: host/port/login могли поменяться → сброс кеша
                # режима и версии, чтобы следующие операции переопределили.
                xray_api.reset_mode_cache(sid)
                if pool_ids is not None:
                    # Членство сервера в пулах меняется → липкий ресинк тарифов,
                    # использующих СТАРЫЕ и НОВЫЕ пулы (сервер мог выпасть из
                    # пула → устройства с ним пере-выберут least_loaded).
                    _affected_plans |= set(
                        await server_store.plans_using_server(conn, sid))
                    await server_store.set_server_pools(conn, sid, pool_ids)
                    _affected_plans |= set(
                        await server_store.plans_using_server(conn, sid))
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "server.update", target=f"server_id={data['id']}",
                    details={"name": data.get("name"), "host": data.get("host"),
                             "display_name": data.get("display_name"),
                             "pool_ids": pool_ids},
                )
                msg = "Сервер обновлён"
            else:
                new_id = await server_store.add_server(conn, data)
                if pool_ids is not None:
                    await server_store.set_server_pools(conn, new_id, pool_ids)
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "server.add", target=f"server_id={new_id}",
                    details={"name": data.get("name"), "host": data.get("host"),
                             "display_name": data.get("display_name"),
                             "pool_ids": pool_ids},
                )
                msg = "Сервер добавлен"
        # Состав/флаги серверов изменились → сброс короткого кэша get_active_servers
        # (иначе до TTL админ-инструменты видели бы старый список).
        await server_store.invalidate_servers()
        # Новый сервер устройств ещё не двигает (sticky: существующие остаются
        # на своих); ресинк реально нужен лишь при правке членства существующего.
        await _enqueue_resync_plans(_affected_plans)
        # Набор/IP нод изменились → пересобрать master real_ip (чтобы заход через
        # ноду не ломал admin-whitelist). Best-effort, гейт внутри.
        await _maybe_realip_sync("server.save")
        return {"status": "ok", "msg": msg}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/server/delete")
async def api_server_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            # Затронутые тарифы — ДО удаления (CASCADE снимет plan_servers/
            # pool_servers, потом их не найти) → липкий ресинк assigned.
            _affected_plans = set(
                await server_store.plans_using_server(conn, int(data["id"])))
            await server_store.delete_server(conn, data["id"])
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "server.delete", target=f"server_id={data['id']}",
            )
        await server_store.invalidate_servers()   # сервер удалён → сброс кэша
        await _enqueue_resync_plans(_affected_plans)
        await _maybe_realip_sync("server.delete")   # нода удалена → пересобрать real_ip
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/server/toggle")
async def api_server_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            new_state = await server_store.toggle_server(conn, data["id"])
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "server.toggle",
                target=f"server_id={data['id']}",
                details={"is_active": new_state},
            )
            # Sprint 4.A: сбрасываем cache mode/version — если панель была
            # недоступна, в _MODE_CACHE могло осесть «LEGACY» от старого
            # exception'а, и retry-mesh шёл бы по неверному API.
            xray_api.reset_mode_cache(int(data["id"]))
            await server_store.invalidate_servers()   # is_active изменился → сброс кэша
            # Сервер только что включён — догоняем устройства, НАЗНАЧЕННЫЕ на него
            # (сервер в их `assigned_server_ids`): они его члены тарифа, остались
            # закреплены пока он лежал (self-healing) — теперь провижиним обратно.
            # Cron retry_xray_ops подхватит в течение минуты. Раньше запрос брал
            # ВСЕ устройства без фильтра по серверу → сажал на ноду и чужих (не из
            # тарифа) → orphan'ы, которые reconcile потом снимал (лишний churn; на
            # 100k — 100k лишних add). Устройства без assigned (NULL) исключаются
            # (`= ANY(NULL)` → NULL), как и в reconcile — их догонит add_device/
            # update_key/ресинк.
            enqueued = 0
            if new_state:
                rows = await conn.fetch(
                    """SELECT d.id AS device_id, d.client_uuid,
                              COALESCE(d.user_count, 1) AS user_count,
                              u.user_short, d.device_short,
                              p.name AS plan_name
                       FROM devices d
                       JOIN users u ON u.user_id = d.user_id
                       LEFT JOIN plans p ON p.id = d.plan_id
                       WHERE u.user_short IS NOT NULL AND d.device_short IS NOT NULL
                         AND $1 = ANY(d.assigned_server_ids)""",
                    int(data["id"]),
                )
                for r in rows:
                    email = users_store.email_for_device(r["user_short"], r["device_short"])
                    tariff = r["plan_name"] or "Standard"
                    # Эффективный vless-id = COALESCE(client_uuid, device_id): мигрированный
                    # на короткий HEX12 клиент ДОЛЖЕН вешаться на реактивированную ноду под
                    # коротким id, НЕ под длинным device_id. Иначе re-provision при включении
                    # сервера вернул бы длинный id → рассинхрон на этой ноде (боевой баг ноя-2026:
                    # нода легла → включили → мигрированные повисли под длинным). Как reconcile.
                    eff_id = short_uuid.effective_vless_id(r["device_id"], r["client_uuid"])
                    await xray_retry.enqueue_op(
                        conn, "add", int(data["id"]), email,
                        client_uuid=eff_id, tariff=tariff,
                        error="server reactivated — re-provision assigned devices",
                    )
                    enqueued += 1
                    # МУЛЬТИ-мигрированное (client_uuid задан + user_count>1): держим старый
                    # длинный id живым под email(old) — не обновившие приложение участники ТОЙ ЖЕ
                    # подписки иначе потеряют реактивированную ноду. Паритет с _add_migrated_client
                    # (rebalance/reconcile). single / не мигрирована → только канонический add.
                    if (r["client_uuid"] and
                            short_uuid.migration_is_multi(r["user_count"])):
                        await xray_retry.enqueue_op(
                            conn, "add", int(data["id"]),
                            short_uuid.email_old(email),
                            client_uuid=r["device_id"], tariff=tariff,
                            error="server reactivated — re-provision multi (old)",
                        )
                        enqueued += 1
                if enqueued:
                    log.info("server %s reactivated: enqueued %s add ops "
                             "(assigned devices only)", data["id"], enqueued)
        # Sprint 4.A.3: фоновый drain — не блокируем admin-response, но
        # сразу запускаем отработку только что enqueue'нутых задач. Юзер
        # увидит зелёный сервер за секунды, не за минуту (cron каждые 30с).
        if new_state and enqueued:
            import asyncio as _aio
            async def _drain_bg():
                try:
                    pool = request.app.state.db
                    async with pool.acquire() as conn2:
                        stats = await xray_retry.drain(conn2)
                        log.info("server reactivate bg-drain: %s", stats)
                except Exception as e:
                    log.warning("server reactivate bg-drain failed: %s", e)
            # Ссылку держим в module-scope set'е: без владельца event loop
            # вправе собрать pending-задачу GC'ом и drain молча не выполнится.
            _t = _aio.create_task(_drain_bg())
            _BG_TASKS.add(_t)
            _t.add_done_callback(_BG_TASKS.discard)
        # is_active изменился → набор доверенных нод в real_ip другой → пересобрать.
        await _maybe_realip_sync("server.toggle")
        return {"status": "ok", "is_active": new_state, "enqueued_backfill": enqueued}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/server/test")
async def api_server_test(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        if data.get("id"):
            async with request.app.state.db.acquire() as conn:
                server = await server_store.get_server(conn, data["id"])
        else:
            # SSRF guard и при тесте — иначе админ может проверять «сервер» 127.0.0.1.
            test_host = data.get("host", "")
            safe, reason = security_utils.is_safe_external_host(str(test_host))
            if not safe:
                log.warning("SSRF reject test host=%s: %s", test_host, reason)
                return {"status": "error", "msg": f"Host отклонён: {reason}"}
            server = {
                "name": data.get("name", "test"), "scheme": data.get("scheme", "https"),
                "host": test_host, "port": int(data.get("port", 2053)),
                "base_path": data.get("base_path", ""), "login": data.get("login", "admin"),
                "password": data.get("password", "admin"),
                "api_token": data.get("api_token", ""),
                "client_host": data.get("client_host", ""),
            }
        if not server:
            return {"status": "error", "msg": "Сервер не найден"}
        ok, message = await xray_api.test_server(server)
        return {"status": "ok" if ok else "fail", "msg": message}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/servers/health")
async def api_servers_health(request: Request):
    """Параллельно проверяет все включённые серверы. Для авто-индикации в UI."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        servers = await server_store.list_servers(conn)
    enabled = [s for s in servers if s.get("is_active")]
    results = await xray_api.test_servers_parallel(enabled)
    return {"status": "ok", "results": results}

@router.post("/api/server/{server_id}/provision/{verb}")
async def api_server_provision(server_id: int, verb: str, request: Request):
    """M5: провижн-операции над нодой по SSH (эпик M4 «три точки» карточки).
      • make-exit    — сделать ноду Vision-релеем (сокеты + DNAT + Vision-инбаунд);
      • link-origin  — связать origin-мост со всеми exit'ами (мульти-exit веер);
      • make-lifeline — поднять TG-only lifeline-инбаунд (WS + whitelist-routing);
      • migrate-sockets — перевести локальные хопы nginx↔xray на unix-сокеты;
      • status       — read-only интроспекция ноды (host/ips/сокеты).
    Body: {"dry_run": bool} — для make-exit/link-origin (план без изменений; сети
    не трогает). migrate-sockets принимает {"only": PORT, "revert": bool}.
    Живые операции идут ТОЛЬКО при NODE_SSH_ENABLED=true (иначе node_ssh.run
    вернёт ошибку — показываем её админу); dry_run доступен всегда."""
    if not _is_authed(request):
        return _need_login_json()
    if verb not in _PROVISION_VERBS:
        return {"status": "error", "msg": f"Неизвестная операция: {verb}"}
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run"))
    who = audit_log.admin_who(request)
    try:
        # Общий предохранитель времени: провижн-шаги + запись аудита ограничены
        # NODE_PROVISION_TIMEOUT, чтобы модалка «три точки» получила ответ ВСЕГДА
        # (операции идемпотентны — повтор безопасен).
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            if verb == "make-exit":
                result = await node_orchestrator.make_exit(server_id, dry_run=dry_run, actor=who)
            elif verb == "link-origin":
                result = await node_orchestrator.link_origin(server_id, dry_run=dry_run, actor=who)
            elif verb == "make-lifeline":
                result = await node_orchestrator.make_lifeline(server_id, dry_run=dry_run, actor=who)
            else:
                # Прямой глагол ноды (status / migrate-sockets) через forced-command.
                async with request.app.state.db.acquire() as conn:
                    server = await server_store.get_server(conn, server_id)
                if not server:
                    return {"status": "error", "msg": "Сервер не найден"}
                args: list[str] = []
                if verb == "migrate-sockets":
                    only = str(body.get("only") or "").strip()
                    if only.isdigit():
                        args.append(f"--only={only}")
                    if body.get("revert"):
                        args.append("--revert")
                    if dry_run:
                        args.append("--dry-run")
                res = await node_ssh.run(server, verb, *args)
                result = {"ok": res.ok, "data": res.data, "error": res.error,
                          "exit_status": res.exit_status}
            # Аудит — ВТОРИЧЕН: bounded best-effort (свой acquire из отдельного
            # admin-пула app.state.db). Зависшая запись (лок audit_log от sihacleanup /
            # исчерпание пула) НЕ держит ответ юзеру — это была точка ~20-мин зависания
            # модалки провижена (round-3): раньше здесь был безлимитный acquire+INSERT.
            await audit_log.log_action_bounded(
                request.app.state.db, who, f"provision.{verb}",
                target=f"server_id={server_id}",
                details={"dry_run": dry_run, "ok": bool(result.get("ok"))},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error",
                    "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "msg": (result.get("error") or result.get("msg")
                            or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("provision %s server=%s превысил %sс — прерван (идемпотентно)",
                    verb, server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана. "
                       "Она идемпотентна: проверьте ноду и при необходимости повторите."}
    except Exception as e:
        log.exception("provision %s server=%s failed: %s", verb, server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/origin/{server_id}/sync-inbounds")
async def api_origin_sync_inbounds(server_id: int, request: Request):
    """Фаза 2 CDN-шаблонов: перезаписать stream_settings ВСЕХ from-cdn инбаундов
    origin-ноды нода-частью выбранного шаблона (`cdn_templates.json` → node_stream),
    сохраняя уникальный path каждого инбаунда. Так механизм packet-up ноды приводится
    к тому же blob'у, что отдаётся клиенту (client_stream того же шаблона) — единый
    источник, без ручной правки инбаундов по одному.

    Body: {"template": "<имя>", "dry_run": bool}. dry_run=true (дефолт) — нода только
    считает, сколько инбаундов изменит, ничего не пишет и не рестартит x-ui. Живая
    запись — ТОЛЬКО при NODE_SSH_ENABLED (иначе node_ssh.run вернёт ошибку → показываем)."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    tpl_name = str(body.get("template") or "").strip()
    dry_run = bool(body.get("dry_run", True))  # безопасный дефолт — только план
    if not tpl_name:
        return {"status": "error", "msg": "Не выбран шаблон"}
    node_stream = cdn_templates.node_stream(cdn_templates.load(), tpl_name)
    if not node_stream:
        return {"status": "error",
                "msg": f"У шаблона «{tpl_name}» нет node_stream (нода-части) в cdn_templates.json"}
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.sync_origin_inbounds(
                server_id, node_stream, dry_run=dry_run, actor=who)
            await audit_log.log_action_bounded(
                request.app.state.db, who, "origin.sync_inbounds",
                target=f"server_id={server_id}",
                details={"template": tpl_name, "dry_run": dry_run,
                         "ok": bool(result.get("ok")),
                         "updated": (result.get("data") or {}).get("updated")},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error",
                    "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "msg": (result.get("error")
                            or (result.get("data") or {}).get("msg")
                            or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("sync-inbounds server=%s превысил %sс — прерван (идемпотентно)",
                    server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана. "
                       "Она идемпотентна: проверьте ноду и при необходимости повторите."}
    except Exception as e:
        log.exception("sync-inbounds server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/origin/{server_id}/set-sub-proxy")
async def api_origin_set_sub_proxy(server_id: int, request: Request):
    """Часть 2 (подписка через CDN): назначить/снять на origin-ноде nginx location
    /<SUB_PATH>/ → proxy на мастер. sub_path берётся из business_settings (SUB_PATH,
    РОВНО 8 букв/цифр), master — СТАБИЛЬНЫЙ `EDGE_MASTER_ADDR` (master-only хост, без
    петли; НЕ round-robin CABINET_BASE_URL). Один глагол `set-sub-proxy`:
    сниппет + идемпотентный include в server-блок appaz, nginx -t + ОТКАТ при провале.

    Body: {"dry_run": bool (деф. true — только показать), "remove": bool (снять/откат)}.
    Живая запись — ТОЛЬКО при NODE_SSH_ENABLED. ⚠️ включать SUB_HOST_CDN_ENABLED только
    ПОСЛЕ успешного живого прогона тут на всех origin-нодах (и мульти-cert на мастере)."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))  # безопасный дефолт — только план
    remove = bool(body.get("remove", False))
    sub_path = node_cfg.SUB_PATH
    # proxy_pass → СТАБИЛЬНЫЙ адрес мастера (EDGE_MASTER_ADDR, резолвится ТОЛЬКО в мастер),
    # как edge-блок ноды. НЕ CABINET_BASE_URL: у service.invalid A-записи round-robin по
    # нодам+мастер → origin проксировал бы в ноду/сам в себя = ПЕТЛЯ и таймауты обновления
    # подписки (баг окт-2026). Design Части 2: «proxy_pass на стабильный master-only хост,
    # а НЕ на roundRobin-домен».
    master = node_cfg.EDGE_MASTER_ADDR
    if not remove and not sub_path:
        return {"status": "error",
                "msg": "SUB_PATH не задан в business_settings (нужно РОВНО 8 букв/цифр)"}
    if not remove and not master:
        return {"status": "error",
                "msg": "EDGE_MASTER_ADDR не задан в business_settings (стабильный адрес "
                       "мастера для proxy_pass, напр. stability.service.invalid). Без него "
                       "origin проксировал бы на round-robin service.invalid — петля/таймауты."}
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.push_sub_proxy(
                server_id, sub_path, master, dry_run=dry_run, remove=remove, actor=who)
            await audit_log.log_action_bounded(
                request.app.state.db, who, "origin.set_sub_proxy",
                target=f"server_id={server_id}",
                details={"dry_run": dry_run, "remove": remove,
                         "sub_path_set": bool(sub_path), "ok": bool(result.get("ok"))},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error",
                    "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "msg": (result.get("error")
                            or (result.get("data") or {}).get("msg")
                            or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("set-sub-proxy server=%s превысил %sс — прерван (идемпотентно)",
                    server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана "
                       "(идемпотентно, повторите)."}
    except Exception as e:
        log.exception("set-sub-proxy server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/set-panel-proxy")
async def api_server_set_panel_proxy(server_id: int, request: Request):
    """panel-over-443: назначить/снять на ноде (ЛЮБОЙ) nginx location /<secret>/ на 443 →
    ЛОКАЛЬНАЯ панель 3x-ui. Мастер ходит к панели надёжным 443 (минует фильтруемый прямой
    панель-порт RU→US/FI → ConnectTimeout). proxy_path — длинный секрет: переиспользуем
    существующий `servers.panel_proxy_path` (идемпотентно, не ломаем работающий путь), иначе
    генерим 32 hex. allow_ip — `PANEL_PROXY_MASTER_IP` (опц., пускать к панели только мастер).

    Body: {"dry_run": bool (деф. true — только показать), "remove": bool (снять/откат)}.
    Живая запись (сниппет на ноде + сохранение `servers.panel_proxy_path`) — ТОЛЬКО при
    NODE_SSH_ENABLED. ⚠️ включать PANEL_PROXY_ENABLED только ПОСЛЕ успешного живого прогона
    тут на всех нужных нодах (иначе _base_url пойдёт на несуществующий путь → 404/502)."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))   # безопасный дефолт — только план
    remove = bool(body.get("remove", False))
    proxy_path = ""
    if not remove:
        import secrets as _secrets
        async with request.app.state.db.acquire() as conn:
            cur = await conn.fetchval(
                "SELECT panel_proxy_path FROM servers WHERE id = $1", server_id)
        proxy_path = (cur or "").strip() or _secrets.token_hex(16)   # 32 hex
    allow_ip = (node_cfg.PANEL_PROXY_MASTER_IP or "").strip()
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.push_panel_proxy(
                server_id, proxy_path, allow_ip, dry_run=dry_run, remove=remove, actor=who)
            await audit_log.log_action_bounded(
                request.app.state.db, who, "server.set_panel_proxy",
                target=f"server_id={server_id}",
                details={"dry_run": dry_run, "remove": remove,
                         "allow_ip_set": bool(allow_ip), "ok": bool(result.get("ok"))},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error",
                    "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "panel_proxy_enabled": bool(node_cfg.PANEL_PROXY_ENABLED),
                    "msg": (result.get("error")
                            or (result.get("data") or {}).get("msg")
                            or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("set-panel-proxy server=%s превысил %sс — прерван (идемпотентно)",
                    server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана "
                       "(идемпотентно, повторите)."}
    except Exception as e:
        log.exception("set-panel-proxy server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/apply-templates")
async def api_server_apply_templates(server_id: int, request: Request):
    """Создать на СУЩЕСТВУЮЩЕЙ ноде инбаунды из ВКЛючённых шаблонов подключений через 3x-ui
    API (`POST /panel/api/inbounds/add`, НЕ сырой SQL — требование владельца). Идемпотентно:
    пропускаем шаблон с уже присутствующим маркером @tpl<id> или занятым портом. remark несёт
    @tpl<id> → /sub применит fp-правила шаблона. Body: {"dry_run": bool (деф. true — только
    план)}. Это panel-API путь (не SSH): работает без NODE_SSH_ENABLED (нужна достижимость
    панели ноды; panel-over-443 учитывается в _base_url)."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))
    who = audit_log.admin_who(request)
    try:
        async with request.app.state.db.acquire() as conn:
            server = await server_store.get_server(conn, server_id)
            if not server:
                return {"status": "error", "msg": "Сервер не найден"}
            templates = await conn_templates.enabled_inbound_specs(conn)
        if not templates:
            return {"status": "error", "msg": "Нет включённых шаблонов"}
        result = await xray_api.apply_templates_to_server(server, templates, dry_run=dry_run)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "server.apply_templates",
            target=f"server_id={server_id}",
            details={"dry_run": dry_run, "created": result.get("created"),
                     "skipped": result.get("skipped"), "failed": result.get("failed")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT,
        )
        return {"status": "ok" if result.get("ok") else "error", "result": result,
                "msg": (result.get("error")
                        or (f"dry-run: создастся {result.get('created',0)}, "
                            f"пропуск {result.get('skipped',0)}" if dry_run
                            else f"создано {result.get('created',0)}, "
                                 f"пропуск {result.get('skipped',0)}, "
                                 f"ошибок {result.get('failed',0)}"))}
    except Exception as e:
        log.exception("apply-templates server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/unhide-inbounds")
async def api_server_unhide_inbounds(server_id: int, request: Request):
    """Сделать все инбаунды ноды видимыми в панели (баг «id 1 занят, а в панели пусто»):
    форк 3x-ui скоупит inbounds/list по user_id токена. Глагол `unhide-inbounds` (SSH, за
    NODE_SSH_ENABLED) — НЕ удаляет, только чинит user_id. Body: {} (действие сразу живьём)."""
    if not _is_authed(request):
        return _need_login_json()
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.unhide_inbounds(server_id, actor=who)
            await audit_log.log_action_bounded(
                request.app.state.db, who, "server.unhide_inbounds",
                target=f"server_id={server_id}",
                details={"ok": bool(result.get("ok")),
                         "repaired": (result.get("data") or {}).get("repaired")},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error", "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "msg": (result.get("error")
                            or (result.get("data") or {}).get("msg") or "Готово")}
    except TimeoutError:
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана."}
    except Exception as e:
        log.exception("unhide-inbounds server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/servers/set-panel-proxy-all")
async def api_servers_set_panel_proxy_all(request: Request):
    """МАССОВЫЙ panel-over-443: назначить/снять nginx-443-proxy к панели на ВСЕХ нодах
    разом (обёртка над per-node `push_panel_proxy`, ноды обрабатываются ПАРАЛЛЕЛЬНО, у
    каждой свой тайм-аут `NODE_PROVISION_TIMEOUT`). Удобно для 6+ нод вместо клика по
    каждой. Body: {"dry_run": bool (деф. true), "remove": bool}. Идемпотентно — у каждой
    ноды переиспользуется её `servers.panel_proxy_path`, иначе генерится свой 32-hex секрет
    (per-node, не общий). Живая запись — ТОЛЬКО при NODE_SSH_ENABLED. ⚠️ включать
    PANEL_PROXY_ENABLED только ПОСЛЕ успешного ЖИВОГО прогона на всех нужных нодах."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))
    remove = bool(body.get("remove", False))
    allow_ip = (node_cfg.PANEL_PROXY_MASTER_IP or "").strip()
    who = audit_log.admin_who(request)
    import secrets as _secrets
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch("SELECT id, name, panel_proxy_path FROM servers ORDER BY id")

    async def _one(row) -> dict:
        sid = int(row["id"])
        name = row["name"] or f"#{sid}"
        # per-node секрет: существующий путь (идемпотентно) либо новый 32-hex; remove → не нужен.
        proxy_path = "" if remove else ((row["panel_proxy_path"] or "").strip()
                                        or _secrets.token_hex(16))
        try:
            # КОРОТКИЙ пер-нода предел (НЕ NODE_PROVISION_TIMEOUT=150с): ноды параллельны,
            # зависшая/недоступная не должна тянуть весь запрос за таймаут прокси (→ HTML-504
            # → «Unexpected token '<'» на фронте). Живая нода отвечает <10с.
            async with asyncio.timeout(node_cfg.NODE_BULK_PER_NODE_TIMEOUT):
                res = await node_orchestrator.push_panel_proxy(
                    sid, proxy_path, allow_ip, dry_run=dry_run, remove=remove, actor=who)
            return {"server_id": sid, "name": name, "ok": bool(res.get("ok")),
                    "msg": (res.get("error") or (res.get("data") or {}).get("msg")
                            or ("dry-run: план построен" if dry_run else "готово"))}
        except TimeoutError:
            return {"server_id": sid, "name": name, "ok": False,
                    "msg": f"таймаут >{node_cfg.NODE_BULK_PER_NODE_TIMEOUT}с (нода недоступна?)"}
        except Exception as e:                            # noqa: BLE001 — одна нода не валит остальные
            return {"server_id": sid, "name": name, "ok": False, "msg": f"ошибка: {e}"}

    results = list(await asyncio.gather(*[_one(r) for r in rows])) if rows else []
    ok_count = sum(1 for r in results if r["ok"])
    await audit_log.log_action_bounded(
        request.app.state.db, who, "server.set_panel_proxy_all",
        target=f"servers={len(rows)}",
        details={"dry_run": dry_run, "remove": remove, "ok": ok_count, "total": len(rows)},
        timeout=node_cfg.NODE_AUDIT_TIMEOUT,
    )
    return {"status": "ok", "dry_run": dry_run, "remove": remove,
            "total": len(rows), "ok_count": ok_count, "fail_count": len(rows) - ok_count,
            "results": results,
            "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
            "panel_proxy_enabled": bool(node_cfg.PANEL_PROXY_ENABLED)}


@router.post("/api/sub-cache/flush-all")
async def api_sub_cache_flush_all(request: Request):
    """МЯГКИЙ сброс ВСЕГО кэша подписок (Phase 3): помечает все записи `stale` (тело
    остаётся как last-good). На следующем /sub устройства пересоберутся ПОСТЕПЕННО
    (serve-stale + бэкофф на устройство), БЕЗ outage и без thundering-herd, в отличие от
    жёсткого delete-all. Для «припекло / снять нагрузку». Редкая операция."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import sub_cache
    who = audit_log.admin_who(request)
    try:
        n = await sub_cache.mark_all_stale_response()
        await audit_log.log_action_bounded(
            request.app.state.db, who, "sub_cache.flush_all",
            target="all", details={"marked": int(n)},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok", "marked": int(n),
                "msg": f"Помечено несвежими {n} записей — пересоберутся постепенно (serve-stale)."}
    except Exception as e:
        log.exception("sub-cache flush-all failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/flush-cache")
async def api_server_flush_cache(server_id: int, request: Request):
    """МЯГКИЙ сброс кэша подписок устройств ЭТОЙ ноды (Phase 3): после правки ноды/инбаунда
    помечает `stale` записи устройств, у которых сервер в assigned_server_ids (serve-stale,
    пересоберутся постепенно и пойдут к этой ноде за свежим конфигом). Устройства без
    assigned (NULL) исключаются (их догонит ресинк/update_key), как в toggle-ноды выше."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import sub_cache
    who = audit_log.admin_who(request)
    try:
        async with request.app.state.db.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id FROM devices WHERE $1 = ANY(assigned_server_ids)",
                int(server_id))
        marked = 0
        for r in rows:
            if await sub_cache.mark_stale_response(str(r["id"])):
                marked += 1
        await audit_log.log_action_bounded(
            request.app.state.db, who, "sub_cache.flush_node",
            target=f"server_id={server_id}",
            details={"devices": len(rows), "marked": marked},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok", "devices": len(rows), "marked": marked,
                "msg": f"Помечено несвежими {marked} из {len(rows)} устройств ноды — "
                       "пересоберутся постепенно (serve-stale)."}
    except Exception as e:
        log.exception("server %s flush-cache failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


async def _flush_node_sub_cache(conn, server_id: int) -> int:
    """Мягко (stale) пометить подписки устройств, у которых сервер в assigned — после
    смены client_host (фронт). Serve-stale: пересоберутся и отдадут клиентам новый адрес
    на следующем /sub. Возвращает число помеченных."""
    rows = await conn.fetch(
        "SELECT id FROM devices WHERE $1 = ANY(assigned_server_ids)", int(server_id))
    marked = 0
    for r in rows:
        if await sub_cache.mark_stale_response(str(r["id"])):
            marked += 1
    return marked


@router.post("/api/server/{server_id}/egress-back")
async def api_server_egress_back(server_id: int, request: Request):
    """«Привязать/отвязать бек» (egress через IPIP): интернет-трафик клиентов этой exit-ноды
    выходит через бек (SNAT на беке). Бек — ПОЛЯ карточки exit (bek_host/bek_ssh_port), НЕ
    отдельный сервер. Тело: {bek_host?, bek_ssh_port?, remove?, dry_run?}. Пусто bek_host →
    берём сохранённые поля карточки (перепривязка). Поднимает туннель на ОБОИХ концах по SSH.
    ⚠️ Гейт EGRESS_BACK_ENABLED=False → ПРИНУДИТЕЛЬНЫЙ dry-run. На ЖИВОМ успехе поля
    сохраняются (remove — очищаются)."""
    if not _is_authed(request):
        return _need_login_json()
    body = await request.json()
    remove = bool(body.get("remove"))
    dry_run = True if not node_cfg.EGRESS_BACK_ENABLED else bool(body.get("dry_run", True))
    who = audit_log.admin_who(request)
    try:
        bek_host, bek_ssh_port = None, None
        async with request.app.state.db.acquire() as conn:
            if not await conn.fetchval("SELECT 1 FROM servers WHERE id=$1", server_id):
                return {"status": "error", "msg": "Нода не найдена"}
            if not remove:
                bek_host = str(body.get("bek_host") or "").strip()
                if bek_host:
                    safe, reason = security_utils.is_safe_external_host(bek_host)
                    if not safe:
                        return {"status": "error", "msg": f"bek_host отклонён: {reason}"}
                raw_port = str(body.get("bek_ssh_port") or "").strip()
                if raw_port:
                    try:
                        bek_ssh_port = int(raw_port)
                    except ValueError:
                        return {"status": "error", "msg": "bek_ssh_port — число 1..65535"}
                    if not (1 <= bek_ssh_port <= 65535):
                        return {"status": "error", "msg": "bek_ssh_port — число 1..65535"}
                # bek_name — техническое имя бека (метка), сохраняем СРАЗУ (даже в dry-run):
                # это просто отображаемое поле, туннель для него поднимать не нужно.
                bek_name = str(body.get("bek_name") or "").strip()[:128]
                if bek_name:
                    await conn.execute("UPDATE servers SET bek_name=$1 WHERE id=$2",
                                       bek_name, server_id)
                    await server_store.invalidate_servers()
                # Пусто bek_host в теле → перепривязка по сохранённым полям (валидируем, что они есть).
                if not bek_host:
                    saved = await conn.fetchval("SELECT bek_host FROM servers WHERE id=$1", server_id)
                    if not (saved or "").strip():
                        return {"status": "error", "msg": "Укажите host (IP) бека"}
        if not node_cfg.NODE_SSH_ENABLED:
            return {"status": "error",
                    "msg": "NODE_SSH_ENABLED=false — SSH к нодам выключен, туннель не поднять."}
        async with asyncio.timeout(node_cfg.NODE_SSH_TIMEOUT * 2 + 10):
            res = await node_orchestrator.push_egress_back(
                server_id, bek_host=(bek_host or None), bek_ssh_port=bek_ssh_port,
                dry_run=dry_run, remove=remove)
        # Персист полей ТОЛЬКО на живом успехе (dry-run БД не трогает).
        if not dry_run and res.get("ok"):
            async with request.app.state.db.acquire() as conn:
                if remove:
                    await conn.execute(
                        "UPDATE servers SET bek_host='', bek_ssh_port=NULL, bek_up_at=NULL, "
                        "bek_name=NULL WHERE id=$1",
                        server_id)
                elif bek_host:
                    await conn.execute(
                        "UPDATE servers SET bek_host=$1, bek_ssh_port=$2, bek_up_at=NOW() WHERE id=$3",
                        bek_host, bek_ssh_port, server_id)
                else:
                    await conn.execute("UPDATE servers SET bek_up_at=NOW() WHERE id=$1", server_id)
            await server_store.invalidate_servers()
        await audit_log.log_action_bounded(
            request.app.state.db, who,
            "server.egress_back_remove" if remove else "server.egress_back",
            target=f"server_id={server_id}",
            details={"bek_host": bek_host, "dry_run": dry_run, "ok": res.get("ok"),
                     "tunnel": res.get("tunnel")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        gate = ("" if node_cfg.EGRESS_BACK_ENABLED
                else " ⚠️ EGRESS_BACK_ENABLED=false → это только ПЛАН; включи флаг для живого применения.")
        head = (res.get("error")
                or ("План (dry-run) готов — проверь и применяй." if dry_run
                    else ("Бек отвязан, egress снова прямой." if remove else "Бек привязан, egress идёт через него.")))
        return {"status": "ok" if res.get("ok") else "error",
                "result": res, "dry_run": dry_run, "msg": head + gate}
    except TimeoutError:
        return {"status": "error", "msg": "нода не ответила вовремя (egress-back)"}
    except Exception as e:
        log.exception("egress-back server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.get("/api/server/{server_id}/list-ips")
async def api_server_list_ips(server_id: int, request: Request):
    """Мульти-IP finalize С МАСТЕРА — read-only: IP ноды (ips/taken/free/nginx_ip/egress)
    для авто-детекта «что доступно под ВХОД/ВЫХОД». Требует NODE_SSH_ENABLED."""
    if not _is_authed(request):
        return _need_login_json()
    if not node_cfg.NODE_SSH_ENABLED:
        return {"status": "error", "msg": "NODE_SSH_ENABLED=false — SSH к нодам выключен"}
    try:
        async with asyncio.timeout(node_cfg.NODE_SSH_TIMEOUT + 5):
            r = await node_orchestrator.list_node_ips(server_id)
        return {"status": "ok" if r.get("ok") else "error",
                "result": r, "msg": r.get("error") or "ok"}
    except TimeoutError:
        return {"status": "error", "msg": "нода не ответила (list-ips)"}
    except Exception as e:
        log.exception("list-ips server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


async def _set_node_ip_endpoint(server_id: int, request: Request, side: str):
    """Общий путь set-ingress-ip/set-egress-ip (ВХОД/ВЫХОД). Body {ip, dry_run}. dry_run
    деф. true (безопасно — только план). nginx -t / ipify + авто-откат живут на ноде."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    ip = str(body.get("ip") or "").strip()
    dry_run = bool(body.get("dry_run", True))
    if not node_orchestrator.valid_ipv4(ip):
        return {"status": "error", "msg": f"IP не IPv4: '{ip}'"}
    who = audit_log.admin_who(request)
    fn = (node_orchestrator.set_node_ingress_ip if side == "ingress"
          else node_orchestrator.set_node_egress_ip)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            r = await fn(server_id, ip, dry_run=dry_run, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, f"server.set_{side}_ip",
            target=f"server_id={server_id}",
            details={"ip": ip, "dry_run": dry_run, "ok": bool(r.get("ok"))},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok" if r.get("ok") else "error",
                "result": r,
                "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                "msg": (r.get("error") or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("set-%s-ip server=%s превысил %sс — прерван (идемпотентно)",
                    side, server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана "
                       "(идемпотентно, повтори)."}
    except Exception as e:
        log.exception("set-%s-ip server=%s failed: %s", side, server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/set-ingress-ip")
async def api_server_set_ingress_ip(server_id: int, request: Request):
    """Привязать nginx ноды к IP (ВХОД) с мастера. Body {ip, dry_run}. IP — свободный от
    инбаундов IP ноды. nginx -t + авто-откат на ноде. Живьём — при NODE_SSH_ENABLED."""
    return await _set_node_ip_endpoint(server_id, request, "ingress")


@router.post("/api/server/{server_id}/set-egress-ip")
async def api_server_set_egress_ip(server_id: int, request: Request):
    """Единый ВЫХОДНОЙ IP ноды (src у default-route) с мастера. Body {ip, dry_run}.
    ipify-проверка + авто-откат на ноде. Живьём — при NODE_SSH_ENABLED."""
    return await _set_node_ip_endpoint(server_id, request, "egress")


@router.post("/api/origin/{server_id}/clean-exits")
async def api_origin_clean_exits(server_id: int, request: Request):
    """Снять с origin-ноды НЕДЕЙСТВИТЕЛЬНЫЕ связи с exit'ами (три кейса: exit удалён из
    БД / выключен / сменился домен) и, при relink, пере-связать активные. Чинит то, что
    идемпотентный «Связать с экситами» пропускает (он не трогает уже-размеченные exit'ы).

    Body: {"dry_run": bool (деф. true — только показать, что удалит/пере-свяжет),
    "relink": bool (деф. true — после чистки пере-связать активные; для смены домена
    ОБЯЗАТЕЛЕН, т.к. удаление без пере-создания потеряло бы exit)}. Живая запись —
    ТОЛЬКО при NODE_SSH_ENABLED."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))  # безопасный дефолт — только план
    relink = bool(body.get("relink", True))
    # ПРИНУДИТЕЛЬНАЯ пере-связка (когда агент origin старый и не отдаёт to_exit_addrs → смена
    # домена/IP не детектится авто). Два режима:
    #   force=true                → все активные размеченные exit'ы origin;
    #   force_exit_id=<server_id> → ТОЛЬКО этот exit (точечно).
    # relink обязателен для пере-создания.
    force_all = bool(body.get("force", False))
    force_repoint = None
    _fe = body.get("force_exit_id")
    if _fe not in (None, "", 0, "0"):
        try:
            force_repoint = {int(_fe)}
        except (TypeError, ValueError):
            return {"status": "error", "msg": "force_exit_id должен быть числом (id exit-ноды)"}
    if force_all or force_repoint:
        relink = True
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.clean_origin_exits(
                server_id, dry_run=dry_run, relink=relink, actor=who,
                force_all=force_all, force_repoint=force_repoint)
            await audit_log.log_action_bounded(
                request.app.state.db, who, "origin.clean_exits",
                target=f"server_id={server_id}",
                details={"dry_run": dry_run, "relink": relink,
                         "force_all": force_all,
                         "force_exit_id": (sorted(force_repoint)[0] if force_repoint else None),
                         "gone": result.get("gone"), "disabled": result.get("disabled"),
                         "repoint": result.get("repoint"), "ok": bool(result.get("ok"))},
                timeout=node_cfg.NODE_AUDIT_TIMEOUT,
            )
            return {"status": "ok" if result.get("ok") else "error",
                    "result": result,
                    "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                    "msg": (result.get("error") or result.get("msg")
                            or ("dry-run: план построен" if dry_run else "Готово"))}
    except TimeoutError:
        log.warning("clean-exits server=%s превысил %sс — прерван (идемпотентно)",
                    server_id, node_cfg.NODE_PROVISION_TIMEOUT)
        return {"status": "error",
                "msg": f"Операция дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервана "
                       "(идемпотентно, повторите)."}
    except Exception as e:
        log.exception("clean-exits server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/sub-cert/issue")
async def api_sub_cert_issue(request: Request):
    """Часть 2 (фолбэк «CF→мастер»): выпустить на МАСТЕРЕ сертификат на CDN-домен
    подписки + установить изолированный nginx server-блок (SNI). server-блок рендерит
    чистая `sub_cert.nginx_server_block` (location /<SUB_PATH>/ → sihaweb), скрипт
    `scripts/issue_sub_cert.sh` делает certbot + установку + nginx -t + reload/откат.

    Body: {"domain": "<cdn-домен>", "dry_run": bool (деф. true)}. dry_run=true — только
    проверка готовности (certbot/CF-креды/метод) + рендер, без выпуска. Нужен заданный
    SUB_PATH. Метод выпуска — DNS-01 Cloudflare (CF-токен в /etc/letsencrypt/cloudflare.ini).
    Детали/подготовка — рунбук docs/runbooks/sub-cdn-host.md."""
    if not _is_authed(request):
        return _need_login_json()
    import os
    import tempfile
    from stores import sub_cert
    try:
        body = await request.json()
    except Exception:
        body = {}
    dry_run = bool(body.get("dry_run", True))
    domain = sub_cert.valid_domain(str(body.get("domain") or ""))
    if not domain:
        return {"status": "error", "msg": "Укажите валидный домен (напр. cdn7.example.net)"}
    sub_path = node_cfg.SUB_PATH
    if not sub_path:
        return {"status": "error",
                "msg": "SUB_PATH не задан в business_settings (нужно РОВНО 8 букв/цифр)"}
    try:
        block = sub_cert.nginx_server_block(domain, sub_path, node_cfg.WEB_PORT)
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    script = os.path.normpath(os.path.join(
        os.path.dirname(__file__), "..", "..", "scripts", "issue_sub_cert.sh"))
    if not os.path.isfile(script):
        return {"status": "error", "msg": f"нет скрипта {script}"}
    who = audit_log.admin_who(request)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write(block)
            tmp = f.name
        cmd = ["bash", script, "--domain", domain, "--block-file", tmp]
        if dry_run:
            cmd.append("--dry-run")
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=200)
        except TimeoutError:
            proc.kill()
            return {"status": "error",
                    "msg": "certbot/nginx дольше 200с — прервано. Проверьте /tmp/issue_sub_cert.last на мастере."}
        raw = (out or b"").decode("utf-8", "replace").strip()
        last = raw.splitlines()[-1] if raw else ""
        try:
            result = json.loads(last)
        except ValueError:
            result = {"ok": proc.returncode == 0, "msg": raw[-500:] or "нет вывода"}
        await audit_log.log_action_bounded(
            request.app.state.db, who, "sub_cert.issue",
            target=domain, details={"dry_run": dry_run, "ok": bool(result.get("ok"))},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok" if result.get("ok") else "error",
                "result": result, "block": block,
                "msg": result.get("msg") or ("dry-run готов" if dry_run else "Готово")}
    except Exception as e:
        log.exception("sub-cert issue domain=%s failed: %s", domain, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


@router.post("/api/nodes/update-agents")
async def api_nodes_update_agents(request: Request):
    """Обновить node-agent (deploy/) на ВСЕХ нодах ОДНОЙ кнопкой — по forced-command
    SSH (глагол update-agent; нода сама тянет свежий тарбол с мастера). Единый
    источник нод — таблица servers (SSH-порт из карточки). Требует NODE_SSH_ENABLED
    + NODE_DEPLOY_BASE_URL (business_settings). Ноды обновляются параллельно."""
    if not _is_authed(request):
        return _need_login_json()
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.update_all_agents(actor=who)
            # Каскад к БЕКАМ: обновить их агент через exit (IP бека заблокирован для мастера).
            bek = await node_orchestrator.update_bek_agents_all(actor=who)
        result["bek_results"] = bek.get("results", [])
        bek_upd, bek_fail = bek.get("updated", 0), bek.get("failed", 0)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "nodes.update_agents",
            details={"updated": result.get("updated"), "failed": result.get("failed"),
                     "bek_updated": bek_upd, "bek_failed": bek_fail},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT,
        )
        skipped_n = len(result.get("skipped") or [])
        bek_txt = (f"; беков: обновлено {bek_upd}, ошибок {bek_fail}" if (bek_upd or bek_fail) else "")
        ok_all = bool(result.get("ok")) and bek_fail == 0
        return {"status": "ok" if ok_all else "error",
                "result": result,
                "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                "msg": (result.get("error")
                        or (f"Обновлено {result.get('updated', 0)}, ошибок {result.get('failed', 0)}"
                            + (f", пропущено {skipped_n} (выключены)" if skipped_n else "") + bek_txt))}
    except TimeoutError:
        return {"status": "error",
                "msg": f"Обновление агентов дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервано "
                       "(идемпотентно, повторите)."}
    except Exception as e:
        log.exception("update-agents failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.get("/api/egress-key")
async def api_egress_key(request: Request):
    """Показать ПУБЛИЧНЫЙ egress-ключ + строку authorized_keys для БЕКА (мастер→exit→бек:
    IP бека заблокирован для мастера напрямую → бек держит exit egress-ключом). Ключ
    ДЕРИВИТСЯ из SERVERS_FERNET_KEY — ничего не генерим/храним, нового секрета нет.
    ПРИВАТНЫЙ НЕ отдаём: его мастер сам кладёт на exit'ы глаголом install-egress-key при
    push_egress_back. Это только показ строки, которую владелец ставит на бек."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import egress_key as egk
    pub = egk.egress_public_openssh(node_cfg.SERVERS_FERNET_KEY)
    if not pub:
        return {"status": "error", "msg": "SERVERS_FERNET_KEY не задан — egress-ключ не деривится"}
    return {"status": "ok", "pubkey": pub,
            "bek_line": egk.bek_authorized_line(node_cfg.SERVERS_FERNET_KEY),
            "via_exit_enabled": bool(node_cfg.EGRESS_VIA_EXIT_ENABLED)}


@router.post("/api/nodes/harden-ssh")
async def api_nodes_harden_ssh(request: Request):
    """Отключить вход по паролю (sshd) на ВСЕХ включённых нодах ОДНОЙ кнопкой —
    forced-command SSH. body {dry_run}: true → audit-ssh (только показать эффективное
    sshd -T + конкурентов), false → harden-ssh (нейтрализовать конкурирующий
    PasswordAuthentication yes + cloud-init off + sshd -t + reload + сверка sshd -T;
    анти-локаут в глаголе). Требует NODE_SSH_ENABLED + свежий node-agent («Обновить
    агент»). Ноды параллельно."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = bool(data.get("dry_run"))
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.harden_ssh_all_nodes(dry_run=dry, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "nodes.harden_ssh",
            details={"dry_run": dry, "ok": result.get("ok_count"), "failed": result.get("failed")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT,
        )
        skipped_n = len(result.get("skipped") or [])
        verb_txt = "Проверено" if dry else "Обработано"
        return {"status": "ok" if result.get("ok") else "error",
                "result": result,
                "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                "msg": (result.get("error")
                        or (f"{verb_txt} {result.get('ok_count', 0)}, ошибок {result.get('failed', 0)}"
                            + (f", пропущено {skipped_n} (выключены)" if skipped_n else "")))}
    except TimeoutError:
        return {"status": "error",
                "msg": f"SSH-хардненинг дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервано "
                       "(идемпотентно, повторите)."}
    except Exception as e:
        log.exception("harden-ssh failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/nodes/stabilize-net")
async def api_nodes_stabilize_net(request: Request):
    """Стабилизировать сеть на ВСЕХ включённых exit-нодах + их БЕКАХ (через exit) ОДНОЙ
    кнопкой — против «шумных соседей» хостера (пин MAC шлюза + neigh-лимиты v4/v6 + swap).
    body {dry_run, accept_ra_off}. dry_run=true → только план. Требует NODE_SSH_ENABLED +
    свежий node-agent («Обновить агент»)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = bool(data.get("dry_run"))
    ara = bool(data.get("accept_ra_off"))
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            result = await node_orchestrator.stabilize_net_all_nodes(
                dry_run=dry, accept_ra_off=ara, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "nodes.stabilize_net",
            details={"dry_run": dry, "ok": result.get("ok_count"), "failed": result.get("failed")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT,
        )
        nb = len(result.get("bek_results") or [])
        verb_txt = "План сети для" if dry else "Стабилизировано"
        return {"status": "ok" if result.get("ok") else "error", "result": result,
                "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                "msg": (result.get("error")
                        or (f"{verb_txt} {result.get('ok_count', 0)}, ошибок {result.get('failed', 0)}"
                            + (f" (вкл. беков: {nb})" if nb else "")))}
    except TimeoutError:
        return {"status": "error",
                "msg": f"Стабилизация дольше {node_cfg.NODE_PROVISION_TIMEOUT}с — прервано (идемпотентно, повторите)."}
    except Exception as e:  # noqa: BLE001
        log.exception("stabilize-net failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/stabilize-net")
async def api_server_stabilize_net(server_id: int, request: Request):
    """Стабилизировать сеть ОДНОЙ ноды (карточки) — для проверки до прогона на всех.
    body {dry_run, accept_ra_off}. Глагол net-stabilize по forced-command SSH. Возвращает
    report (хвост вывода скрипта)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    dry = bool(data.get("dry_run", True))
    ara = bool(data.get("accept_ra_off"))
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            res = await node_orchestrator.stabilize_net_node(
                server_id, dry_run=dry, accept_ra_off=ara, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "server.stabilize_net",
            target=f"server_id={server_id}", details={"dry_run": dry, "ok": res.get("ok")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok" if res.get("ok") else "error", "result": res,
                "flag_enabled": bool(node_cfg.NODE_SSH_ENABLED),
                "msg": res.get("error") or res.get("msg")
                       or ("План сети готов" if dry else "Сеть ноды стабилизирована")}
    except TimeoutError:
        return {"status": "error", "msg": "нода не ответила вовремя (stabilize-net)"}
    except Exception as e:  # noqa: BLE001
        log.exception("stabilize-net server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


async def _bek_card(request: Request, server_id: int):
    """Прочитать bek_host/bek_ssh_port карточки exit (у бека нет своей строки servers)."""
    async with request.app.state.db.acquire() as conn:
        row = await conn.fetchrow("SELECT bek_host, bek_ssh_port FROM servers WHERE id=$1", server_id)
    return dict(row) if row else None


@router.post("/api/server/{server_id}/stabilize-net-bek")
async def api_server_stabilize_net_bek(server_id: int, request: Request):
    """Стабилизировать сеть БЕКА карточки #server_id через exit. body {via_exit_id?, dry_run,
    accept_ra_off}. via_exit_id — РЕЛЕЙНЫЙ exit (если назначенный недоступен: egress-ключ
    универсален, любой exit рулит любым беком), по умолчанию — сама карточка #server_id."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    card = await _bek_card(request, server_id)
    if not card or not (card.get("bek_host") or "").strip():
        return {"status": "error", "msg": "У этой карточки нет привязанного бека (bek_host пуст)"}
    via = int(data.get("via_exit_id") or server_id)
    dry = bool(data.get("dry_run", True))
    ara = bool(data.get("accept_ra_off"))
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            res = await node_orchestrator.stabilize_net_bek(
                card["bek_host"], card.get("bek_ssh_port"), via_exit_id=via,
                dry_run=dry, accept_ra_off=ara, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "server.stabilize_net_bek",
            target=f"server_id={server_id}", details={"via_exit_id": via, "dry_run": dry, "ok": res.get("ok")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok" if res.get("ok") else "error", "result": res,
                "msg": res.get("error") or res.get("msg")
                       or (("План бека готов" if dry else "Сеть бека стабилизирована") + f" (через exit #{via})")}
    except TimeoutError:
        return {"status": "error", "msg": "нода не ответила вовремя (stabilize-net-bek)"}
    except Exception as e:  # noqa: BLE001
        log.exception("stabilize-net-bek server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/server/{server_id}/update-agent-bek")
async def api_server_update_agent_bek(server_id: int, request: Request):
    """Обновить node-agent БЕКА карточки #server_id через exit — РЕЛЕЙ БАЙТАМИ: exit отдаёт
    беку свой свежий deploy/ по egress-ключу (глагол recv-agent), бек НЕ ходит в HTTP.
    body {via_exit_id?, base_url?}. via_exit_id — РЕЛЕЙНЫЙ exit (если назначенный недоступен).
    base_url — ОПЦИОНАЛЬНЫЙ разовый HTTP-фолбэк, если у бека ещё старый агент без recv-agent
    (пусто → NODE_BEK_DEPLOY_BASE_URL→NODE_DEPLOY_BASE_URL). ⚠️ exit должен быть свежим — обнови
    его агент раньше (его deploy/ и уходит беку)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    card = await _bek_card(request, server_id)
    if not card or not (card.get("bek_host") or "").strip():
        return {"status": "error", "msg": "У этой карточки нет привязанного бека (bek_host пуст)"}
    via = int(data.get("via_exit_id") or server_id)
    base_url = (data.get("base_url") or "").strip() or None
    who = audit_log.admin_who(request)
    try:
        async with asyncio.timeout(node_cfg.NODE_PROVISION_TIMEOUT):
            res = await node_orchestrator.update_agent_bek(
                card["bek_host"], card.get("bek_ssh_port"), via_exit_id=via, base_url=base_url, actor=who)
        await audit_log.log_action_bounded(
            request.app.state.db, who, "server.update_agent_bek",
            target=f"server_id={server_id}", details={"via_exit_id": via, "ok": res.get("ok")},
            timeout=node_cfg.NODE_AUDIT_TIMEOUT)
        return {"status": "ok" if res.get("ok") else "error", "result": res,
                "msg": res.get("error") or res.get("msg") or f"Агент бека обновлён (через exit #{via})"}
    except TimeoutError:
        return {"status": "error", "msg": "нода не ответила вовремя (update-agent-bek)"}
    except Exception as e:  # noqa: BLE001
        log.exception("update-agent-bek server=%s failed: %s", server_id, e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/device/delete")
async def api_device_delete(request: Request):
    """Удаление устройства из админки. В per-device модели у каждого
    устройства свой клиент в xray, снимаем именно его."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    device_id = data.get("device_id")
    if not uid or not device_id:
        return {"status": "error", "msg": "Нужны user_id и device_id"}
    try:
        async with request.app.state.db.acquire() as conn:
            # Достаём short'ы ДО DELETE, чтобы знать какой xray-клиент снимать.
            user_short = await conn.fetchval(
                "SELECT user_short FROM users WHERE user_id = $1", int(uid),
            )
            device_short = await conn.fetchval(
                "SELECT device_short FROM devices WHERE id = $1 AND user_id = $2",
                str(device_id), int(uid),
            )
            row = await users_store.delete_device(conn, uid, device_id)
            if row:
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "device.delete",
                    target=f"user_id={uid} device={device_id}",
                    details={"short_id": row.get("short_id"), "name": row.get("name")},
                )
        if not row:
            return {"status": "error", "msg": "Устройство не найдено у этого пользователя"}
        # Sprint 3.C: чистим кеш и IP-ZSET; делать после DELETE из БД.
        await sub_cache.invalidate_device(str(device_id))
        if user_short and device_short:
            email_to_remove = users_store.email_for_device(user_short, device_short)
            try:
                failed_ids = await xray_api.remove_client_by_email(email_to_remove)
                # Sprint 4.A: повторим позже на упавших панелях.
                if failed_ids:
                    async with request.app.state.db.acquire() as conn2:
                        for sid in failed_ids:
                            await xray_retry.enqueue_op(
                                conn2, "remove", sid, email_to_remove,
                                error="initial remove failed (admin)",
                            )
            except Exception as e:
                await error_log.log_error(
                    "Удаление с VPN-панели не удалось (БД уже чистая)",
                    source="admin_panel", level="warning",
                    details=f"user_id={uid} device={device_id}: {type(e).__name__}: {e}",
                )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/devices/{device_id}/rebalance")
async def api_device_rebalance(request: Request, device_id: str):
    """8.3: ручной триггер Smart Routing rebalance для одного устройства.

    Используется:
      • Как «принудительно перекинуть» из карточки пользователя в админке —
        если админ поменял pool_servers или plan_pools и хочет чтобы
        конкретный клиент переехал сразу, а не дожидался ночного cron'а.
      • Для отладки/QA: проверить что resolve+diff+add/remove работают на
        конкретном подопытном устройстве без ожидания 04:15.

    8.3.1 — Manual Override для стресс-тестов ядра xray. Тело:
      {
        "force_add_servers":    [3, 5],   // optional list[int]
        "force_remove_servers": [1]        // optional list[int]
      }
    Если хотя бы один из force_* не None — `resolve_servers_for_plan`
    игнорируется, `rebalance_device` считает
    `new_set = (assigned | force_add) - force_remove`. Тариф, is_active,
    пустой резолв — всё пропускается, включая case когда new_set пустой
    (клиент удаляется отовсюду — тест: рвётся ли текущая UDP-сессия).

    Возвращает {status, before, after, added, removed, skipped, strategy,
    reason}. strategy='resolve'|'manual'. Идемпотентно."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        body: dict = {}
        try:
            body = await request.json()
        except Exception:
            # Пустой body / не-JSON — валидный кейс: обычный rebalance без override.
            body = {}

        # 8.3.3 hotfix2: явный флаг `manual_override` разделяет концепции.
        # Раньше endpoint включал override_mode если force_add/remove не None —
        # но старый закэшированный JS в браузере админа мог сам вычислить
        # diff (to_add=new, to_remove=assigned-new) и передать как «force»,
        # включив ложный instant remove при **обычном** клике «rebalance».
        # Симптом: в логах `Pull-GC Debug ... force_add=[1,3] force_remove=[2]
        # override=True` при пустых полях UI — юзер не заполнял ничего.
        # Теперь force_* принимаются ТОЛЬКО если явно установлен
        # `"manual_override": true`. Без этого флага любые force-поля в
        # payload'e игнорируются — это защита от подобных багов навсегда.
        override_flag = bool(body.get("manual_override"))
        raw_add = body.get("force_add_servers")
        raw_remove = body.get("force_remove_servers")
        log.info(
            "[Rebalance API] device=%s manual_override=%s "
            "raw_force_add=%r raw_force_remove=%r "
            "(override=%s → force будет %s)",
            device_id, override_flag, raw_add, raw_remove, override_flag,
            "прочтён из body" if override_flag else "проигнорирован",
        )
        force_add = None
        force_remove = None
        if override_flag:
            try:
                force_add = _parse_server_ids_list(raw_add, "force_add_servers")
                force_remove = _parse_server_ids_list(
                    raw_remove, "force_remove_servers"
                )
            except ValueError as e:
                return {"status": "error", "msg": str(e)}
            if force_add is None and force_remove is None:
                return {
                    "status": "error",
                    "msg": "manual_override=true, но оба поля force_add_servers "
                           "и force_remove_servers пусты. Заполни хотя бы одно.",
                }

        async with request.app.state.db.acquire() as conn:
            result = await device_service.rebalance_device(
                conn, str(device_id), actor="admin",
                force_add=force_add, force_remove=force_remove,
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "device.rebalance",
                target=f"device={device_id}",
                details={
                    "strategy": result.get("strategy"),
                    "before": result.get("before"),
                    "after": result.get("after"),
                    "added": result.get("added"),
                    "removed": result.get("removed"),
                    "skipped": result.get("skipped"),
                    "reason": result.get("reason"),
                    "force_add": sorted(force_add) if force_add else None,
                    "force_remove": sorted(force_remove) if force_remove else None,
                },
            )
        return {"status": "ok", **result}
    except device_service.DeviceError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        log.exception("device_rebalance failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}

@router.post("/api/rebalance/run")
async def api_rebalance_run(request: Request):
    """Ручной ГЛОБАЛЬНЫЙ Smart Routing rebalance («🔄 Ребаланс сейчас» в админке).

    Ночной авто-ребаланс по умолчанию выключен (SMART_ROUTING_NIGHTLY_ENABLED=
    false) — устройства переезжают on-demand (add_device / «обновить ключ»).
    Этот эндпоинт — РУЧНОЙ прогон: ставит в очередь arq-джобу
    `nightly_rebalance(manual=True)`, которая МЯГКО (через гистерезис/ping-pong)
    пере-резолвит базу и перекидывает устройства на наименее загруженные серверы
    пулов. Обрабатывает до `NIGHTLY_REBALANCE_BATCH` (500) устройств за прогон
    (сортировка `last_rebalanced_at NULLS FIRST`) — для большой базы кликнуть
    повторно. Fire-and-forget: прогресс в логах sihaworker (`[SmartRouting]…`)."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        from core import arq_client
        job = await arq_client.enqueue("nightly_rebalance", manual=True)
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "rebalance.run_all",
                target="all_devices",
                details={"queued": bool(job),
                         "job_id": getattr(job, "job_id", None)},
            )
        if not job:
            return {"status": "error",
                    "msg": "Не удалось поставить задачу (Redis недоступен?)"}
        return {"status": "ok", "queued": True,
                "msg": "Ребаланс запущен в фоне. Прогресс — в логах sihaworker."}
    except Exception as e:
        log.exception("api_rebalance_run failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}


@router.post("/api/resync/run")
async def api_resync_run(request: Request):
    """Ручной ГЛОБАЛЬНЫЙ пере-синк `assigned` по всем тарифам («Пере-синк
    назначений»). Это НЕ ребаланс нагрузки: липкий резолв — прямые plan_servers
    отдаются всем, выбранный сервер ПУЛА сохраняется (существующих не двигает),
    least_loaded берётся только там, где член пула пропал / устройство осиротело.
    Обычно ресинк enqueue'ится автоматически при сохранении тарифа/пула; эта
    кнопка — прогнать вручную после серии правок. Enqueue по каждому тарифу."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        async with request.app.state.db.acquire() as conn:
            plan_rows = await conn.fetch("SELECT id FROM plans")
        plan_ids = [int(r["id"]) for r in plan_rows]
        n = await _enqueue_resync_plans(plan_ids)
        async with request.app.state.db.acquire() as conn:
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "resync.run_all", target="all_plans",
                details={"plans": len(plan_ids), "queued": n},
            )
        if not n:
            return {"status": "error",
                    "msg": "Не удалось поставить задачи (Redis недоступен?)"}
        return {"status": "ok", "queued": True,
                "msg": f"Пере-синк запущен для {n} тариф(ов). Прогресс — в логах sihaworker."}
    except Exception as e:
        log.exception("api_resync_run failed: %s", e)
        return {"status": "error", "msg": f"Внутренняя ошибка: {e}"}

@router.get("/api/plans")
async def api_plans_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await users_store.get_plans(conn, active_only=False)
    return {"status": "ok", "items": items}

@router.post("/api/plans/save")
async def api_plans_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    name = (data.get("name") or "").strip()
    if not name:
        return {"status": "error", "msg": "Укажите название тарифа"}
    try:
        price = float(data.get("price_per_day"))
    except (TypeError, ValueError):
        return {"status": "error", "msg": "Цена должна быть числом"}
    if price < 0:
        return {"status": "error", "msg": "Цена не может быть отрицательной"}
    description = (data.get("description") or "").strip() or None
    is_active = bool(data.get("is_active", True))
    is_private = bool(data.get("is_private", False))
    sort_order = int(data.get("sort_order") or 0)
    # Формат подписки тарифа: только 'plain'|'json', иначе — 'plain'.
    sub_format = (data.get("sub_format") or "plain").strip().lower()
    if sub_format not in ("plain", "json"):
        sub_format = "plain"
    # Phase 5 — БС/обход-тариф. billing_period='month' → месячный (sihabypass,
    # исключён из подневного). is_bypass → провижн с квотой + /sub-обход.
    # built_in_reserve (АВТО-дубли) / cdn_standalone (СВОБОДА) — что видит клиент.
    billing_period = (data.get("billing_period") or "day").strip().lower()
    if billing_period not in ("day", "month"):
        billing_period = "day"
    is_bypass = bool(data.get("is_bypass", False))
    built_in_reserve = bool(data.get("built_in_reserve", False))
    cdn_standalone = bool(data.get("cdn_standalone", False))
    # cdn_testing — отдавать тестируемые CDN-фронты (cdn_fronts.testing) отдельными
    # контейнерами «Тестирование» (не смешивая с боевыми АВТО/СВОБОДА).
    cdn_testing = bool(data.get("cdn_testing", False))
    # Квота трафика тарифа — дробная (напр. 0.5 ГБ у бонус-тарифа): float, не int
    # (int("0.5") падал → тариф не сохранялся; int(0.5) резал в 0 = «без лимита»).
    try:
        data_quota_gb = float(data.get("data_quota_gb") or 0) or None
    except (TypeError, ValueError):
        data_quota_gb = None
    # Сетка цен помесячно {N: цена} — редактируется в карточке тарифа. Пусто →
    # NULL (fallback на business_settings). Нормализация — чистая (тест в bypass).
    _tiers = bypass.normalize_price_tiers(data.get("price_tiers"))
    price_tiers_json = json.dumps(_tiers) if _tiers else None
    # Per-тир override квоты трафика {N: ГБ} — своя квота на число пользователей
    # вместо общей data_quota_gb. Пусто → NULL (везде берётся общая квота).
    _qtiers = bypass.normalize_quota_tiers(data.get("quota_tiers"))
    quota_tiers_json = json.dumps(_qtiers) if _qtiers else None
    # Бонусные тарифы (follow-up): роль тарифа (— / welcome / promo) + срок бонуса +
    # тариф-приёмник. Настраивается прямо в карточке (юзер: минимум правок файлов).
    # Роль — синглтон: ниже снимаем её с других тарифов.
    bonus_role = (data.get("bonus_role") or "").strip().lower()
    if bonus_role not in ("welcome", "promo"):
        bonus_role = None
    try:
        bonus_days = int(data.get("bonus_days") or 0) or None
    except (TypeError, ValueError):
        bonus_days = None
    try:
        bonus_convert_to_plan_id = int(data.get("bonus_convert_to_plan_id") or 0) or None
    except (TypeError, ValueError):
        bonus_convert_to_plan_id = None
    # Минимум HWID-слотов («устройств») на подписку этого тарифа — поверх купленных
    # мест (`devices.user_count`), без оплаты тира: «за 200 ₽ — 2 устройства», ПРОМО
    # и бонус на двоих. Пусто/0 → NULL (минимума нет; у подневных действует hot-ключ
    # DAILY_DEVICE_SLOTS). Кламп 1..12 — защита от опечатки вроде 100.
    try:
        device_slots = int(data.get("device_slots") or 0) or None
    except (TypeError, ValueError):
        device_slots = None
    if device_slots is not None:
        device_slots = max(1, min(12, device_slots))
    # Собственное объявление тарифа в подписке (приоритет 1 над общим). Пусто → NULL.
    announce = (data.get("announce") or "").strip() or None
    # Smart Routing bindings.
    server_ids = [int(x) for x in (data.get("server_ids") or [])]
    pool_ids   = [int(x) for x in (data.get("pool_ids")   or [])]
    try:
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                plan_id = int(data["id"])
                # Защита: нельзя убрать тир из сетки, если его используют действующие
                # подписки — иначе они повиснут tier_unavailable (боевой баг окт-2026).
                # Только месячный (у подневного тиров нет). Чистая bypass.tiers_missing_
                # for_devices (тест=бой).
                if billing_period == "month":
                    _used = await conn.fetch(
                        "SELECT DISTINCT COALESCE(user_count, 1) AS uc "
                        "  FROM devices WHERE plan_id = $1", plan_id)
                    _missing = bypass.tiers_missing_for_devices(
                        _tiers, [r["uc"] for r in _used])
                    if _missing:
                        return {"status": "error",
                                "msg": "Нельзя убрать тир на "
                                       + ", ".join(f"{n} польз." for n in _missing)
                                       + " — его используют действующие подписки. "
                                       "Сначала переведите эти подписки на другой "
                                       "тир/тариф, затем удаляйте тир."}
                # Старые биндинги ДО замены — сравним с новыми, чтобы гонять
                # ресинк assigned только при РЕАЛЬНОМ изменении состава серверов.
                _old_b = await server_store.get_plan_bindings(conn, plan_id)
                await conn.execute(
                    """UPDATE plans SET name=$1, price_per_day=$2, description=$3,
                                        is_active=$4, sort_order=$5, is_private=$6,
                                        sub_format=$7, billing_period=$8,
                                        is_bypass=$9, built_in_reserve=$10,
                                        cdn_standalone=$11, data_quota_gb=$12,
                                        price_tiers=$13::jsonb,
                                        quota_tiers=$14::jsonb,
                                        bonus_role=$15, bonus_days=$16,
                                        bonus_convert_to_plan_id=$17,
                                        announce=$18, cdn_testing=$19,
                                        device_slots=$20
                       WHERE id=$21""",
                    name, price, description, is_active, sort_order, is_private,
                    sub_format, billing_period, is_bypass, built_in_reserve,
                    cdn_standalone, data_quota_gb, price_tiers_json,
                    quota_tiers_json, bonus_role, bonus_days,
                    bonus_convert_to_plan_id, announce, cdn_testing,
                    device_slots, plan_id,
                )
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "plan.update", target=f"plan_id={data['id']}",
                    details={"name": name, "price_per_day": price,
                             "is_active": is_active, "is_private": is_private,
                             "sub_format": sub_format,
                             "server_ids": server_ids, "pool_ids": pool_ids},
                )
            else:
                plan_id = await conn.fetchval(
                    """INSERT INTO plans (name, price_per_day, description,
                                          is_active, sort_order, is_private, sub_format,
                                          billing_period, is_bypass, built_in_reserve,
                                          cdn_standalone, data_quota_gb, price_tiers,
                                          quota_tiers, bonus_role, bonus_days,
                                          bonus_convert_to_plan_id, announce, cdn_testing,
                                          device_slots)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb, $14::jsonb,
                               $15, $16, $17, $18, $19, $20)
                       RETURNING id""",
                    name, price, description, is_active, sort_order, is_private,
                    sub_format, billing_period, is_bypass, built_in_reserve,
                    cdn_standalone, data_quota_gb, price_tiers_json,
                    quota_tiers_json, bonus_role, bonus_days,
                    bonus_convert_to_plan_id, announce, cdn_testing,
                    device_slots,
                )
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "plan.add", target=f"plan_id={plan_id}",
                    details={"name": name, "price_per_day": price,
                             "is_private": is_private, "sub_format": sub_format},
                )
            # Синглтон бонус-роли: ровно один тариф welcome и один promo. Снимаем роль
            # с прочих тарифов (юзер выбрал ИМЕННО этот как приветственный/промо).
            if bonus_role:
                await conn.execute(
                    "UPDATE plans SET bonus_role = NULL "
                    "WHERE bonus_role = $1 AND id <> $2",
                    bonus_role, int(plan_id),
                )
            # Smart Routing: атомарный REPLACE plan_servers + plan_pools.
            await server_store.set_plan_bindings(
                conn, plan_id,
                server_ids=server_ids, pool_ids=pool_ids,
            )
        # Пропагация изменения конфигурации тарифа в assigned затронутых устройств
        # (липкий ресинк, arq). Только для СУЩЕСТВУЮЩЕГО тарифа (у нового ещё нет
        # устройств) и только если состав серверов/пулов реально изменился.
        # Fire-and-forget, fail-soft (enqueue не роняет сохранение).
        if data.get("id"):
            bindings_changed = (
                set(_old_b.get("server_ids") or []) != set(server_ids)
                or set(_old_b.get("pool_ids") or []) != set(pool_ids)
            )
            if bindings_changed:
                from core import arq_client
                await arq_client.enqueue("resync_plan_assignments", plan_id=int(plan_id))
        return {"status": "ok", "id": plan_id}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/plan/{plan_id}/bindings")
async def api_plan_bindings(plan_id: int, request: Request):
    """Server/pool assignments + используемые тиры для plan editor.
    {server_ids, pool_ids, used_tiers}. used_tiers — user_count действующих
    подписок тарифа: редактор залочит эти тиры от удаления (серверная защита в
    api_plans_save)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        b = await server_store.get_plan_bindings(conn, plan_id)
        used = await conn.fetch(
            "SELECT DISTINCT COALESCE(user_count, 1) AS uc "
            "  FROM devices WHERE plan_id = $1 ORDER BY uc", int(plan_id))
    return {"status": "ok", **b, "used_tiers": [r["uc"] for r in used]}

@router.post("/api/plans/delete")
async def api_plans_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            in_use = await conn.fetchval(
                "SELECT COUNT(*) FROM devices WHERE plan_id = $1", int(data["id"]),
            )
            if in_use:
                return {"status": "error",
                        "msg": f"Нельзя удалить: тариф используют {in_use} устройств(а). "
                               f"Сначала переведите их на другой тариф или отключите этот."}
            await conn.execute("DELETE FROM plans WHERE id = $1", int(data["id"]))
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "plan.delete", target=f"plan_id={data['id']}",
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/plans/toggle")
async def api_plans_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            st = await conn.fetchval(
                "UPDATE plans SET is_active = NOT is_active WHERE id = $1 RETURNING is_active",
                int(data["id"]),
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "plan.toggle", target=f"plan_id={data['id']}",
                details={"is_active": st},
            )
        return {"status": "ok", "is_active": st}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/domains")
async def api_domains_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    # Раздел «Домены» показывает только глобальные (server_id IS NULL);
    # per-server домены живут в редакторе сервера.
    async with request.app.state.db.acquire() as conn:
        items = await domain_store.list_global(conn)
    return {"status": "ok", "items": items}

@router.get("/api/server/{server_id}/domains")
async def api_server_domains(server_id: int, request: Request):
    """Домены/IP, привязанные к конкретному серверу (для редактора сервера)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await domain_store.list_server_domains(conn, server_id)
    return {"status": "ok", "items": items}

@router.post("/api/domains/save")
async def api_domains_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    host = (data.get("host") or "").strip()
    if not host:
        return {"status": "error", "msg": "Укажите хост"}
    raw_port = data.get("port")
    port = int(raw_port) if str(raw_port or "").strip().isdigit() else None
    # server_id задан → per-server домен (виден только inbound-ам этого сервера);
    # None → глобальный (как раньше). Учитывается только при создании.
    raw_sid = data.get("server_id")
    server_id = int(raw_sid) if str(raw_sid or "").strip().isdigit() else None
    try:
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                await domain_store.update(conn, data["id"], host, port, data.get("label", ""))
            else:
                await domain_store.add(conn, host, port, data.get("label", ""),
                                       server_id=server_id)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/domains/delete")
async def api_domains_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            await domain_store.delete(conn, data["id"])
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/domains/toggle")
async def api_domains_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            st = await domain_store.toggle(conn, data["id"])
        return {"status": "ok", "is_active": st}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

# ─────────────── CDN-фронты (Phase 5, БС/обход) ───────────────
@router.get("/api/cdn-fronts")
async def api_cdn_fronts_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await cdn_fronts_store.list_fronts(conn)
    return {"status": "ok", "items": items}


@router.post("/api/cdn-fronts/save")
async def api_cdn_fronts_save(request: Request):
    """Upsert CDN-фронта по домену (add_front = ON CONFLICT(domain) DO UPDATE)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    domain = (data.get("domain") or "").strip()
    if not domain:
        return {"status": "error", "msg": "Укажите домен фронта (напр. cdn.edge.invalid)"}
    uplink = (data.get("uplink_method") or "OPTIONS").strip().upper()
    if uplink not in ("OPTIONS", "GET", "POST", "PUT", "PATCH", "HEAD"):
        uplink = "OPTIONS"
    raw_sid = data.get("origin_server_id")
    origin_server_id = int(raw_sid) if str(raw_sid or "").strip().isdigit() else None
    raw_sort = str(data.get("sort_order") or "").strip()
    sort_order = int(raw_sort) if raw_sort.lstrip("-").isdigit() else 0
    # testing — фронт «в тесте»: не в АВТО/СВОБОДУ, а отдельным контейнером
    # «Тестирование» тарифам с cdn_testing (проверка нового CDN на устройствах).
    testing = bool(data.get("testing", False))
    # template — имя CDN-шаблона (core/cdn_templates.json): client_stream вербатим.
    # Пусто → дефолты SUB_CDN_* + params. Имя валидируется на длину/пробелы; факт
    # существования шаблона в файле не проверяем (файл hot-reload, fail-soft к дефолтам).
    template = (data.get("template") or "").strip()[:64]
    # test_path — для фронта «в тесте»: путь инбаунда origin, через который тоннелить
    # тест (пусто → СВОБОДА-вход). См. stores/bypass.testing_front_containers.
    test_path = (data.get("test_path") or "").strip()[:255]
    # test_uuid — фикс-UUID тест-клиента: контейнер теста идёт под ним (не UUID
    # устройства), клиента на инбаунд не довешиваем (1 клиент = тест, добавляет владелец).
    test_uuid = (data.get("test_uuid") or "").strip()[:36]
    # Роли фронта (SUB_CDN_ROLES_ENABLED): role_bypass — участвует в обходе
    # (АВТО-дубли/СВОБОДА); role_sub — хост URL подписки (Часть 2). Деф. role_bypass
    # True (ключ отсутствует → прежнее поведение), role_sub False.
    role_bypass = bool(data.get("role_bypass", True))
    role_sub = bool(data.get("role_sub", False))
    # params — механизм обхода per-front (path/uplink/padding/sc*), редактируется в
    # карточке фронта JSON-редактором. Принимаем объект или JSON-строку; пусто → NULL
    # (дефолты SUB_CDN_* из config). Без хардкода механизма в коде.
    params_raw = data.get("params")
    params = None
    if isinstance(params_raw, dict):
        params = params_raw or None
    elif isinstance(params_raw, str) and params_raw.strip():
        try:
            parsed = json.loads(params_raw)
        except ValueError:
            return {"status": "error", "msg": "params: некорректный JSON"}
        if not isinstance(parsed, dict):
            return {"status": "error", "msg": "params должен быть JSON-объектом {…}"}
        params = parsed or None
    # plan_ids — пер-тарифная привязка role_sub-хоста подписки (cdn_front_plans):
    # пусто = фронт для всех тарифов, иначе только перечисленным. Касается ТОЛЬКО
    # выбора хоста /sub; role_bypass (АВТО/СВОБОДА) не гейтится.
    plan_ids = [int(p) for p in (data.get("plan_ids") or []) if str(p).strip().lstrip("-").isdigit()]
    try:
        async with request.app.state.db.acquire() as conn:
            fid = await cdn_fronts_store.add_front(
                conn, domain=domain,
                provider=(data.get("provider") or "").strip(),
                uplink_method=uplink, origin_server_id=origin_server_id,
                sort_order=sort_order, testing=testing, template=template,
                test_path=test_path, test_uuid=test_uuid,
                role_bypass=role_bypass, role_sub=role_sub, params=params,
            )
            await cdn_fronts_store.set_front_plans(conn, fid, plan_ids)
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "cdn_front.save",
                target=domain, details={"uplink": uplink,
                                        "origin_server_id": origin_server_id,
                                        "sort_order": sort_order,
                                        "testing": testing,
                                        "template": template,
                                        "test_path": test_path,
                                        "test_uuid": test_uuid,
                                        "role_bypass": role_bypass,
                                        "role_sub": role_sub,
                                        "plan_ids": plan_ids},
            )
        # Правка CDN-фронта (шаблон/uplink/params/роли) влияет на РЕНДЕР обход-конфига
        # → сбрасываем кэш /sub, иначе при длинном TTL клиенты держат старый обход до
        # часа (анти-ТСПУ правка не долетает). Мягко (serve-stale), fail-soft внутри.
        await sub_cache.mark_all_stale_response()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/cdn-fronts/toggle")
async def api_cdn_fronts_toggle(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            fronts = await cdn_fronts_store.list_fronts(conn)
            cur = next((f for f in fronts if f["id"] == int(data["id"])), None)
            new_state = not (cur and cur.get("enabled"))
            await cdn_fronts_store.set_enabled(conn, int(data["id"]), new_state)
        await sub_cache.mark_all_stale_response()   # вкл/выкл фронта → сброс кэша /sub (serve-stale)
        return {"status": "ok", "enabled": new_state}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/cdn-fronts/delete")
async def api_cdn_fronts_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        async with request.app.state.db.acquire() as conn:
            await cdn_fronts_store.delete_front(conn, int(data["id"]))
        await sub_cache.mark_all_stale_response()   # удаление фронта → сброс кэша /sub (serve-stale)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.get("/api/inbounds/all")
async def api_inbounds_all(request: Request):
    """Параллельно тянет inbound'ы со всех активных серверов и склеивает с
    текущими override'ами + доступным пулом доменов."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        servers = await server_store.list_servers(conn)
        domains = await domain_store.list_active(conn)
        ov_rows = await inbound_overrides_store.list_all(conn)
    active = [s for s in servers if s.get("is_active")]
    rows = await xray_api.fetch_all_inbounds(active)
    ov_idx = {(r["server_id"], r["inbound_id"]): r for r in ov_rows}
    server_by_id = {s.get("id"): s for s in active}
    # Карта override'ов в формате get_map (host/port/url_params/client_stream_json) —
    # нужна рендеру клиентской конфигурации инбаунда (host/домен/правка учитываются).
    overrides_map = await inbound_overrides_store.get_map()

    def _pretty(ob) -> str:
        return json.dumps(ob, ensure_ascii=False, indent=2) if isinstance(ob, dict) else ""

    out = []
    for r in rows:
        inb = r["inbound"]
        key = (r["server_id"], inb["id"])
        ov = ov_idx.get(key) or {}
        srv = server_by_id.get(r["server_id"]) or {}
        # Валидный override = извлекаемый streamSettings (легаси-фрагмент старой
        # модели шаблонов → {} → трактуем как «нет правки», без ложного бейджа).
        has_override = bool(xray_api._inbound_stream_override(ov.get("client_stream_json")))
        # Полный клиентский outbound этого инбаунда (без контейнерного boilerplate):
        #   • effective — что реально уйдёт клиенту (с применённой правкой, если есть);
        #   • default   — чистый нода-дефолт (для кнопки «Сбросить»).
        eff_ob = xray_api.render_inbound_client_outbound(
            srv, inb, overrides_map, with_override=True) if srv else None
        def_ob = (xray_api.render_inbound_client_outbound(
            srv, inb, overrides_map, with_override=False)
            if (srv and has_override) else eff_ob)
        out.append({
            "server_id": r["server_id"],
            "server_name": r["server_name"],
            "server_host": r["server_host"],
            "server_client_host": r["server_client_host"],
            "inbound_id": inb["id"],
            "port": inb.get("port"),
            "remark": inb.get("remark") or "",
            "protocol": inb.get("protocol") or "",
            "network": inb.get("network") or "",
            "security": inb.get("security") or "none",
            "enable": inb.get("enable", True),
            "domain_id": ov.get("domain_id"),
            "domain_label": ov.get("domain_label"),
            "domain_host": ov.get("domain_host"),
            "url_params_json": ov.get("url_params_json") or "",
            "port_hop_range": ov.get("port_hop_range") or "",
            "hop_interval": ov.get("hop_interval"),
            # Клиентская конфигурация подключения (populated-редактор в админке).
            "has_client_override": has_override,
            "client_stream_mode": ov.get("client_stream_mode") or "",  # manual/template/default
            "client_outbound_json": _pretty(eff_ob),          # прелл: что отдаётся
            "client_outbound_default_json": _pretty(def_ob),  # для «Сбросить»
        })
    return {"status": "ok", "items": out, "domains": domains,
            "client_stream_enabled": bool(node_cfg.SUB_INBOUND_CLIENT_STREAM_ENABLED)}

@router.post("/api/inbounds/override")
async def api_inbounds_override(request: Request):
    """Назначает (или сбрасывает) override-домен для (server_id, inbound_id).
    domain_id=null/0 → возвращаемся к server.host."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    sid = data.get("server_id")
    iid = data.get("inbound_id")
    did = data.get("domain_id")
    if sid is None or iid is None:
        return {"status": "error", "msg": "Нужны server_id и inbound_id"}
    try:
        async with request.app.state.db.acquire() as conn:
            await inbound_overrides_store.set_override(
                conn, int(sid), int(iid),
                int(did) if did else None,
                remark=data.get("remark"),
                port=int(data["port"]) if data.get("port") else None,
            )
            # /sub кэшируется в devices.key_string (до 1ч) и в Redis (60с) —
            # без сброса admin-изменения хоста не подхватываются.
            await inbound_overrides_store.invalidate_subscription_caches(conn)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/inbounds/url_params")
async def api_inbounds_url_params(request: Request):
    """Сохранить JSON-патч URL-параметров для (server_id, inbound_id).
    Пустая строка → стереть патч."""
    import json as _json
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    sid = data.get("server_id")
    iid = data.get("inbound_id")
    raw = (data.get("url_params_json") or "").strip()
    if sid is None or iid is None:
        return {"status": "error", "msg": "Нужны server_id и inbound_id"}
    if raw:
        try:
            parsed = _json.loads(raw)
            if not isinstance(parsed, dict):
                return {"status": "error", "msg": "Ожидался JSON-объект {...}"}
            raw = _json.dumps(parsed, ensure_ascii=False)
        except Exception as e:
            return {"status": "error", "msg": f"Невалидный JSON: {e}"}
    else:
        raw = None
    try:
        async with request.app.state.db.acquire() as conn:
            await inbound_overrides_store.set_url_params(conn, int(sid), int(iid), raw)
            await inbound_overrides_store.invalidate_subscription_caches(conn)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/inbounds/client_stream")
async def api_inbounds_client_stream(request: Request):
    """Клиентская КОНФИГУРАЦИЯ подключения (инбаунда) для (server_id, inbound_id).
    Владелец присылает ПОЛНЫЙ клиентский outbound (или его `streamSettings`) из
    карточки инбаунда — сохраняем `streamSettings` как личную правку ТОЛЬКО этого
    подключения. Пустая строка → сброс к нода-дефолту. Применяется в /sub за флагом
    SUB_INBOUND_CLIENT_STREAM_ENABLED; идентичность ноды (транспорт/host/path/sni)
    всегда подставляется поверх правки (см. xray_json.merge_client_stream_override)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    sid = data.get("server_id")
    iid = data.get("inbound_id")
    if sid is None or iid is None:
        return {"status": "error", "msg": "Нужны server_id и inbound_id"}
    # mode — режим наследования правки шаблона по @tpl: manual (своя правка) /
    # template (брать от шаблона) / default (нода-дефолт). Нет mode → легаси (manual/сброс).
    from stores import conn_templates as _ct
    mode = (data.get("mode") or "").strip().lower() or None
    if mode and mode not in _ct.CLIENT_STREAM_MODES:
        return {"status": "error", "msg": f"Неизвестный режим: {mode}"}
    raw = (data.get("client_stream_json") or "").strip()
    if mode in (None, "manual") and raw:
        try:
            parsed = json.loads(raw)
        except Exception as e:
            return {"status": "error", "msg": f"Невалидный JSON: {e}"}
        # Та же извлекалка, что и на выдаче (тест=бой): принимает полный outbound
        # (берём streamSettings) либо голый streamSettings (ключ "network").
        ss = xray_api._inbound_stream_override(parsed)
        if not ss:
            return {"status": "error",
                    "msg": 'Ожидался outbound или streamSettings с ключом "network"'}
        raw = json.dumps(ss, ensure_ascii=False)   # нормализуем в голый streamSettings
    else:
        raw = None                                  # template/default/сброс → без своего JSON
    try:
        async with request.app.state.db.acquire() as conn:
            await inbound_overrides_store.set_client_stream(conn, int(sid), int(iid), raw, mode)
            await inbound_overrides_store.invalidate_subscription_caches(conn)
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/inbounds/port_hop")
async def api_inbounds_port_hop(request: Request):
    """8.2: сохранить/сбросить Port Hopping (mport + hop_interval) для hysteria
    inbound'а (server_id, inbound_id). Пустой диапазон → выключить."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    sid = data.get("server_id")
    iid = data.get("inbound_id")
    if sid is None or iid is None:
        return {"status": "error", "msg": "Нужны server_id и inbound_id"}
    try:
        phr, hop = _parse_port_hop(data.get("port_hop_range"), data.get("hop_interval"))
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    try:
        async with request.app.state.db.acquire() as conn:
            await inbound_overrides_store.set_port_hop(conn, int(sid), int(iid), phr, hop)
            await inbound_overrides_store.invalidate_subscription_caches(conn)
        return {"status": "ok", "port_hop_range": phr, "hop_interval": hop}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/inbounds/preview")
async def api_inbounds_preview(request: Request, email: str = ""):
    """Диагностика подписки: для клиента с этим email возвращает по каждому
    серверу raw-URL'ы от панели и финальные после применения override'ов,
    плюс какой inbound с каким remark сматчился и какой override применён.
    Использование: GET /admin/api/inbounds/preview?email=user12345_AB12"""
    import urllib.parse as _u
    import httpx as _httpx
    if not _is_authed(request):
        return _need_login_json()
    email = (email or "").strip()
    if not email:
        return {"status": "error", "msg": "Нужен query-параметр email"}
    async with request.app.state.db.acquire() as conn:
        servers = await server_store.list_servers(conn)
    active = [s for s in servers if s.get("is_active")]
    overrides = await inbound_overrides_store.get_map()
    results = []
    async with _httpx.AsyncClient(verify=False) as client:
        for server in active:
            base_url = xray_api._base_url(server)
            auth = await xray_api.get_auth_kwargs(client, server)
            if not auth:
                results.append({"server": server["name"], "error": "Нет авторизации"})
                continue
            try:
                inbounds = await xray_api._fetch_inbounds(client, base_url, auth, server["name"])
                client_obj, attached_ids, get_err = await xray_api._v32_get(
                    client, base_url, auth, email,
                )
                raw_links, links_err = await xray_api._v32_get_links(client, base_url, auth, email)
                patched = xray_api._apply_overrides_to_links(
                    raw_links, server, inbounds, overrides,
                )
                by_key = xray_api._index_inbounds(inbounds)
                items = []
                for raw, final in zip(raw_links, patched, strict=False):
                    try:
                        p = _u.urlparse(raw)
                        port, scheme = p.port, p.scheme.lower()
                    except Exception:
                        port, scheme = None, ""
                    # REG-051: с несколькими inbound'ами на (port, scheme)
                    # (VLESS+TCP+Reality и VLESS+gRPC на 443) дизамбигуация
                    # по URL'ному type=; тот же picker, что и в /sub.
                    candidates = by_key.get((port, scheme), []) if (port and scheme) else []
                    matched = xray_api._pick_inbound_by_url(candidates, p) if candidates else None
                    ov = (overrides.get((server.get("id"), matched.get("id")))
                          if matched else None)
                    items.append({
                        "raw_url": raw,
                        "patched_url": final,
                        "changed": raw != final,
                        "url_port": port,
                        "url_scheme": scheme,
                        "matched_inbound_id": matched.get("id") if matched else None,
                        "matched_remark": matched.get("remark") if matched else None,
                        "matched_protocol": matched.get("protocol") if matched else None,
                        "override": ov,
                    })
                # Показываем и inbound'ы у клиента (чтобы видеть к каким привязан)
                results.append({
                    "server": server["name"],
                    "client_exists": client_obj is not None,
                    "attached_inbound_ids": attached_ids,
                    "panel_get_error": get_err or None,
                    "panel_links_error": links_err or None,
                    "items": items,
                })
            except Exception as e:
                results.append({
                    "server": server["name"],
                    "error": f"{type(e).__name__}: {e}",
                })
    return {"status": "ok", "email": email, "results": results}

@router.get("/api/blacklisted_domains")
async def api_blacklisted_domains_list(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    from core import domain_blacklist

    async with request.app.state.db.acquire() as conn:
        items = await domain_blacklist.list_blacklisted_domains(conn)
    return {"status": "ok", "items": items}

@router.post("/api/blacklisted_domains")
async def api_blacklisted_domains_add(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    from core import domain_blacklist

    data = await request.json()
    domain = (data.get("domain") or "").strip().lower()
    reason = (data.get("reason") or "").strip()
    try:
        async with request.app.state.db.acquire() as conn:
            added = await domain_blacklist.add_blacklisted_domain(
                conn, domain, reason,
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "blacklist.add",
                target=f"domain={domain}",
                details={"reason": reason, "added": added},
            )
        return {"status": "ok",
                "added": added,
                "msg": ("Добавлено" if added else "Уже было в списке")}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/blacklisted_domains/delete")
async def api_blacklisted_domains_delete(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    from core import domain_blacklist

    data = await request.json()
    domain = (data.get("domain") or "").strip().lower()
    if not domain:
        return {"status": "error", "msg": "Нужно поле domain"}
    async with request.app.state.db.acquire() as conn:
        removed = await domain_blacklist.remove_blacklisted_domain(conn, domain)
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "blacklist.remove",
            target=f"domain={domain}",
            details={"removed": removed},
        )
    return {"status": "ok", "removed": removed}

@router.get("/api/email_domains_stats")
async def api_email_domains_stats(request: Request):
    """Аналитика: топ-N email-доменов среди зарегистрированных юзеров.
    Берётся ОРИГИНАЛЬНЫЙ email (не canonical) — для понимания реального
    провайдера. Учитываем активных (is_deleted=FALSE) и верифицированных."""
    if not _is_authed(request):
        return _need_login_json()
    try:
        limit = int(request.query_params.get("limit") or 50)
    except ValueError:
        limit = 50
    limit = max(1, min(500, limit))
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT LOWER(SPLIT_PART(email, '@', 2)) AS domain,
                      COUNT(*) AS total,
                      COUNT(*) FILTER (WHERE email_verified_at IS NOT NULL)
                          AS verified,
                      COUNT(*) FILTER (WHERE is_deleted = TRUE) AS deleted
                 FROM users
                WHERE email IS NOT NULL
                  AND email LIKE '%@%'
                GROUP BY domain
                ORDER BY total DESC
                LIMIT $1""",
            limit,
        )
    return {
        "status": "ok",
        "items": [
            {"domain": r["domain"], "total": int(r["total"]),
             "verified": int(r["verified"]), "deleted": int(r["deleted"])}
            for r in rows
        ],
    }

@router.get("/api/pools")
async def api_pools_list(request: Request):
    """Список пулов + количество серверов (для UI таблицы)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await server_store.list_pools(conn)
    return {"status": "ok", "items": items}

@router.get("/api/pool/{pool_id}")
async def api_pool_get(pool_id: int, request: Request):
    """Один пул + его server_ids — для чекбоксов в редакторе."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        pool = await server_store.get_pool_with_servers(conn, pool_id)
        if not pool:
            return {"status": "error", "msg": "Пул не найден"}
        # Пулы v2: подмешиваем тип пула + пер-пул overrides (для префилла редактора).
        # Fail-soft: если миграция пулов v2 ещё не накатана (колонок нет) —
        # просто отдаём базовый пул, редактор работает как раньше (kind='server').
        try:
            v2 = await conn.fetchrow(
                """SELECT pool_kind, routing_ref, balancer_strategy,
                          observatory_interval, observatory_interval_happ,
                          observatory_timeout,
                          policy_uplink_only, policy_downlink_only,
                          COALESCE(sort_order, 0) AS sort_order, inbound_protocol,
                          container_json, split_primary
                     FROM server_pools WHERE id=$1""",
                int(pool_id),
            )
            if v2:
                pool.update(dict(v2))
        except Exception as e:
            log.warning("pool v2 columns not present (миграция не накатана?): %s", e)
    return {"status": "ok", "pool": pool}

@router.post("/api/pool")
async def api_pool_save(request: Request):
    """Upsert пула. Body: {id?, name, description?, server_ids[]}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    name = (data.get("name") or "").strip()
    description = (data.get("description") or "").strip()
    server_ids = [int(x) for x in (data.get("server_ids") or [])]
    if not name:
        return {"status": "error", "msg": "Название пула обязательно"}
    try:
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                await server_store.update_pool(
                    conn, int(data["id"]),
                    name=name, description=description, server_ids=server_ids,
                )
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "pool.update", target=f"pool_id={data['id']}",
                    details={"name": name, "server_ids": server_ids},
                )
                # Состав пула изменился → липкий ресинк тарифов, ссылающихся
                # на пул (устройства с выпавшим членом пере-выберут least_loaded).
                _affected = await server_store.plans_using_pool(conn, int(data["id"]))
                await _enqueue_resync_plans(_affected)
                return {"status": "ok", "id": int(data["id"])}
            else:
                new_id = await server_store.create_pool(
                    conn, name=name, description=description, server_ids=server_ids,
                )
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "pool.add", target=f"pool_id={new_id}",
                    details={"name": name, "server_ids": server_ids},
                )
                return {"status": "ok", "id": new_id}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.delete("/api/pool/{pool_id}")
async def api_pool_delete(pool_id: int, request: Request):
    """Удалить пул. CASCADE снимает pool_servers и plan_pools."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        # Тарифы, использующие пул — ДО удаления (CASCADE снимет plan_pools).
        _affected = await server_store.plans_using_pool(conn, pool_id)
        await server_store.delete_pool(conn, pool_id)
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "pool.delete", target=f"pool_id={pool_id}",
        )
    await _enqueue_resync_plans(_affected)
    return {"status": "ok"}


# ─── Пулы v2 (M5): тип пула + пер-пул overrides + состав подключений ──────────
@router.post("/api/pool/v2")
async def api_pool_v2_save(request: Request):
    """Тип пула ('server'|'connection'|'lifeline') + пер-пул overrides.
    Body: {pool_id, pool_kind, routing_ref?, balancer_strategy?,
    observatory_interval?, observatory_interval_happ?, observatory_timeout?,
    policy_uplink_only?, policy_downlink_only?}. Санитизация —
    pool_overrides.normalize_pool_v2_input."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import pool_overrides
    data = await request.json()
    pool_id = data.get("pool_id")
    if not pool_id:
        return {"status": "error", "msg": "Не указан pool_id"}
    # container_json (оверрайд скелета): если прислан непустой — обязан быть JSON-объектом.
    # Явная ошибка владельцу (не молча в None, как делает normalize для прочих полей).
    _cj = data.get("container_json")
    if isinstance(_cj, str) and _cj.strip():
        try:
            _parsed = json.loads(_cj)
        except Exception as e:
            return {"status": "error", "msg": f"container_json: невалидный JSON: {e}"}
        if not isinstance(_parsed, dict):
            return {"status": "error", "msg": "container_json: ожидался объект {...}"}
    v = pool_overrides.normalize_pool_v2_input(data)
    try:
        async with request.app.state.db.acquire() as conn:
            await conn.execute(
                """UPDATE server_pools
                      SET pool_kind=$2, routing_ref=$3, balancer_strategy=$4,
                          observatory_interval=$5, observatory_interval_happ=$6,
                          policy_uplink_only=$7, policy_downlink_only=$8,
                          sort_order=$9, inbound_protocol=$10,
                          observatory_timeout=$11, container_json=$12,
                          split_primary=$13
                    WHERE id=$1""",
                int(pool_id), v["pool_kind"], v["routing_ref"],
                v["balancer_strategy"], v["observatory_interval"],
                v["observatory_interval_happ"], v["policy_uplink_only"],
                v["policy_downlink_only"], v["sort_order"], v["inbound_protocol"],
                v["observatory_timeout"], v["container_json"], v["split_primary"],
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "pool.v2.update", target=f"pool_id={pool_id}", details=v,
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.get("/api/pool/{pool_id}/connections")
async def api_pool_connections_list(pool_id: int, request: Request):
    """Список подключений пула (для connection/lifeline)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import pool_overrides
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT pc.id, pc.server_id, pc.conn_type, pc.conn_type2, pc.sort_order,
                      COALESCE(NULLIF(s.display_name,''), s.name) AS server_name
                 FROM pool_connections pc
                 JOIN servers s ON s.id = pc.server_id
                WHERE pc.pool_id=$1 ORDER BY pc.sort_order, pc.id""",
            int(pool_id),
        )
    return {"status": "ok", "items": [dict(r) for r in rows],
            "conn_types": list(pool_overrides.CONN_TYPES)}


@router.post("/api/pool/connection")
async def api_pool_connection_save(request: Request):
    """Добавить/обновить подключение пула. Body: {id?, pool_id, server_id,
    conn_type?, conn_type2?, sort_order?}. conn_type пустой = любое подключение сервера.
    conn_type2 — ВТОРАЯ сторона для ПАРНОГО (split) пула (TCP-сторона; conn_type =
    UDP-сторона); у обычных пулов пусто → NULL."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import pool_overrides
    data = await request.json()
    pool_id = data.get("pool_id")
    server_id = data.get("server_id")
    if not pool_id or not server_id:
        return {"status": "error", "msg": "Нужны pool_id и server_id"}
    conn_type = (data.get("conn_type") or "").strip().lower()
    if not pool_overrides.valid_conn_type(conn_type):
        return {"status": "error", "msg": f"Неизвестный тип подключения: {conn_type}"}
    conn_type2 = (data.get("conn_type2") or "").strip().lower()
    if not pool_overrides.valid_conn_type(conn_type2):
        return {"status": "error", "msg": f"Неизвестный тип подключения (TCP): {conn_type2}"}
    conn_type2 = conn_type2 or None     # пусто → NULL (обычный пул)
    sort_order = int(data.get("sort_order") or 0)
    try:
        async with request.app.state.db.acquire() as conn:
            if data.get("id"):
                await conn.execute(
                    """UPDATE pool_connections
                          SET server_id=$2, conn_type=$3, conn_type2=$4, sort_order=$5
                        WHERE id=$1""",
                    int(data["id"]), int(server_id), conn_type, conn_type2, sort_order,
                )
                _cid = int(data["id"])
            else:
                _cid = await conn.fetchval(
                    """INSERT INTO pool_connections (pool_id, server_id, conn_type, conn_type2, sort_order)
                       VALUES ($1,$2,$3,$4,$5) RETURNING id""",
                    int(pool_id), int(server_id), conn_type, conn_type2, sort_order,
                )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "pool.connection.save", target=f"pool_id={pool_id}",
                details={"server_id": server_id, "conn_type": conn_type,
                         "conn_type2": conn_type2},
            )
        return {"status": "ok", "id": _cid}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.delete("/api/pool/connection/{conn_id}")
async def api_pool_connection_delete(conn_id: int, request: Request):
    """Удалить подключение из пула."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        await conn.execute("DELETE FROM pool_connections WHERE id=$1", int(conn_id))
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "pool.connection.delete", target=f"conn_id={conn_id}",
        )
    return {"status": "ok"}

