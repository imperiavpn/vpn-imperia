"""admin/users.py — роуты группы «users».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from api.admin._common import (
    Decimal,
    _LOGIN_RE,
    _admin_pwd_hash,
    _is_authed,
    _need_login_json,
    audit_log,
    auth,
    config,
    csv,
    db,
    error_log,
    io,
    log,
    logging,
    metrics,
    secrets,
    security_utils,
    sub_cache,
    time,
    users_store,
    xray_api,
    xray_retry,
)
from core import redis_store, security_headers

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/users")
async def api_users(request: Request, search: str = "", status: str = "all",
                    sort: str = "topup_total", order: str = "desc",
                    page: int = 1, page_size: int = 25):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        data = await users_store.get_users(conn, search=search, status=status,
                                           sort=sort, order=order,
                                           page=page, page_size=page_size)
    return {"status": "ok", **data}

@router.post("/api/users/refresh_stats")
async def api_users_refresh_stats(request: Request):
    """Sprint 3.D: ручной REFRESH materialized view user_topup_stats.
    Обычно обновляется крон-задачей раз в час; этот эндпоинт даёт админу
    возможность обновить мгновенно (после крупного платежа, для теста и т.п.).
    CONCURRENTLY не блокирует чтения — безопасно дёргать в любой момент."""
    if not _is_authed(request):
        return _need_login_json()
    started = time.monotonic()
    try:
        async with request.app.state.db.acquire() as conn:
            await conn.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY user_topup_stats")
        elapsed = time.monotonic() - started
        return {"status": "ok", "elapsed_s": round(elapsed, 2),
                "msg": f"Статистика пересчитана за {elapsed:.2f}с"}
    except Exception as e:
        return {"status": "error", "msg": f"{type(e).__name__}: {e}"}


@router.post("/api/users/{uid}/impersonate")
async def api_user_impersonate(uid: int, request: Request):
    """Вход в ЛК юзера «глазами юзера» (имперсонизация) — для просмотра и действий
    от его имени. ЗАЩИТА: гейт `ADMIN_IMPERSONATE_ENABLED` + ПАРОЛЬ админа (bcrypt)
    + ОДНОРАЗОВЫЙ Redis-токен `imp:<tok>` (TTL 300с, потребляется GETDEL на
    cabinet-роуте `/impersonate/{tok}`) + АУДИТ. Возвращает URL, который админка
    открывает в iframe-модалке / новой вкладке (ЛК ставит сессию юзера)."""
    if not _is_authed(request):
        return _need_login_json()
    if not config.ADMIN_IMPERSONATE_ENABLED:
        return {"status": "error",
                "msg": "Имперсонизация выключена (ADMIN_IMPERSONATE_ENABLED=false)."}
    try:
        body = await request.json()
    except Exception:                                   # noqa: BLE001
        body = {}
    password = str((body or {}).get("password") or "")

    async def _audit(ok: bool, reason: str = ""):
        try:
            async with request.app.state.db.acquire() as conn:
                await audit_log.log_action(
                    conn, audit_log.admin_who(request), "user.impersonate",
                    target=f"user_id={uid}", details={"ok": ok, "reason": reason})
        except Exception as e:                          # noqa: BLE001
            log.warning("impersonate audit failed: %s", e)

    if not await security_utils.admin_password_check_async(password, _admin_pwd_hash):
        await _audit(False, "bad_password")
        return {"status": "error", "msg": "Неверный пароль."}
    async with request.app.state.db.acquire() as conn:
        generation = await conn.fetchval(
            "SELECT auth_generation FROM users WHERE user_id = $1 "
            "AND COALESCE(is_deleted, FALSE) = FALSE",
            int(uid),
        )
    if generation is None:
        await _audit(False, "no_user")
        return {"status": "error", "msg": "Пользователь не найден."}
    # Пустит ли CSP ЛК iframe с адреса админки (frame-ancestors 'self' + ADMIN_IMPERSONATE_
    # FRAME_ORIGIN). Нет → iframe не создаём (он впустую сжёг бы одноразовый токен), админка
    # показывает, что вписать в .env, и даёт рабочую «новую вкладку».
    admin_origin = _request_origin(request)
    frameable = security_headers.origin_can_frame_cabinet(
        admin_origin, cabinet_base_url=config.CABINET_BASE_URL,
        admin_frame_origin=config.ADMIN_IMPERSONATE_FRAME_ORIGIN)
    # iframe и «новая вкладка» — РАЗНЫЕ одноразовые токены (iframe потребляет свой при загрузке)
    tokens = [f"{generation}."+secrets.token_urlsafe(32) for _ in range(2 if frameable else 1)]
    try:
        for tok in tokens:
            await redis_store.setex(f"imp:{tok}", str(int(uid)), 300)   # одноразовый, 5 мин
    except Exception as e:                              # noqa: BLE001
        log.warning("impersonate token setex failed: %s", e)
        await _audit(False, "redis")
        return {"status": "error", "msg": "Ошибка выдачи токена (Redis)."}
    await _audit(True)
    base = config.CABINET_BASE_URL.rstrip('/')
    resp = {"status": "ok", "url": f"{base}/impersonate/{tokens[0]}",
            "frameable": frameable, "admin_origin": admin_origin}
    if frameable:
        resp["url_tab"] = f"{base}/impersonate/{tokens[1]}"
    return resp


def _request_origin(request: Request) -> str:
    """Origin страницы админки: заголовок Origin (браузер шлёт его на POST), иначе
    X-Forwarded-Proto/Host (за nginx) или Host."""
    o = (request.headers.get("origin") or "").strip()
    if o and o.lower() != "null":
        return security_headers.normalize_origin(o)
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    return security_headers.normalize_origin(f"{proto}://{host}") if host else ""

@router.get("/api/users/export")
async def api_users_export(request: Request, search: str = "", status: str = "all",
                           sort: str = "topup_total", order: str = "desc"):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        rows = await users_store.export_users(conn, search=search, status=status,
                                              sort=sort, order=order)
    buf = io.StringIO()
    buf.write("\ufeff")  # BOM, чтобы Excel корректно открыл UTF-8
    w = csv.writer(buf, delimiter=";")
    w.writerow(["user_id", "username", "email", "login", "phone",
                "balance_main", "balance_bonus", "balance_total",
                "topup_total", "topup_count", "topup_streak",
                "device_count", "devices_deleted", "traffic_bytes", "created"])
    for u in rows:
        w.writerow([
            u["user_id"], u.get("username") or "",
            u.get("email") or "", u.get("login") or "", u.get("phone") or "",
            f"{u['balance_main']:.2f}", f"{u['balance_bonus']:.2f}",
            f"{u['balance']:.2f}", f"{u['topup_total']:.2f}", u["topup_count"],
            u["topup_streak"], u["device_count"],
            u.get("devices_deleted_count") or 0,
            u.get("traffic_bytes") or 0,
            u["created"],
        ])
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=siha_users.csv"})

@router.get("/api/user/{user_id}")
async def api_user_detail(request: Request, user_id: int):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        data = await users_store.get_user_detail(conn, user_id)
        if data:
            user_id=data["user"]["user_id"]
            from stores.account_merge import history
            data["merges"] = await history(conn,user_id)
            from stores import slots
            data["slot_subscriptions"] = await slots.overview(conn,user_id)
    if not data:
        return {"status": "error", "msg": "Пользователь не найден"}
    return {"status": "ok", **data}


@router.get("/api/device/{device_id}/sub_preview")
async def api_device_sub_preview(request: Request, device_id: str):
    """Диагностика: что РЕАЛЬНО отдаётся клиенту по этому устройству/тарифу.
      • active — точные последние отданные байты из кэша /sub (read-only);
      • paused / insufficient — lifeline (если JSON + флаг + пул) иначе stub, считается
        на лету БОЕВЫМИ функциями (`_lifeline_sub`/`_sub_stub_lines`), БЕЗ провижна и
        побочек.
    Помогает глазами проверить выдачу по тарифу и работу lifeline."""
    if not _is_authed(request):
        return _need_login_json()
    import base64 as _b64
    import json as _json

    from api.web import _lifeline_diag, _lifeline_sub, _sub_stub_lines  # lazy — цикл. импорт
    from stores import device_service

    async with request.app.state.db.acquire() as conn:
        dev = await conn.fetchrow(
            """SELECT d.id, d.short_id, d.device_short, d.name, d.os,
                      COALESCE(d.is_paused, FALSE) AS is_paused,
                      COALESCE(p.sub_format, 'plain') AS sub_format,
                      p.name AS plan_name,
                      COALESCE(u.subscription_stopped, FALSE) AS stopped
                 FROM devices d
                 JOIN users u ON u.user_id = d.user_id
                 LEFT JOIN plans p ON p.id = d.plan_id
                WHERE d.id = $1""",
            device_id,
        )
    if not dev:
        return {"status": "error", "msg": "Устройство не найдено"}

    def _decode(body: str, fmt: str) -> str:
        if fmt == "json":
            try:
                return _json.dumps(_json.loads(body), ensure_ascii=False, indent=2)
            except Exception:
                return body
        try:
            return _b64.b64decode(body).decode("utf-8", "replace")
        except Exception:
            return body

    # 1) active — точные последние отданные байты из кэша /sub (read-only, без побочек).
    cached = await sub_cache.get_cached_response(device_id)
    if cached and cached.get("body"):
        fmt = cached.get("fmt") or "plain"
        active = {"available": True, "fmt": fmt, "text": _decode(cached["body"], fmt),
                  "announce": cached.get("announce")}
    else:
        active = {"available": False,
                  "note": ("Нет в кэше /sub (TTL истёк, клиент давно не обновлял, либо "
                           "устройство сейчас на паузе/стопе). Обнови подписку в клиенте "
                           "и открой превью снова.")}

    dev_dict = dict(dev)
    # Диагностика lifeline один раз (device-level): почему paused/stopped падает на
    # stub. Показываем в stub-панелях — сразу видно, какой шаг не прошёл.
    try:
        ll_diag = await _lifeline_diag(dev_dict)
    except Exception as e:
        ll_diag = f"диагностика упала: {type(e).__name__}: {e}"

    async def _state_preview(notices, stub):
        try:
            ll = await _lifeline_sub(dev_dict, request, notice_remarks=notices)
        except Exception as e:
            ll = None
            log.warning("sub_preview lifeline fail %s: %s", device_id, e)
        if ll is not None:
            return {"kind": "lifeline", "fmt": "json", "text": _decode(ll[1], "json")}
        return {"kind": "stub", "fmt": "plain",
                "text": "\n".join(_sub_stub_lines(stub)), "diag": ll_diag}

    paused = await _state_preview(
        ["⏸ Пополните баланс", "⏸ Устройство на паузе"],
        ["⏸ Устройство на паузе", "⏸ Пополните баланс"])
    insufficient = await _state_preview(
        ["❌ Пополните баланс", "❌ Подписка остановлена"],
        ["❌ Недостаточно средств", "❌ Пополните баланс", "❌ Подписка остановлена"])

    state = "stopped" if dev["stopped"] else ("paused" if dev["is_paused"] else "active")
    # Нешифрованная ссылка подписки для диагностики (клиенту отдаётся crypt-обёртка
    # через app_links, тут — канонический URL из того же билдера, что идёт в /sub).
    try:
        sub_url = await device_service._sub_url(device_id)
    except Exception as e:
        log.warning("sub_preview sub_url fail %s: %s", device_id, e)
        sub_url = None
    return {"status": "ok",
            "device": {"id": dev["id"],
                       "name": dev["name"] or dev["device_short"] or dev["short_id"],
                       "os": dev["os"], "state": state,
                       "plan_name": dev["plan_name"], "sub_format": dev["sub_format"],
                       "sub_url": sub_url},
            "active": active, "paused": paused, "insufficient": insufficient}

@router.get("/api/user/{user_id}/history")
async def api_user_history(request: Request, user_id: int,
                           offset: int = 0, limit: int = 100):
    """Пагинация истории транзакций юзера для модалки в админке.

    Первые 100 приезжают в `/admin/api/user/{uid}` (get_user_detail),
    дальше JS дозагружает пачками при скролле. См.
    `users_store.get_user_history_page`.
    """
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        user_id=await users_store.canonical_user_id(conn,user_id)
        data = await users_store.get_user_history_page(
            conn, user_id, offset=offset, limit=limit,
        )
    return {"status": "ok", **data}

@router.get("/api/user/{user_id}/traffic_drilldown")
async def api_user_traffic_drilldown(request: Request, user_id: int):
    """П.10 v3: иерархия трафика юзера — devices → servers (без inbound).

    Два уровня для accordion'а в модалке юзера. Per-inbound данных нет
    (3x-ui `clients/list` отдаёт один consolidated traffic per client).

      • devices[]:  per-device sum трафика.
      • servers[]:  внутри каждого device — per-server sum.
    """
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        user_id=await users_store.canonical_user_id(conn,user_id)
        devices = await conn.fetch(
            f"""SELECT id AS device_id, name, os, device_short,
                      created_at AS created
                 FROM devices
                WHERE user_id = $1
                ORDER BY created_at""",
            int(user_id),
        )
        if not devices:
            return {"status": "ok", "devices": [], "total_bytes": 0}
        device_ids = [d["device_id"] for d in devices]

        dev_totals = await conn.fetch(
            """SELECT device_id,
                      COALESCE(SUM(delta_up_bytes + delta_down_bytes), 0)::bigint AS total
                 FROM device_traffic_snapshots
                WHERE device_id = ANY($1::text[])
                GROUP BY device_id""",
            device_ids,
        )
        dev_total_map = {r["device_id"]: int(r["total"]) for r in dev_totals}

        server_rows = await conn.fetch(
            """SELECT s.device_id, s.server_id, srv.name AS server_name,
                      COALESCE(SUM(s.delta_up_bytes + s.delta_down_bytes), 0)::bigint AS total
                 FROM device_traffic_snapshots s
            LEFT JOIN servers srv ON srv.id = s.server_id
                WHERE s.device_id = ANY($1::text[])
                GROUP BY s.device_id, s.server_id, srv.name
                ORDER BY total DESC""",
            device_ids,
        )
        dev_servers: dict = {}
        for r in server_rows:
            dev_servers.setdefault(r["device_id"], []).append({
                "server_id":   int(r["server_id"]),
                "server_name": r["server_name"] or f"#{r['server_id']}",
                "total_bytes": int(r["total"]),
            })

    result_devices = []
    grand_total = 0
    for d in devices:
        dev_id = d["device_id"]
        dtotal = dev_total_map.get(dev_id, 0)
        grand_total += dtotal
        result_devices.append({
            "device_id":   dev_id,
            "name":        d["name"] or "",
            "os":          d["os"] or "",
            "device_short": d["device_short"] or "",
            "created":     d["created"],
            "total_bytes": dtotal,
            "servers":     dev_servers.get(dev_id, []),
        })
    return {"status": "ok",
            "total_bytes": grand_total,
            "devices": result_devices}

@router.post("/api/auth/reset_email_ratelimit")
async def api_auth_reset_email_ratelimit(request: Request):
    """Сбросить rate-limit на запросы email-кода. Принимает email или user_id."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    email = (data.get("email") or "").strip().lower()
    user_id = data.get("user_id")
    if not email and not user_id:
        return {"status": "error", "msg": "Укажите email или user_id"}
    try:
        async with request.app.state.db.acquire() as conn:
            if email:
                result = await conn.execute(
                    "UPDATE users SET email_code_requests_count = 0, "
                    "email_code_requested_at = NULL "
                    "WHERE LOWER(email) = LOWER($1)",
                    email,
                )
            else:
                result = await conn.execute(
                    "UPDATE users SET email_code_requests_count = 0, "
                    "email_code_requested_at = NULL "
                    "WHERE user_id = $1",
                    int(user_id),
                )
        affected = int(result.split()[-1]) if result.startswith("UPDATE") else 0
        return {"status": "ok",
                "msg": f"Сброшено для {affected} юзера(ов)" if affected else
                       "Юзер с таким email/id не найден"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/user/topup")
async def api_user_topup(request: Request):
    """REG-045: РУЧНОЕ ПОПОЛНЕНИЕ через админку — с триггерами рефералки.
    В отличие от /api/user/balance (admin-корректировка, SET значения),
    этот endpoint имитирует confirmed Platega-платёж: INSERT в payments
    (provider='admin', status='confirmed'), add_balance в balance_main,
    apply_topup_referral_rewards (CPA first_topup / RevShare / activation
    при PROMO=False).

    Payload: {user_id: int, amount: float, note: str = ""}.
      amount > 0, попадает в balance_main как реальные деньги (учитывается
      в cumulative для CPA-порога). Если у юзера есть invited_by и
      PROMO_MODE=False — инвайтер получит CPA и/или RevShare ровно как
      при Platega-пополнении.

    Используется когда админ принимает оплату напрямую (наличные,
    переводом и т.п.) и закидывает её на баланс юзера руками.
    """
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        return {"status": "error", "msg": "amount должен быть числом"}
    note = (data.get("note") or "").strip()[:200]
    if not uid or amount <= 0:
        return {"status": "error", "msg": "Нужны user_id и amount > 0"}

    payment_ref = f"admin-{secrets.token_hex(8)}"
    try:
        async with request.app.state.db.acquire() as conn:
            # Берём lock на юзера (+ инвайтера если есть) — защита от race
            # с параллельным Platega webhook'ом на этого же юзера.
            inviter = await conn.fetchval(
                "SELECT invited_by FROM users WHERE user_id = $1", int(uid),
            )
            async with conn.transaction():
                if inviter:
                    await db.lock_two_users(conn, int(uid), int(inviter))
                else:
                    await db.lock_user(conn, int(uid))

                # 1. INSERT payments — нужен для cumulative-расчёта CPA-порога.
                description = note or "Ручное пополнение"
                await conn.execute(
                    """INSERT INTO payments
                          (user_id, provider, provider_payment_id, amount,
                           currency, status, completed_at, meta)
                       VALUES ($1, 'admin', $2, $3, 'RUB', 'confirmed',
                               NOW(), $4::jsonb)""",
                    int(uid), payment_ref,
                    Decimal(str(round(amount, 2))),
                    f'{{"admin_who": "{audit_log.admin_who(request)}", '
                    f'"note": "{note.replace(chr(34), chr(39))}"}}',
                )
                # 2. Начисляем на balance_main + transactions запись.
                await users_store.add_balance(
                    conn, int(uid), amount,
                    "Пополнение баланса (админ)",
                    description,
                    is_bonus=False,
                )
                metrics.payments_total.labels(provider="admin", status="confirmed").inc()
                metrics.payments_amount_total.labels(provider="admin").inc(amount)

                # 3. Рефералка — тот же helper что и в payments.py.
                ref_result = await users_store.apply_topup_referral_rewards(
                    conn,
                    referral_user_id=int(uid),
                    amount=amount,
                    payment_ref=payment_ref,
                )
                if ref_result["cpa_topup_granted"]:
                    metrics.bonuses_granted_total.labels(
                        type="referral_cpa_topup",
                    ).inc()
                if ref_result["revshare_amount"] > 0:
                    metrics.bonuses_granted_total.labels(
                        type="referral_revshare",
                    ).inc()

                # 4. Audit-log.
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "user.topup",
                    target=f"user_id={uid}",
                    details={"amount": amount, "ref": payment_ref,
                             "note": note,
                             "ref_cpa": ref_result["cpa_topup_granted"],
                             "ref_revshare": ref_result["revshare_amount"]},
                )

        # Уведомления вне tx — best-effort, как в payments.apply_payment_status.
        try:
            from stores import notifications

            new_balance = 0.0
            async with request.app.state.db.acquire() as conn2:
                new_balance = float(await conn2.fetchval(
                    "SELECT (balance_main + balance_bonus)::float8 "
                    "FROM users WHERE user_id = $1", int(uid),
                ) or 0.0)
            await notifications.notify_payment_received(
                int(uid),
                amount=amount,
                new_balance=new_balance,
                payment_ref=payment_ref,
            )
            if ref_result["inviter_id"]:
                display_name = ref_result.get("display_name", "")
                if ref_result["cpa_topup_granted"]:
                    await notifications.notify_ref_cpa(
                        ref_result["inviter_id"], int(uid),
                        kind="first_topup",
                        amount=ref_result["cpa_topup_amount"],
                        display_name=display_name,
                    )
                elif ref_result["activation_notify"]:
                    await notifications.notify_ref_activated(
                        ref_result["inviter_id"], int(uid),
                        display_name=display_name,
                    )
                if ref_result["revshare_amount"] > 0:
                    await notifications.notify_ref_revshare(
                        ref_result["inviter_id"], int(uid),
                        amount=ref_result["revshare_amount"],
                        percent=ref_result["revshare_percent"],
                        payment_ref=payment_ref,
                        display_name=display_name,
                    )
        except Exception as e:
            logging.getLogger(__name__).warning(
                "admin topup notifications fail (uid=%s, ref=%s): %s",
                uid, payment_ref, e,
            )

        return {"status": "ok", "payment_ref": payment_ref,
                "ref_result": ref_result}
    except Exception as e:
        logging.getLogger(__name__).exception("admin topup failed: %s", e)
        return {"status": "error", "msg": str(e)}


