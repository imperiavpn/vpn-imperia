"""Sprint 4.A: retry-mesh для per-server xray-операций.

Когда add_client / remove_client / update_uuid падает на конкретной панели
(сеть, рестарт xray, временный 502), вместо потери операции — кладём
её в xray_pending_ops. arq cron retry_xray_ops каждые 60s выгребает
ready-to-run (scheduled_at <= NOW()) и пробует снова.

Backoff: 1m, 3m, 10m, 30m, 1h, 3h, 6h, 6h, 6h, ... — растёт до 6 часов,
после MAX_ATTEMPTS помечаем dead=TRUE (dead-letter, ручной разбор админом).

Идемпотентность: операции xray_api.add_client_to_server / remove / update
сами по себе идемпотентны (add уже-существующего → OK, remove
отсутствующего → OK). Так что повторные попытки безопасны.
"""

import logging

log = logging.getLogger("xray_retry")


# Backoff: задержка до следующей попытки в секундах, по номеру attempts.
# attempts=0 — никогда не используется (свежая задача с scheduled_at=NOW()).
# attempts=1 — следующая через 15с, и т.д.
# Sprint 4.A.3 fix: оптимизировано под типичный сценарий «админ чинит
# сервер за 1-2 минуты»: первые 3 попытки в окне ≤1 мин — сервер
# успевает восстановиться, не нужно ждать длинный backoff.
_BACKOFF_SEC = [
    15,       # attempt 1: 15s
    30,       # attempt 2: 30s
    60,       # attempt 3: 1m
    180,      # attempt 4: 3m
    600,      # attempt 5: 10m
    1800,     # attempt 6: 30m
    10800,    # attempt 7+: 3h
]
MAX_ATTEMPTS = 20  # ~много раз с backoff'ом, после — dead-letter


def _next_delay(attempts: int) -> int:
    idx = min(attempts - 1, len(_BACKOFF_SEC) - 1)
    return _BACKOFF_SEC[max(idx, 0)]


def toggle_is_stale(op_type: str, desired_enabled: bool | None) -> bool:
    """ЧИСТАЯ (тест=бой): ПРОТУХЛА ли отложенная операция enable/disable.

    Операция может пролежать в очереди днями: нода была недоступна, попытки кончились
    → dead-letter, потом админ нажал «Revive». За это время клиент мог оплатить (или
    наоборот). Выполнить такой старый `disable` = выключить ОПЛАЧЕННУЮ подписку —
    ровно то, чего мы избегаем (клиент с активной подпиской всегда должен получать
    рабочий конфиг). Поэтому перед выполнением сверяем с БД:
      • desired_enabled is None — состояние неизвестно (нет устройства/колонок/ошибка)
        → НЕ протухла (ведём себя как раньше, молча ничего не ломаем);
      • желаемое совпадает с операцией → выполняем;
      • противоречит → протухла, операцию отбрасываем.
    add/remove/update_uuid сюда не относятся (их актуальность решает reconcile)."""
    if op_type not in ("enable", "disable"):
        return False
    if desired_enabled is None:
        return False
    return bool(desired_enabled) != (op_type == "enable")


async def _desired_enabled_for_email(conn, email: str) -> bool | None:
    """Должен ли клиент РАБОТАТЬ на ноде прямо сейчас (по БД). None — не знаем
    (устройства нет / нет колонок / ошибка) → вызывающий не меняет поведение.
    Решение — та же чистая `xray_reconcile.desired_enabled`, что у reconcile."""
    if conn is None or not email:
        return None
    base = email.rsplit("(old)", 1)[0]
    try:
        row = await conn.fetchrow(
            """SELECT COALESCE(d.is_paused, FALSE)            AS is_paused,
                      COALESCE(u.subscription_stopped, FALSE) AS subscription_stopped,
                      COALESCE(u.is_frozen, FALSE)            AS is_frozen
                 FROM devices d
                 JOIN users u ON u.user_id = d.user_id
                WHERE d.panel_email = $1
                  AND COALESCE(u.is_deleted, FALSE) = FALSE
                LIMIT 1""",
            base,
        )
    except Exception as e:                                   # noqa: BLE001 — не знаем → не мешаем
        log.warning("xray_retry: не смог прочитать состояние %s (%s)", email, e)
        return None
    if row is None:
        return None
    from panel.xray_reconcile import desired_enabled
    return desired_enabled(is_paused=row["is_paused"],
                           subscription_stopped=row["subscription_stopped"],
                           is_frozen=row["is_frozen"])


