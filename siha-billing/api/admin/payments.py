"""admin/payments.py — роуты группы «payments».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from core.utils import msk_char, msk_dt

from api.admin._common import (
    Decimal,
    _DISPLAY_NAME_SQL,
    _classify_refund_risk,
    _is_authed,
    _need_login_json,
    audit_log,
    config,
    db,
    log,
    metrics,
    payments,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/payments")
async def api_payments_list(request: Request, status: str = "all", limit: int = 100,
                            q: str = ""):
    """Список платежей. `q` — поиск по ID транзакции Platega или по user_id:
    без него список обрезан последними `limit` (платёж 2-недельной давности в
    него не попадает, и кажется, что его «нет в админке»)."""
    if not _is_authed(request):
        return _need_login_json()
    conds: list[str] = []
    params: list = []
    if status and status != "all":
        params.append(status)
        conds.append(f"p.status = ${len(params)}")
    q = (q or "").strip()
    if q:
        params.append(f"%{q}%")
        like = f"p.provider_payment_id ILIKE ${len(params)}"
        if q.isdigit():
            params.append(int(q))
            like = f"({like} OR p.user_id = ${len(params)})"
        conds.append(like)
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    params.append(int(limit))
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            f"""SELECT p.id, p.user_id, p.provider, p.provider_payment_id,
                       p.amount::float8 AS amount, p.currency, p.status,
                       p.payment_url,
                       {msk_char('p.created_at', 'DD.MM.YYYY HH24:MI')} AS created,
                       {msk_char('p.completed_at', 'DD.MM.YYYY HH24:MI')} AS completed,
                       u.username
                FROM payments p
                LEFT JOIN users u ON u.user_id = p.user_id
                {where}
                ORDER BY p.created_at DESC LIMIT ${len(params)}""",
            *params,
        )
        refund_requests = await conn.fetch(
            f"""SELECT t.id, t.user_id, t.description AS reason,
                       t.amount,
                       COALESCE(t.amount_num, 0)::float8 AS amount_num,
                       {msk_char('t.created_at', 'DD.MM.YYYY HH24:MI')} AS created,
                       u.username,
                       {_DISPLAY_NAME_SQL},
                       u.balance_main::float8 AS balance_main
                FROM transactions t
                LEFT JOIN users u ON u.user_id = t.user_id
                WHERE t.type = 'refund_request'
                  AND NOT EXISTS (
                      SELECT 1 FROM transactions t2
                      WHERE t2.user_id = t.user_id AND t2.type IN ('refund_approved', 'refund_rejected')
                        AND t2.created_at > t.created_at
                  )
                ORDER BY t.created_at DESC LIMIT 50"""
        )
        # П.9: обогащаем каждый refund_request risk-цветом и обоснованием.
        enriched = []
        for r in refund_requests:
            d = dict(r)
            amount_num = float(d.get("amount_num") or 0)
            balance = float(d.get("balance_main") or 0)
            color, reason = await _classify_refund_risk(
                conn, int(d["user_id"]), amount_num, balance,
            )
            d["risk_color"] = color
            d["risk_reason"] = reason
            enriched.append(d)
    return {
        "status": "ok",
        "items": [dict(r) for r in rows],
        "refund_requests": enriched,
        "refund_commission_percent": config.REFUND_COMMISSION_PERCENT,
    }

def _payment_error_text(e: payments.PaymentError) -> str:
    """Текст ошибки провайдера ДЛЯ АДМИНКИ — с техподсказкой.

    `str(e)` — сообщение для КЛИЕНТА («обратитесь в поддержку»), владельцу оно
    ничего не объясняет. `hint` несёт реальную причину (какого ключа/юнита не
    хватает, что ответил провайдер) — в админке показываем её тоже.
    """
    hint = getattr(e, "hint", "") or ""
    return f"{e} ({hint})" if hint else str(e)


# ─────────── Способы оплаты (реестр метод×провайдер) ───────────
# Источник — core/payment_methods.json (как routing.json/apps.json: файл +
# .example в репе, реальный вне git). Та же правка доступна raw-редактором в
# Админка → Файлы; здесь — удобная форма, чтобы перевести способ на другого
# провайдера или погасить его в пару кликов.


@router.get("/api/payment-methods")
async def api_payment_methods(request: Request):
    """Реестр для редактора: ВСЕ способы (включая выключенные) + подсказки."""
    if not _is_authed(request):
        return _need_login_json()
    return {
        "status": "ok",
        "methods": payments.load_methods(only_enabled=False),
        "providers": list(payments.PROVIDERS),
        "codes": {p: [{"code": c, "title": t} for c, t in rows]
                  for p, rows in payments.PROVIDER_CODES.items()},
        # Кому ПОКАЗЫВАЕТСЯ выбор способа (гейт раскатки): пусто=никому,
        # all=всем, иначе список user_id. Правится кнопками ниже.
        "picker_users": str(getattr(config, "PAYMENT_METHOD_PICKER_USERS", "") or ""),
    }


@router.post("/api/payment-methods")
async def api_payment_methods_save(request: Request):
    """Сохранение реестра из формы. Валидация — та же чистая `parse_methods`,
    что читает боевой путь (битая строка не сохраняется и об этом говорим,
    а не теряем молча)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import config_files
    data = await request.json()
    items = data.get("methods")
    if not isinstance(items, list):
        return {"status": "error", "msg": "Ожидался список способов"}
    rows = payments.parse_methods(items, only_enabled=False)
    dropped = len(items) - len(rows)
    if items and not rows:
        return {"status": "error",
                "msg": "Ни одна строка не прошла проверку: нужны уникальный id "
                       "(a-z0-9_-), название, провайдер и код способа."}
    try:
        await config_files.save_file_async("payment_methods.json",
                                           payments.dump_methods(rows))
    except Exception as e:
        log.warning("payment-methods save fail: %s", e)
        return {"status": "error", "msg": str(e)}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "payments.methods_save",
            details={"count": len(rows), "dropped": dropped,
                     "methods": [f"{r['id']}:{r['provider']}:{r['code']}"
                                 f"{'' if r.get('enabled', True) else ':off'}" for r in rows]})
    return {"status": "ok", "methods": rows, "dropped": dropped}