@router.get("/api/user/{user_id}/refundable_payments")
async def api_user_refundable_payments(request: Request, user_id: int):
    """Список платежей юзера, доступных к возврату (для админ-возврата). Platega
    возвращает только транзакции ЦЕЛИКОМ, поэтому возврат привязан к конкретному
    платежу, а не к произвольной сумме. Отдаём confirmed-платежи (не возвращённые
    и не чарджбэкнутые)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, provider, provider_payment_id,
                      amount::float8 AS amount, currency,
                      completed_at AS completed
                 FROM payments
                WHERE user_id = $1 AND status = 'confirmed'
                ORDER BY completed_at DESC NULLS LAST, id DESC
                LIMIT 50""", int(user_id))
    return {"status": "ok", "payments": [dict(r) for r in rows]}


@router.post("/api/user/refund")
async def api_user_refund(request: Request):
    """Возврат средств, инициированный админом/поддержкой (пользовательская кнопка
    возврата в ЛК отключена — возвраты идут через поддержку). Возврат привязан к
    КОНКРЕТНОМУ платежу (Platega возвращает транзакции целиком), поэтому берём
    сумму из платежа, а не произвольную.

    Payload: {user_id, payment_id, comment}.
      payment_id — payments.id выбранного confirmed-платежа;
      comment — причина/примечание (видно юзеру в ЛК и в уведомлении).

    Эффект (зеркалит авто-чарджбэк): списывает сумму платежа с balance_main (может
    уйти в минус), помечает платёж 'refunded', пишет transaction 'refund_approved'
    (видно в ЛК → «История»), снимает реф-заработок партнёра ЭТОГО платежа
    (pending → voided; converted → скрытым долгом на партнёра,
    `void_partner_earnings_for_payment`), audit-log, уведомление юзеру."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    payment_id = data.get("payment_id")
    comment = (data.get("comment") or "").strip()[:200]
    if not uid or not payment_id:
        return {"status": "error", "msg": "Нужны user_id и payment_id"}

    from stores import checkout
    pool=request.app.state.db
    order=await pool.fetchrow("""SELECT o.*,p.provider_payment_id tx FROM orders o JOIN payments p ON o.payment_id=p.id
                               WHERE o.payment_id=$1 AND o.user_id=$2""",int(payment_id),int(uid))
    if order:
        if order["status"]!="confirmed":
            return {"status":"error","msg":"Этот заказ не в статусе подтверждённой оплаты."}
        await checkout.settle(pool,order["provider"],"refunded",order["external"],tx=order["tx"],
                              oid=order["id"],source=audit_log.admin_who(request))
        return {"status":"ok","msg":"Возврат заказа учтён."}
    ref_key = f"refund-{secrets.token_hex(8)}"
    try:
        async with request.app.state.db.acquire() as conn:
            async with conn.transaction():
                await db.lock_user(conn, int(uid))
                pay = await conn.fetchrow(
                    """SELECT id, amount::float8 AS amount, status, provider_payment_id
                         FROM payments
                        WHERE id = $1 AND user_id = $2 FOR UPDATE""",
                    int(payment_id), int(uid))
                if not pay:
                    return {"status": "error", "msg": "Платёж не найден"}
                if pay["status"] != "confirmed":
                    return {"status": "error",
                            "msg": f"Платёж в статусе '{pay['status']}' — возврат недоступен"}
                amount = round(float(pay["amount"] or 0), 2)
                # Списываем сумму платежа (как чарджбэк — может уйти в минус).
                await conn.execute(
                    "UPDATE users SET balance_main = ROUND(balance_main - $1, 2) "
                    "WHERE user_id = $2", Decimal(str(amount)), int(uid))
                await conn.execute(
                    "UPDATE payments SET status = 'refunded' WHERE id = $1", int(pay["id"]))
                desc = f"Возврат платежа {str(pay['provider_payment_id'])[:8]} · {amount:.2f}₽"
                if comment:
                    desc += f" · {comment}"
                await conn.execute(
                    """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
                       VALUES ($1, 'refund_approved', 'Возврат средств', $2, $3, $4)""",
                    int(uid), desc, f"-{amount:.2f}₽", Decimal(str(-amount)))
                # Реф-заработок партнёра ЭТОГО платежа: pending→voided, converted→
                # скрытый долг партнёра (как авто-чарджбэк).
                await users_store.void_partner_earnings_for_payment(
                    conn, str(pay["provider_payment_id"]))
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "user.refund",
                    target=f"user_id={uid} payment_id={pay['id']}",
                    details={"amount": amount, "comment": comment, "ref": ref_key})
        try:
            metrics.refunds_total.labels(action="manual").inc()
        except Exception:
            pass
        # Уведомление — вне tx, best-effort.
        try:
            from stores import notifications
            async with request.app.state.db.acquire() as conn2:
                new_balance = float(await conn2.fetchval(
                    "SELECT (balance_main + balance_bonus)::float8 "
                    "FROM users WHERE user_id = $1", int(uid)) or 0.0)
            await notifications.notify_refund(
                int(uid), refund_amount=amount, deduct_amount=amount,
                new_balance=new_balance, comment=comment, ref_key=ref_key)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "admin refund notify fail (uid=%s): %s", uid, e)
        return {"status": "ok", "amount": amount}
    except Exception as e:
        logging.getLogger(__name__).exception("admin refund failed: %s", e)
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/balance")
async def api_user_balance(request: Request):
    """Установить точные значения balance_main и/или balance_bonus.
    Старые клиенты могут прислать `balance` — попадёт в balance_main.

    ВНИМАНИЕ: это admin-КОРРЕКТИРОВКА (SET), не пополнение. Рефералка
    НЕ начисляется. Для реального пополнения с CPA/RevShare —
    /api/user/topup."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    main = data.get("balance_main")
    bonus = data.get("balance_bonus")
    # Свои заголовок/комментарий админа для записи в истории (необязательны).
    # Пусто → дефолт («Изменение … баланса (админ)» + «было X → стало Y»).
    title = (data.get("title") or "").strip() or None
    comment = (data.get("comment") or "").strip() or None
    # Вкладка истории ЛК: 'action' (деф.) → «Действия»; 'transaction' → по знаку
    # income/expense («Пополнения»/«Транзакции»). Для возврата удобно 'transaction'.
    record_kind = "transaction" if data.get("record_kind") == "transaction" else "action"
    if main is None and "balance" in data:
        main = data["balance"]
    if uid is None or (main is None and bonus is None):
        return {"status": "error", "msg": "Нужны user_id и balance_main/balance_bonus"}
    try:
        async with request.app.state.db.acquire() as conn:
            new_main = new_bonus = None
            if main is not None:
                new_main = await users_store.set_balance_main(
                    conn, uid, main, title=title, comment=comment, record_kind=record_kind)
                if new_main is None:
                    return {"status": "error", "msg": "Пользователь не найден"}
            if bonus is not None:
                new_bonus = await users_store.set_balance_bonus(
                    conn, uid, bonus, title=title, comment=comment, record_kind=record_kind)
                if new_bonus is None:
                    return {"status": "error", "msg": "Пользователь не найден"}
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "user.balance",
                target=f"user_id={uid}",
                details={"balance_main": new_main, "balance_bonus": new_bonus},
            )
        return {"status": "ok", "balance_main": new_main, "balance_bonus": new_bonus}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/user/delete")