async def enqueue_op(conn, op_type: str, server_id: int, email: str,
                     *, client_uuid: str | None = None,
                     old_uuid: str | None = None,
                     tariff: str | None = None,
                     error: str | None = None) -> int | None:
    """Поставить операцию в очередь повторов. Возвращает id или None при
    ошибке. fail-soft — никогда не должно ронять основную операцию."""
    try:
        row_id = await conn.fetchval(
            """INSERT INTO xray_pending_ops
                  (op_type, server_id, email, client_uuid, old_uuid, tariff, last_error)
               VALUES ($1, $2, $3, $4, $5, $6, $7)
               RETURNING id""",
            op_type, server_id, email, client_uuid, old_uuid, tariff,
            (error or "")[:2000] or None,
        )
        log.info("enqueued xray op id=%s type=%s server=%s email=%s",
                 row_id, op_type, server_id, email)
        return row_id
    except Exception as e:
        log.warning("enqueue_op fail (%s/%s): %s", op_type, email, e)
        return None


async def drain(conn, batch_size: int = 50) -> dict:
    """Выгрести готовые pending-операции (scheduled_at <= NOW()) и попробовать
    выполнить. Возвращает счётчики {processed, succeeded, retried, dead}.

    Использует FOR UPDATE SKIP LOCKED — два worker'а не возьмут одну и ту же
    задачу. Failure на одной не ронит батч (каждая в своём try).
    """
    # Импорт внутри функции — избегаем circular import (xray_api сам тянет
    # server_store, мы тянем оба).
    from panel import xray_api


    stats = {"processed": 0, "succeeded": 0, "retried": 0, "dead": 0}
    rows = await conn.fetch(
        """SELECT id, op_type, server_id, email, client_uuid, old_uuid,
                  tariff, attempts
           FROM xray_pending_ops
           WHERE dead = FALSE AND scheduled_at <= NOW()
           ORDER BY scheduled_at
           LIMIT $1
           FOR UPDATE SKIP LOCKED""",
        int(batch_size),
    )
    if not rows:
        return stats

    for r in rows:
        stats["processed"] += 1
        sid = r["server_id"]
        # Sprint 4.A: сбрасываем cache режима/версии перед attempt'ом.
        # Если предыдущая попытка успела закэшировать что-то «лживое» (была
        # на старой версии xray_api, до fix'а с no-cache-on-exception), эта
        # строка чистит. Дешёво (dict.pop), безопасно.
        try:
            xray_api.reset_mode_cache(sid)
        except Exception:
            pass
        try:
            # Возвращаем список упавших server_id. Пусто = успех.
            failed_ids = await _execute_op(xray_api, dict(r), conn)
            if sid not in (failed_ids or []):
                # Этот сервер прошёл успешно (или его уже нет в active list).
                await conn.execute("DELETE FROM xray_pending_ops WHERE id = $1", r["id"])
                stats["succeeded"] += 1
                log.info("xray_retry: id=%s op=%s server=%s OK (attempts=%s)",
                         r["id"], r["op_type"], sid, r["attempts"] + 1)
                # Sprint 4.A: инвалидируем /sub-кеш + сбрасываем
                # links_updated_at, чтобы следующий /sub перегенерил vless
                # с участием успешно-добавленного сервера. Иначе sihaweb
                # отдал бы cached links_text из devices.key_string (TTL 1h).
                try:
                    new_device_id = r["client_uuid"]
                    if new_device_id and r["op_type"] in ("add", "update_uuid"):
                        from stores import sub_cache

                        await sub_cache.invalidate_device(str(new_device_id))
                        await conn.execute(
                            "UPDATE devices SET links_updated_at = NULL WHERE id = $1",
                            str(new_device_id),
                        )
                except Exception as e:
                    log.warning("sub-invalidate fail: %s", e)
                continue
            raise RuntimeError(f"server still in failed_ids: {failed_ids}")
        except Exception as e:
            new_attempts = r["attempts"] + 1
            err = f"{type(e).__name__}: {e}"[:2000]
            if new_attempts >= MAX_ATTEMPTS:
                await conn.execute(
                    """UPDATE xray_pending_ops
                       SET attempts = $1, last_error = $2, dead = TRUE
                       WHERE id = $3""",
                    new_attempts, err, r["id"],
                )
                stats["dead"] += 1
                log.error("xray_retry: id=%s op=%s server=%s DEAD-LETTER after %s attempts: %s",
                          r["id"], r["op_type"], sid, new_attempts, err)
            else:
                delay = _next_delay(new_attempts)
                await conn.execute(
                    """UPDATE xray_pending_ops
                       SET attempts = $1, last_error = $2,
                           scheduled_at = NOW() + ($3 || ' seconds')::interval
                       WHERE id = $4""",
                    new_attempts, err, str(delay), r["id"],
                )
                stats["retried"] += 1
                log.warning("xray_retry: id=%s op=%s server=%s retry %s in %ss: %s",
                            r["id"], r["op_type"], sid, new_attempts, delay, err)
    return stats