@router.post("/api/payment-methods/picker")
async def api_payment_methods_picker(request: Request):
    """Гейт раскатки: кому показывать выбор способа (пусто | all | user_id,...).

    Это ключ business_settings (`PAYMENT_METHOD_PICKER_USERS`) — правим его
    штатным механизмом правки файла, чтобы владельцу не лезть в raw-редактор.
    """
    if not _is_authed(request):
        return _need_login_json()
    from stores import config_files
    data = await request.json()
    val = str(data.get("users") or "").strip()
    if val and val.lower() not in ("all", "*"):
        parts = [p.strip() for p in val.split(",") if p.strip()]
        if not parts or not all(p.isdigit() for p in parts):
            return {"status": "error",
                    "msg": "Ожидалось: пусто (никому), all (всем) или user_id через запятую"}
        val = ",".join(parts)
    try:
        await config_files.set_business_key("PAYMENT_METHOD_PICKER_USERS", val)
    except Exception as e:
        log.warning("payment-methods picker save fail: %s", e)
        return {"status": "error", "msg": str(e)}
    async with request.app.state.db.acquire() as conn:
        await audit_log.log_action(
            conn, audit_log.admin_who(request), "payments.methods_picker",
            details={"users": val or "(никому)"})
    return {"status": "ok", "picker_users": val}