async def api_user_delete(request: Request):
    """Sprint 3.B.fix10: два режима по флагу `hard`:
      hard=False (default) — soft: is_deleted=TRUE, PII обнулена, бонусы НЕ
        выдаются повторно (защита от абуза). Юзер остаётся в БД, /start
        вернёт его в существующий аккаунт (но без устройств / баланса).
      hard=True              — hard: полное удаление из БД (для тестов или
        GDPR). После /start юзер заходит как НОВЫЙ — welcome-бонусы доступны
        снова. Опасно для прод-данных, использовать осознанно.
    В обоих режимах удаляются устройства на VPN-панелях."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    hard = bool(data.get("hard", False))
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    try:
        async with request.app.state.db.acquire() as conn:
            # Собираем email'ы клиентов в xray ДО удаления (оба пути удалят devices).
            user_short = await conn.fetchval(
                "SELECT user_short FROM users WHERE user_id = $1", int(uid),
            )
            device_rows = await conn.fetch(
                "SELECT panel_email, device_short FROM devices WHERE user_id = $1 AND device_short IS NOT NULL",
                int(uid),
            )
            xray_emails = [
                r.get("panel_email") or users_store.email_for_device(user_short, r["device_short"])
                for r in device_rows if user_short
            ]
            if hard:
                device_ids = await users_store.hard_delete_user(conn, uid)
                log.warning("admin HARD-delete user_id=%s — все данные удалены", uid)
            else:
                device_ids = await users_store.soft_delete_user(conn, uid)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                f"user.delete.{'hard' if hard else 'soft'}",
                target=f"user_id={uid}",
                details={"removed_devices": len(device_ids)},
            )
        # Sprint 3.C: чистим кеши /sub по всем удалённым устройствам.
        for did in device_ids:
            await sub_cache.invalidate_device(str(did))
        # Sprint 4.A: упавшие removed-операции собираем для batch-enqueue.
        all_failed: list[tuple[int, str]] = []
        for email in xray_emails:
            try:
                failed_ids = await xray_api.remove_client_by_email(email)
                all_failed.extend((sid, email) for sid in (failed_ids or []))
            except Exception as e:
                await error_log.log_error(
                    f"Удаление клиента с VPN при {'hard' if hard else 'soft'}-delete юзера не удалось",
                    source="admin_panel", level="warning",
                    details=f"user_id={uid} email={email}: {type(e).__name__}: {e}",
                )
        if all_failed:
            async with request.app.state.db.acquire() as conn2:
                for sid, em in all_failed:
                    await xray_retry.enqueue_op(
                        conn2, "remove", sid, em,
                        error=f"initial remove failed ({'hard' if hard else 'soft'}-delete)",
                    )
        return {"status": "ok", "removed_devices": len(device_ids),
                "mode": "hard" if hard else "soft"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/user/chargeback_ban")
async def api_user_chargeback_ban(request: Request):
    """Ручной чарджбэк-бан юзера: is_chargeback_banned=TRUE + все его hwid в
    blacklist → /sub блокирует любой заход с этим hwid (в т.ч. новый ЛК)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    try:
        from stores import chargeback
        async with request.app.state.db.acquire() as conn:
            res = await chargeback.ban_user(conn, int(uid))
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.chargeback_ban",
                target=f"user_id={uid}", details=res,
            )
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/dispute_unfreeze")
async def api_user_dispute_unfreeze(request: Request):
    """Ручная разморозка аккаунта (заморожен по спору Platega Disputed). Снимает
    is_frozen → VPN снова работает, биллинг учитывает юзера. Применять, когда спор
    разрешён вне обычного Confirmed-колбэка (напр. Chargebacked, но решили НЕ
    банить) или по просьбе клиента."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    try:
        from stores import dispute, sub_cache
        async with request.app.state.db.acquire() as conn:
            was = await dispute.unfreeze_account(conn, int(uid))
            dev_ids = await dispute.user_device_ids(conn, int(uid)) if was else []
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.dispute_unfreeze",
                target=f"user_id={uid}", details={"was_frozen": was},
            )
        for dev in dev_ids:
            try:
                await sub_cache.invalidate_response(dev)
            except Exception:
                pass
        return {"status": "ok", "was_frozen": was}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/chargeback_unban")
async def api_user_chargeback_unban(request: Request):
    """Снятие чарджбэк-бана: флаг снят + hwid юзера убраны из blacklist."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    try:
        from stores import chargeback
        async with request.app.state.db.acquire() as conn:
            res = await chargeback.unban_user(conn, int(uid))
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.chargeback_unban",
                target=f"user_id={uid}", details=res,
            )
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/set_partner")
async def api_user_set_partner(request: Request):
    """Партнёрка: включить/выключить партнёрский статус юзера (блогер). Даёт
    создавать персональные промокоды и выводить реф-заработок в USDT.
    body: {user_id, enabled}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    enabled = bool(data.get("enabled"))
    try:
        async with request.app.state.db.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE users SET is_partner = $1 WHERE user_id = $2 RETURNING user_id",
                enabled, int(uid),
            )
            if not row:
                return {"status": "error", "msg": f"Юзер {uid} не найден"}
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.set_partner",
                target=f"user_id={uid}", details={"enabled": enabled},
            )
        return {"status": "ok", "is_partner": enabled}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/set_excluded")
async def api_user_set_excluded(request: Request):
    """A.2: пометить/снять аккаунт «вне статистики» (test/family). Исключает юзера
    из ВСЕЙ финансовой аналитики дашборда (KPI/доход/топ-5/трафик), НЕ трогая
    биллинг/подписку. body: {user_id, excluded}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    excluded = bool(data.get("excluded"))
    try:
        async with request.app.state.db.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE users SET excluded_from_analytics = $1 WHERE user_id = $2 "
                "RETURNING user_id", excluded, int(uid),
            )
            if not row:
                return {"status": "error", "msg": f"Юзер {uid} не найден"}
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.set_excluded",
                target=f"user_id={uid}", details={"excluded": excluded},
            )
        return {"status": "ok", "excluded_from_analytics": excluded}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/partner_code")