async def _execute_op(xray_api, row: dict, conn=None) -> list[int]:
    """Повторно выполнить одну отложенную операцию через `*_to_all_servers`
    с фильтром по server_id. Возвращает list упавших server_id (пусто = OK).
    Сами xray-функции идемпотентны: add на существующего ничего не сломает,
    remove отсутствующего — silent OK, update на свежесозданного — recreate.

    П.11: op_types 'disable' / 'enable' — авто-suspend для юзеров с нулевым
    балансом. Работают через per-email fallback toggle_client_enable (bulk
    делается основным путём в users_store.stop_subscription_xray_disable /
    maybe_resume_subscription, в retry попадает только если тот bulk упал)."""
    op = row["op_type"]
    email = row["email"]
    sid = row["server_id"]
    filt = {sid}
    # Обход: если ретраим add/update на ORIGIN-ноду — привязать клиента только к
    # нужным exit-входам (авто-дубли + СВОБОДА), не ко всем. Читаем закрепление
    # устройства из БД (client_uuid=device_id). Fail-soft: нет conn / ошибка →
    # None → фильтр не применяется (как раньше); первый /sub всё равно досинкает.
    bypass_exits = None
    if op in ("add", "update_uuid") and conn is not None and row.get("client_uuid"):
        try:
            from stores import server_store
            origin_ids = await server_store.origin_server_ids(conn)
            aid = await conn.fetchval(
                "SELECT assigned_server_ids FROM devices WHERE id = $1",
                str(row["client_uuid"]))
            bypass_exits = {int(x) for x in (aid or [])} - set(origin_ids)
        except Exception as e:
            log.warning("xray_retry: bypass_exits lookup fail: %s", e)
            bypass_exits = None
    if op == "add":
        _, failed = await xray_api.add_client_to_all_servers(
            row["client_uuid"], email,
            tariff=row.get("tariff") or "Standard",
            servers_filter=filt,
            bypass_assigned_exits=bypass_exits,
        )
    elif op == "remove":
        failed = await xray_api.remove_client_by_email(email, servers_filter=filt)
    elif op == "update_uuid":
        # Sprint 4.A.3: возвращает (links, failed_ids) — нам нужен только второй.
        _, failed = await xray_api.update_client_uuid_on_all_servers(
            row["old_uuid"], row["client_uuid"], email,
            tariff=row.get("tariff") or "Standard",
            servers_filter=filt,
            bypass_assigned_exits=bypass_exits,
        )
    elif op in ("disable", "enable"):
        # Свежесть: операция могла пролежать в очереди днями (нода лежала / dead-letter
        # + «Revive»). Старый `disable` выключил бы уже оплаченную подписку — сверяем с
        # БД и молча отбрасываем противоречащую операцию (см. toggle_is_stale).
        if toggle_is_stale(op, await _desired_enabled_for_email(conn, email)):
            log.info("xray_retry: операция %s для %s протухла (БД говорит иначе) — отбрасываю",
                     op, email)
            return []
        # Fallback путь: bulk-endpoint упал → повторяем per-email.
        from stores import server_store

        servers = await server_store.get_active_servers()
        target = next((s for s in servers if s["id"] == sid), None)
        if target is None:
            # Сервер выкинули из active — считаем operation успешным (клиент
            # там точно не консумит трафик).
            return []
        ok, _err = await xray_api.toggle_client_enable(
            target, email, enable=(op == "enable"),
        )
        if not ok:
            # Реальную причину (ответ панели / сеть / auth) поднимаем наверх: иначе в
            # `last_error` оседал только обёрточный «server still in failed_ids: [N]»,
            # и по застрявшей операции было непонятно, ЧТО чинить (боевой кейс ноя-2026:
            # три disable висели с 16 ноября без единого намёка на причину).
            raise RuntimeError(f"{op} {email} на {target.get('name') or sid}: {_err}")
        failed = []
    else:
        raise ValueError(f"unknown op_type: {op}")
    return list(failed or [])