@router.get("/api/refund/{refund_id}/details")
async def api_refund_details(refund_id: int, request: Request):
    """П.9 (roadmap): expandable-детали refund-запроса — user card + история
    транзакций + confirmed payments для наглядной проверки match'а.

    Используется при клике «Показать историю» в UI карточки refund.
    """
    if not _is_authed(request):
        return _need_login_json()
    try:
        async with request.app.state.db.acquire() as conn:
            refund = await conn.fetchrow(
                f"""SELECT t.id, t.user_id, t.description AS reason,
                          t.amount,
                          COALESCE(t.amount_num, 0)::float8 AS amount_num,
                          {msk_char('t.created_at', 'DD.MM.YYYY HH24:MI')} AS created
                   FROM transactions t
                   WHERE t.id = $1 AND t.type = 'refund_request'""",
                int(refund_id),
            )
            if not refund:
                return {"status": "error", "msg": "Запрос не найден"}
            uid = int(refund["user_id"])
            user = await conn.fetchrow(
                f"""SELECT u.user_id, {_DISPLAY_NAME_SQL},
                          u.balance_main::float8 AS balance_main,
                          u.balance_bonus::float8 AS balance_bonus,
                          {msk_char('u.created_at', 'DD.MM.YYYY')} AS reg_date
                    FROM users u WHERE u.user_id = $1""",
                uid,
            )
            # Последние 20 транзакций юзера (income/refund_*/action/…).
            history = await conn.fetch(
                f"""SELECT id, type, title, description, amount,
                          COALESCE(amount_num, 0)::float8 AS amount_num,
                          {msk_char('created_at', 'DD.MM.YYYY HH24:MI')} AS created
                     FROM transactions
                    WHERE user_id = $1
                    ORDER BY created_at DESC
                    LIMIT 20""",
                uid,
            )
            # Последние 10 подтверждённых платежей — для match'а.
            confirmed_payments = await conn.fetch(
                f"""SELECT id, provider, provider_payment_id,
                          amount::float8 AS amount,
                          {msk_char('completed_at', 'DD.MM.YYYY HH24:MI')} AS completed
                     FROM payments
                    WHERE user_id = $1 AND status = 'confirmed'
                    ORDER BY completed_at DESC NULLS LAST
                    LIMIT 10""",
                uid,
            )
    except Exception as e:
        log.exception("/api/refund/{id}/details failed")
        return {"status": "error", "msg": str(e)}
    return {
        "status": "ok",
        "refund": dict(refund),
        "user": dict(user) if user else None,
        "history": [dict(r) for r in history],
        "confirmed_payments": [dict(r) for r in confirmed_payments],
    }