async def api_user_partner_code(request: Request):
    """Партнёрка: создать персональный промокод для партнёра (owner=user_id). При
    активации делает активировавшего рефералом партнёра + даёт бонус-подписку.
    body: {user_id, code?} (пусто = случайный). Юзер должен быть is_partner."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    if not uid:
        return {"status": "error", "msg": "Нужен user_id"}
    code = (data.get("code") or "").strip() or None
    try:
        from stores import promo_store
        async with request.app.state.db.acquire() as conn:
            new_code = await promo_store.create_partner_code(
                conn, int(uid), code=code, created_by=audit_log.admin_who(request))
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "promo.partner_create",
                target=f"user_id={uid}", details={"code": new_code})
        return {"status": "ok", "code": new_code}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.get("/api/chargeback_reviews")
async def api_chargeback_reviews(request: Request):
    """Очередь необработанных чарджбэк-заявок (для секции «Чарджбэки»)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import chargeback
    async with request.app.state.db.acquire() as conn:
        items = await chargeback.list_pending_reviews(conn)
    return {"status": "ok", "items": items, "count": len(items)}


@router.post("/api/chargeback_review/decide")
async def api_chargeback_review_decide(request: Request):
    """Решение по заявке: action=confirm → бан юзера; action=dismiss → отклонить."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    review_id = data.get("review_id")
    action = (data.get("action") or "").lower()
    if not review_id or action not in ("confirm", "dismiss"):
        return {"status": "error", "msg": "Нужны review_id и action=confirm|dismiss"}
    try:
        from stores import chargeback
        async with request.app.state.db.acquire() as conn:
            res = await chargeback.decide_review(
                conn, int(review_id), confirm=(action == "confirm"),
                decided_by=audit_log.admin_who(request),
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                f"chargeback.review.{action}",
                target=f"review_id={review_id}", details=res,
            )
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "msg": str(e)}


@router.post("/api/user/create")
async def api_user_create(request: Request):
    """Создаёт кабинет только с login+password (без email/TG). Использует
    admin для оффлайн-пополнений или ручной выдачи доступа."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    login = (data.get("login") or "").strip()
    password = data.get("password") or ""
    balance_main = float(data.get("balance_main") or 0)
    balance_bonus = float(data.get("balance_bonus") or 0)
    if not _LOGIN_RE.match(login):
        return {"status": "error",
                "msg": "Логин: 3–64 символа, латиница/цифры/._-"}
    if len(password) < 6:
        return {"status": "error", "msg": "Пароль минимум 6 символов"}
    try:
        password_hash = await auth.hash_password_async(password)
        async with request.app.state.db.acquire() as conn:
            existing = await conn.fetchval(
                "SELECT 1 FROM users WHERE login = $1", login,
            )
            if existing:
                return {"status": "error", "msg": "Логин уже занят"}
            user_id = await users_store.create_admin_user(
                conn, login, password_hash, balance_main, balance_bonus,
            )
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.create.admin",
                target=f"user_id={user_id}",
                details={"login": login,
                         "balance_main": balance_main,
                         "balance_bonus": balance_bonus},
            )
        return {"status": "ok", "user_id": user_id, "login": login}
    except Exception as e:
        log.exception("/api/user/create failed")
        return {"status": "error", "msg": str(e)}