async def get_stats(conn) -> dict:
    """Для метрик / админ-UI. Подсчёт open vs dead."""
    row = await conn.fetchrow(
        """SELECT
              COUNT(*) FILTER (WHERE NOT dead AND scheduled_at <= NOW()) AS ready,
              COUNT(*) FILTER (WHERE NOT dead AND scheduled_at >  NOW()) AS scheduled,
              COUNT(*) FILTER (WHERE dead)                                AS dead
           FROM xray_pending_ops"""
    )
    return {"ready": int(row["ready"] or 0),
            "scheduled": int(row["scheduled"] or 0),
            "dead": int(row["dead"] or 0)}


async def get_recent(conn, limit: int = 100, include_dead: bool = True) -> list[dict]:
    """Последние N задач для админ-UI."""
    where = "" if include_dead else "WHERE NOT dead"
    rows = await conn.fetch(
        f"""SELECT id, op_type, server_id, email, attempts, last_error,
                   scheduled_at, created_at, dead
            FROM xray_pending_ops
            {where}
            ORDER BY created_at DESC
            LIMIT $1""",
        min(int(limit), 1000),
    )
    return [
        {
            "id": r["id"], "op_type": r["op_type"], "server_id": r["server_id"],
            "email": r["email"], "attempts": r["attempts"],
            "last_error": r["last_error"],
            "scheduled_at": r["scheduled_at"].isoformat() if r["scheduled_at"] else None,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            "dead": r["dead"],
        }
        for r in rows
    ]