@router.post("/api/payments/check_status")
async def api_payments_check_status(request: Request):
    """Опрашивает Platega по конкретному payment'у и применяет статус
    локально (если CONFIRMED — начислит баланс). Используется когда
    webhook не дошёл / опоздал."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    payment_id = data.get("id")
    if not payment_id:
        return {"status": "error", "msg": "Нужен id платежа"}
    try:
        async with request.app.state.db.acquire() as conn:
            row = await conn.fetchrow(
                """SELECT id, user_id, amount, status, provider_payment_id, provider,
                          meta->>'order_id' AS order_id
                   FROM payments WHERE id = $1 FOR UPDATE""",
                int(payment_id),
            )
            if not row:
                return {"status": "error", "msg": "Платёж не найден"}
            if not row["provider_payment_id"]:
                return {"status": "error", "msg": "Нет provider_payment_id"}
            try:
                # Провайдер берём ИЗ ПЛАТЕЖА: у LAVA свой эндпоинт статуса и
                # своя таблица статусов (иначе «транзакция не найдена»).
                provider_data = await payments.get_transaction(
                    row["provider_payment_id"], provider=row["provider"] or "platega",
                    order_id=row["order_id"] or "")
            except payments.PaymentError as e:
                return {"status": "error", "msg": _payment_error_text(e)}
            our_status = payments.map_any_status(
                row["provider"] or "platega", provider_data.get("status"))
            result = await payments.apply_payment_status(
                conn, row, our_status, {"manual_sync": provider_data},
            )
        return {
            "status": "ok",
            "provider_status": provider_data.get("status"),
            "applied": result,
            "msg": (
                f"Статус: {provider_data.get('status')}. "
                + ("баланс начислен" if result == payments.STATUS_CONFIRMED
                   else f"локальный статус → {result}")
            ),
        }
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/payments/sync_all_pending")
async def api_payments_sync_all(request: Request):
    """Перебирает все pending платежи и подтягивает им статусы с Platega.
    Для подчистки если webhook временно не работал."""
    if not _is_authed(request):
        return _need_login_json()
    if not payments.is_configured() and not payments.lava_is_configured():
        return {"status": "error", "msg": "Платёжный провайдер не настроен (ключи)"}
    summary = {"checked": 0, "confirmed": 0, "canceled": 0, "still_pending": 0, "errors": 0}
    async with request.app.state.db.acquire() as conn:
        rows = await conn.fetch(
            """SELECT id, user_id, amount, status, provider_payment_id, provider,
                      meta->>'order_id' AS order_id
               FROM payments WHERE status = 'pending' AND provider_payment_id IS NOT NULL
               ORDER BY created_at DESC LIMIT 200""",
        )
        for row in rows:
            summary["checked"] += 1
            try:
                provider_data = await payments.get_transaction(
                    row["provider_payment_id"], provider=row["provider"] or "platega",
                    order_id=row["order_id"] or "")
            except payments.PaymentError as e:
                summary["errors"] += 1
                summary.setdefault("error_hints", [])
                if _payment_error_text(e) not in summary["error_hints"]:
                    summary["error_hints"].append(_payment_error_text(e))
                continue
            our_status = payments.map_any_status(
                row["provider"] or "platega", provider_data.get("status"))
            if our_status == "pending":
                summary["still_pending"] += 1
                continue
            await payments.apply_payment_status(
                conn, row, our_status, {"manual_sync": provider_data},
            )
            if our_status == payments.STATUS_CONFIRMED:
                summary["confirmed"] += 1
            elif our_status == payments.STATUS_CANCELED:
                summary["canceled"] += 1
    return {"status": "ok", "summary": summary,
            "msg": f"Проверено {summary['checked']}, "
                   f"подтверждено {summary['confirmed']}, "
                   f"отменено {summary['canceled']}, "
                   f"всё ещё ожидают {summary['still_pending']}, "
                   f"ошибок {summary['errors']}"
                   + (" — " + "; ".join(summary.get("error_hints", [])[:3])
                      if summary.get("error_hints") else "")}

@router.post("/api/payments/refund_decision")
async def api_refund_decision(request: Request):
    """Одобрить или отклонить запрос на возврат. amount — что вернуть юзеру.
    С balance_main удерживается полная сумма; комиссия в выдаче (юзер получает
    меньше), но в БД фиксируется как gross."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    request_id = data.get("request_id")
    decision = (data.get("decision") or "").strip()
    if decision not in ("approve", "reject"):
        return {"status": "error", "msg": "decision должен быть approve или reject"}
    try:
        async with request.app.state.db.acquire() as conn:
            req = await conn.fetchrow(
                "SELECT id, user_id, amount, amount_num FROM transactions "
                "WHERE id = $1 AND type = 'refund_request'",
                int(request_id),
            )
            if not req:
                return {"status": "error", "msg": "Запрос не найден"}
            uid = req["user_id"]
            # Sprint 2.D: amount_num — численное значение. Если NULL (legacy
            # запись до миграции — backfill промахнулся) — fallback на
            # парсинг строки amount.
            if req["amount_num"] is not None:
                gross = float(req["amount_num"])
            else:
                try:
                    gross = float(str(req["amount"]).replace("₽", "").replace(",", ".").strip() or 0)
                except ValueError:
                    gross = 0
            if decision == "reject":
                await conn.execute(
                    """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
                       VALUES ($1, 'refund_rejected', 'Возврат отклонён', $2, $3, $4)""",
                    uid, f"По запросу #{req['id']}", f"{gross:.2f}₽",
                    Decimal(str(round(gross, 2))),
                )
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "payment.refund.reject",
                    target=f"user_id={uid} request_id={req['id']}",
                    details={"amount": gross},
                )
                metrics.refunds_total.labels(action="rejected").inc()
                return {"status": "ok", "msg": "Отклонено"}
            # approve
            commission = round(gross * config.REFUND_COMMISSION_PERCENT / 100.0, 2)
            net = round(gross - commission, 2)
            # Sprint 1.C: lock + повторная проверка balance_main под lock'ом.
            # Защита от race: между чтением и UPDATE юзер мог потратить баланс
            # (billing cron, добавление устройства), и мы списали бы больше
            # чем у него есть → отрицательный баланс.
            async with conn.transaction():
                await db.lock_user(conn, uid)
                balance_main = float(await conn.fetchval(
                    "SELECT balance_main FROM users WHERE user_id = $1", uid,
                ) or 0)
                if balance_main < gross:
                    return {"status": "error",
                            "msg": f"Недостаточно основного баланса ({balance_main:.2f}₽ < {gross:.2f}₽)"}
                await conn.execute(
                    "UPDATE users SET balance_main = balance_main - $1 WHERE user_id = $2",
                    gross, uid,
                )
                await conn.execute(
                    """INSERT INTO transactions (user_id, type, title, description, amount, amount_num)
                       VALUES ($1, 'refund_approved', 'Возврат одобрен', $2, $3, $4)""",
                    uid,
                    f"К выдаче {net:.2f}₽ (комиссия {config.REFUND_COMMISSION_PERCENT:.0f}%: "
                    f"{commission:.2f}₽). По запросу #{req['id']}",
                    f"-{gross:.2f}₽",
                    Decimal(str(-round(gross, 2))),
                )
                # Партнёрка: реферал-возвращенец → снять его ещё-pending реф-заработок
                # у партнёра (converted USDT не трогаем). Общий возврат не привязан к
                # конкретному платежу → снимаем все pending этого реферала (консервативно).
                from stores import users_store
                await users_store.void_partner_earnings_for_referral(conn, uid)
                await audit_log.log_action(
                    conn, audit_log.admin_who(request),
                    "payment.refund.approve",
                    target=f"user_id={uid} request_id={req['id']}",
                    details={"gross": gross, "commission": commission, "net": net},
                )
        metrics.refunds_total.labels(action="approved").inc()
        return {"status": "ok", "msg": f"Одобрено. К выдаче {net:.2f}₽ (комиссия {commission:.2f}₽)"}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/promo")