@router.get("/api/user/{user_id}/tariff_access")
async def api_user_tariff_access_get(request: Request, user_id: int):
    """Возвращает все plans + текущий kind (allow/deny/None) для user_id."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        plans = await users_store.get_plans(conn, active_only=False)
        access = await users_store.get_tariff_access(conn, user_id)
    kind_by_plan = {int(r["plan_id"]): r["kind"] for r in access}
    items = []
    for p in plans:
        items.append({
            "plan_id": int(p["id"]),
            "name": p["name"],
            "price_per_day": float(p["price_per_day"]),
            "is_active": bool(p["is_active"]),
            "kind": kind_by_plan.get(int(p["id"])),
        })
    return {"status": "ok", "items": items}

@router.post("/api/user/tariff_access")
async def api_user_tariff_access_set(request: Request):
    """Устанавливает kind для (user_id, plan_id). kind: allow|deny|null."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    uid = data.get("user_id")
    plan_id = data.get("plan_id")
    kind = data.get("kind")
    if kind == "":
        kind = None
    if uid is None or plan_id is None:
        return {"status": "error", "msg": "Нужны user_id и plan_id"}
    if kind not in (None, "allow", "deny"):
        return {"status": "error", "msg": "kind должен быть allow/deny/null"}
    try:
        async with request.app.state.db.acquire() as conn:
            await users_store.set_tariff_access(conn, int(uid), int(plan_id), kind)
            await audit_log.log_action(
                conn, audit_log.admin_who(request), "user.tariff_access",
                target=f"user_id={uid}",
                details={"plan_id": int(plan_id), "kind": kind},
            )
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/user/{user_id}/allowed_plans")
async def api_user_allowed_plans(user_id: int, request: Request):
    """Список приватных тарифов к которым у юзера есть grant."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await users_store.list_user_allowed_plans(conn, user_id)
    return {"status": "ok", "items": items}

@router.post("/api/user/{user_id}/allowed_plans/grant")
async def api_user_allowed_plans_grant(user_id: int, request: Request):
    """Grant доступа к приватному тарифу. Body: {plan_id}."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    plan_id = int(data.get("plan_id") or 0)
    if plan_id <= 0:
        return {"status": "error", "msg": "plan_id обязателен"}
    async with request.app.state.db.acquire() as conn:
        await users_store.grant_plan_access(
            conn, user_id, plan_id, granted_by="admin",
        )
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "plan.grant", target=f"user_id={user_id}",
            details={"plan_id": plan_id},
        )
    return {"status": "ok"}

@router.post("/api/user/{user_id}/allowed_plans/revoke")
async def api_user_allowed_plans_revoke(user_id: int, request: Request):
    """Revoke доступа. Уже созданные устройства не трогаем — отдельная
    операция «удалить устройство» доступна в модалке юзера."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    plan_id = int(data.get("plan_id") or 0)
    if plan_id <= 0:
        return {"status": "error", "msg": "plan_id обязателен"}
    async with request.app.state.db.acquire() as conn:
        await users_store.revoke_plan_access(conn, user_id, plan_id)
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "plan.revoke", target=f"user_id={user_id}",
            details={"plan_id": plan_id},
        )
    return {"status": "ok"}