async def deliver_slots(pool,adapter,node,jobs):
    """Read desired state in a batch and commit only completions with a current ticket."""
    import json
    from core import crypto
    from stores.slots import eligible
    from panel.slot_adapter import Change
    if not jobs:
        return {},set()
    ids,tickets=zip(*jobs)
    rows=await pool.fetch("""
       SELECT n.slot_id,n.ticket,z.subscription_id,z.panel_email,z.generation,z.sealed,b.slot_ip_limit,y.revision,
         least(p.ends_at,z.rotated_at+make_interval(hours=>b.slot_force_hours)) expiry,
         (z.revoked_at IS NOT NULL OR NOT coalesce(x.id=ANY(d.assigned_server_ids),false) OR coalesce(u.is_deleted,false) OR u.is_chargeback_banned) retired,
         (EXISTS(SELECT FROM slot_rights rights WHERE rights.id=z.id AND rights.access='FULL')
          AND z.revoked_at IS NULL AND x.is_active AND x.id=ANY(d.assigned_server_ids)
          AND s.sync_state IN ('ready','partial','pending') AND NOT coalesce(d.is_paused,false)
          AND NOT u.is_chargeback_banned AND NOT u.is_frozen AND NOT u.subscription_stopped
          AND NOT coalesce(u.is_deleted,false) AND p.starts_at<=now() AND p.ends_at>now()
          AND z.rotated_at+make_interval(hours=>b.slot_force_hours)>now()) wanted,
         (SELECT jsonb_object_agg(t.inbound_id,jsonb_build_array(t.title,t.outbound)) FROM node_outbound_templates t
           WHERE t.server_id=n.server_id) templates,
         d.assigned_server_ids,(SELECT array_agg(pc.conn_type) FROM pool_connections pc JOIN subscription_period_pools pp ON pp.pool_id=pc.pool_id JOIN server_pools sp ON sp.id=pc.pool_id WHERE pp.period_id=s.active_period_id AND pc.server_id=n.server_id AND sp.pool_kind IN ('connection','split')) types
       FROM subscription_slot_nodes n JOIN subscription_slots z ON z.id=n.slot_id
       JOIN subscriptions s ON z.subscription_id=s.id JOIN subscription_periods p ON s.active_period_id=p.id
       JOIN devices d ON s.device_id=d.id JOIN users u ON u.user_id=d.user_id
       JOIN servers x ON n.server_id=x.id JOIN subscription_node_sync y ON y.server_id=x.id
       JOIN billing_settings b ON b.id=1 JOIN unnest($2::bigint[],$3::bigint[]) job(id,ticket) ON job.id=n.slot_id AND job.ticket=n.ticket
       WHERE n.server_id=$1 ORDER BY n.slot_id

    """,node,list(ids),list(tickets))
    errors={}
    ready={}
    for row in rows:
        try:
            targets=[(int(i),v) for i,(title,v) in json.loads(row["templates"] or "{}").items()
                     if eligible(title,v,row["assigned_server_ids"],row["types"])]
            if row["wanted"] and row["revision"]==0:
                errors[row["slot_id"]]="waiting_for_template"
                continue
            action="upsert" if row["wanted"] and targets else (
                "delete" if row["retired"] or not targets else "disable")
            keys=json.loads(crypto.decrypt(row["sealed"])) if action=="upsert" else {}
            change=Change(row["panel_email"],keys,targets,row["slot_ip_limit"],
                          int(row["expiry"].timestamp()*1000),action,row["subscription_id"])
            ready[change.email]=(change,row)
        except Exception as exc:
            errors[row["slot_id"]]=type(exc).__name__
    if not ready:
        return errors,set()
    result=await adapter.apply_batch([item[0] for item in ready.values()])
    updates=[]
    for email,(change,row) in ready.items():
        if email in result:
            errors[row["slot_id"]]=result[email]
            continue
        updates.append((row["slot_id"],row["ticket"],row["generation"],change.action=="upsert",
                        row["revision"],change.action=="delete"))
    if not updates:
        return errors,set()
    done=await pool.fetch("""
        UPDATE subscription_slot_nodes n SET generation=v.generation,active=v.active,
            template_revision=v.rev,due_at=NULL,attempts=0,error=NULL,synced_at=now(),
            up_last=CASE WHEN v.removed THEN 0 ELSE n.up_last END,
            down_last=CASE WHEN v.removed THEN 0 ELSE n.down_last END
        FROM unnest($2::bigint[],$3::bigint[],$4::bigint[],$5::boolean[],$6::bigint[],$7::boolean[])
          v(slot,ticket,generation,active,rev,removed)
        WHERE n.server_id=$1 AND n.slot_id=v.slot AND n.ticket=v.ticket RETURNING n.slot_id
    """,node,*map(list,zip(*updates)))
    return errors,{r[0] for r in done}


async def deliver_slot(pool,adapter,node,slot,ticket):
    errors,done=await deliver_slots(pool,adapter,node,[(slot,ticket)])
    if errors:
        raise RuntimeError("slot delivery failed")
    return slot in done