async def api_promo_list(request: Request):
    """Список всех промокодов (активных + истёкших/исчерпанных)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import promo_store

    async with request.app.state.db.acquire() as conn:
        items = await promo_store.list_active(conn, limit=500)
    return {"status": "ok", "items": items}

@router.post("/api/promo")
async def api_promo_create(request: Request):
    """Создать промокод(ы). Body:
       {mode: 'random'|'manual', count?, code?, bonus_amount, max_uses?, expires_at?}
       - mode='random': генерируем count кодов
       - mode='manual': сохраняем указанный code (3-20 alphanum)
       expires_at принимает 'never', '1h'/'6h'/'1d'/'7d'/'30d' или ISO datetime.
    """
    if not _is_authed(request):
        return _need_login_json()
    from stores import promo_store

    try:
        payload = await request.json()
    except Exception:
        return {"status": "error", "msg": "невалидный JSON"}
    mode = str(payload.get("mode") or "").strip().lower()
    # mode='gift' — подарочный код (выдаёт устройство, не деньги) → bonus_amount не нужен.
    bonus_amount = 0.0
    if mode != "gift":
        try:
            bonus_amount = float(payload.get("bonus_amount") or 0)
            if bonus_amount <= 0:
                return {"status": "error", "msg": "bonus_amount должен быть > 0"}
        except (TypeError, ValueError):
            return {"status": "error", "msg": "bonus_amount невалидный"}
    max_uses = payload.get("max_uses")
    if max_uses is not None:
        try:
            max_uses = int(max_uses) if max_uses else None
            if max_uses is not None and max_uses <= 0:
                return {"status": "error", "msg": "max_uses должен быть > 0"}
        except (TypeError, ValueError):
            return {"status": "error", "msg": "max_uses невалидный"}
    try:
        expires_at = promo_store.parse_expires_at(payload.get("expires_at"))
    except ValueError as e:
        return {"status": "error", "msg": str(e)}
    try:
        async with request.app.state.db.acquire() as conn:
            if mode == "manual":
                code = payload.get("code") or ""
                new_code = await promo_store.create_manual(
                    conn, code=code, bonus_amount=bonus_amount,
                    max_uses=max_uses, expires_at=expires_at,
                    created_by="admin",
                )
                return {"status": "ok", "codes": [new_code]}
            elif mode == "random":
                try:
                    count = int(payload.get("count") or 1)
                except (TypeError, ValueError):
                    return {"status": "error", "msg": "count невалидный"}
                if count <= 0 or count > 10_000:
                    return {"status": "error", "msg": "count должен быть 1..10000"}
                codes = await promo_store.create_bulk_random(
                    conn, count=count, bonus_amount=bonus_amount,
                    max_uses=max_uses, expires_at=expires_at,
                    created_by="admin",
                )
                return {"status": "ok", "codes": codes, "requested": count}
            elif mode == "gift":
                # Подарочный код (Feature E): фикс. дата окончания = expires_at,
                # бонус-тариф = grant_plan_id. Устройство заканчивается в этот день у
                # всех, кто активировал (Рамадан/Курбан-байрам).
                grant_plan_id = payload.get("grant_plan_id")
                try:
                    grant_plan_id = int(grant_plan_id) if grant_plan_id else 0
                except (TypeError, ValueError):
                    return {"status": "error", "msg": "grant_plan_id невалидный"}
                if not grant_plan_id:
                    return {"status": "error", "msg": "Выберите бонус-тариф для подарка"}
                if expires_at is None:
                    return {"status": "error",
                            "msg": "Укажите дату окончания подарка (поле «Действует до»)"}
                new_code = await promo_store.create_gift_code(
                    conn, code=(payload.get("code") or None), until=expires_at,
                    grant_plan_id=grant_plan_id, max_uses=max_uses,
                    created_by="admin",
                )
                return {"status": "ok", "codes": [new_code]}
            else:
                return {"status": "error", "msg": "mode должен быть 'random', 'manual' или 'gift'"}
    except ValueError as e:
        return {"status": "error", "msg": str(e)}

@router.delete("/api/promo/{code}")
async def api_promo_delete(code: str, request: Request):
    """Удалить один промокод (физически). История активаций сохраняется."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import promo_store

    async with request.app.state.db.acquire() as conn:
        await promo_store.delete(conn, code)
    return {"status": "ok"}


# ─────────────── Партнёрские заявки на вывод USDT (ручная выплата) ───────────────
@router.get("/api/partner/withdrawals")
async def api_partner_withdrawals(request: Request):
    """Очередь заявок партнёров на вывод USDT (state='requested', без internal)."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import partner_store

    try:
        async with request.app.state.db.acquire() as conn:
            rows = await partner_store.list_pending_withdrawals(conn, limit=200)
        out = []
        for r in rows:
            out.append({
                "id": int(r["id"]),
                "partner_id": int(r["partner_id"]),
                "partner_name": r.get("partner_name") or "",
                "net_usdt": float(r["amount_usdt"]),
                "commission_usdt": float(r["commission_usdt"]),
                "gross_usdt": float(r["amount_usdt"]) + float(r["commission_usdt"]),
                "network": r["network"],
                "address": r["address"],
                "memo": r.get("memo") or "",
                # partner_withdrawals.created_at — timestamptz, asyncpg отдаёт
                # его aware-UTC → .strftime() печатал UTC (−3 часа). Соседний
                # partner_withdrawals_history конвертирует в SQL, а этот запрос
                # (list_pending_withdrawals) колонку не трогает.
                "created_at": msk_dt(r["created_at"]).strftime("%d.%m.%Y %H:%M")
                               if r["created_at"] else "",
            })
        return {"status": "ok", "withdrawals": out}
    except Exception as e:
        log.exception("partner withdrawals list failed")
        return {"status": "error", "msg": f"{type(e).__name__}: {e}"}


@router.post("/api/partner/withdrawal_decision")
async def api_partner_withdrawal_decision(request: Request):
    """Решение по заявке вывода: action='paid' (выплачено) | 'reject' (снять hold).
    body: {id, action, note?}."""
    if not _is_authed(request):
        return _need_login_json()
    from stores import partner_store

    data = await request.json()
    wid = data.get("id")
    action = (data.get("action") or "").strip().lower()
    note = (data.get("note") or "").strip()
    if not wid or action not in ("paid", "reject"):
        return {"status": "error", "msg": "Нужны id и action (paid|reject)"}
    try:
        async with request.app.state.db.acquire() as conn:
            if action == "paid":
                ok = await partner_store.mark_withdrawal_paid(conn, int(wid), note)
            else:
                ok = await partner_store.reject_withdrawal(conn, int(wid), note)
            if ok:
                await audit_log.log_action(
                    conn, audit_log.admin_who(request), f"partner.withdrawal_{action}",
                    target=f"withdrawal_id={wid}", details={"note": note})
    except Exception as e:
        log.exception("partner withdrawal decision failed")
        return {"status": "error", "msg": f"{type(e).__name__}: {e}"}
    if not ok:
        return {"status": "error", "msg": "Заявка не найдена или уже обработана"}
    return {"status": "ok"}
