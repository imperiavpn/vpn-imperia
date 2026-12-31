"""admin/dashboard.py — роуты группы «dashboard».

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py. Не менять руками — при следующем распиле
будет перезаписан. Правки роутов делать здесь напрямую — скрипт больше
не должен запускаться повторно.
"""
from __future__ import annotations

from core.time_utils import utc_now
from fastapi import APIRouter, Request
from fastapi.responses import Response

from core.time_utils import browser_zone, calendar_range, period_bounds, iso_utc, UTC

from api.admin._common import (
    _DISPLAY_NAME_SQL,
    _EVENT_TYPES,
    _USER_LIKE_COND,
    _is_authed,
    _need_login_json,
    _parse_period,
    _sys_net_last,
    _time_mod,
    audit_log,
    config,
    config_files,
    csv,
    error_log,
    io,
    log,
    system_control,
    telemetry_store,
    users_store,
    xray_retry,
)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/api/events")
async def api_events(request: Request, since: str = "", until: str = "",
                     types: str = "", user: str = "", limit: int = 1000):
    """Универсальный поток событий: пополнения, возвраты, регистрации,
    добавления/удаления устройств. Один endpoint = одна таблица в админке.

    types: csv из topup,refund,registration,device_add,device_del. Пусто = все.
    user:  user_id (цифра) или substring (username/email/login).
    """
    if not _is_authed(request):
        return _need_login_json()
    from datetime import datetime as _dt, timedelta as _td
    zone, meta = await browser_zone(request)
    try:
        s, u = period_bounds("custom", zone, since, until, now=utc_now())
    except (ValueError, OverflowError):
        return {"status": "error", "msg": "Проверьте границы периода и часовой пояс", **meta}
    types_set = {t.strip() for t in (types or "").split(",") if t.strip()}
    if not types_set:
        types_set = set(_EVENT_TYPES)
    user_q = (user or "").strip().removeprefix("@")[:255]
    user_id_filter = int(user_q) if user_q.isdecimal() and int(user_q)<2**63 else None
    user_like = "%"+users_store.search_prefix(user_q) if user_q and user_id_filter is None else None
    limit = max(1, min(int(limit or 0) or 1000, 5000))

    def _build(select_block: str, source_join: str, ts_col: str,
               extra_where: str = "", identity: str = "t.event_name") -> tuple[str, tuple]:
        # source_join всегда включает alias u для users (для display_name + фильтра).
        params: list = [s, u]
        wheres = [f"{ts_col} >= $1", f"{ts_col} < $2"]
        if extra_where:
            wheres.append(extra_where)
        if user_id_filter is not None:
            params.append(user_id_filter)
            wheres.append(f"(u.user_id = ${len(params)} OR u.tg_id = ${len(params)})")
        elif user_like:
            params.append(user_like)
            wheres.append(f"({_USER_LIKE_COND.format(p=f'${len(params)}')} OR {identity} ILIKE ${len(params)})")
        sql = (
            f"SELECT {select_block}, {identity} AS display_name "
            f"FROM {source_join} "
            f"WHERE {' AND '.join(wheres)} "
            f"ORDER BY {ts_col} DESC LIMIT 2000"
        )
        return sql, tuple(params)

    items: list[dict] = []
    async with request.app.state.db.acquire() as conn:
        if user_id_filter is not None:
            user_id_filter=await users_store.canonical_user_id(conn,user_id_filter)
        if "topup" in types_set:
            sql, p = _build(
                "'topup' AS event, t.user_id, t.title, t.description, "
                "t.amount, t.amount_num, t.created_at",
                "transactions t LEFT JOIN users u ON u.user_id = t.user_id",
                "t.created_at",
                extra_where="t.type = 'income'",
            )
            items.extend(dict(r) for r in await conn.fetch(sql, *p))

        if "refund" in types_set:
            sql, p = _build(
                "'refund' AS event, t.user_id, t.title, t.description, "
                "t.amount, t.amount_num, t.created_at",
                "transactions t LEFT JOIN users u ON u.user_id = t.user_id",
                "t.created_at",
                extra_where="t.type IN ('refund', 'refund_pending')",
            )
            items.extend(dict(r) for r in await conn.fetch(sql, *p))

        if "registration" in types_set:
            sql, p = _build(
                "'registration' AS event, count(*) OVER () AS registration_total, u.user_id, "
                "u.event_name AS title, "
                "NULL::text AS description, NULL::text AS amount, "
                "NULL::numeric AS amount_num, u.created_at",
                "users u",
                "u.created_at",
                extra_where="u.is_deleted = FALSE",identity="u.event_name",
            )
            items.extend(dict(r) for r in await conn.fetch(sql, *p))

            # Keep the original account's registration on the timeline without
            # counting an archived identity as a new active registration.
            sql,p=_build(
                "'source_registration' AS event,u.user_id,orig.event_name AS title,"
                "'Исходный аккаунт до объединения' AS description,orig.created_at",
                "account_merges m JOIN users orig ON orig.user_id=m.source_id JOIN users u ON u.user_id=m.kept_id",
                "orig.created_at",identity="orig.event_name")
            items.extend(dict(r) for r in await conn.fetch(sql,*p))

        if "account_merge" in types_set:
            from stores import account_merge
            sql,p=_build(
                f"'account_merge' AS event,m.kept_id AS user_id,m.occurred_at AS created_at,{account_merge.EVENT_FIELDS}",
                "account_merges m JOIN users u ON u.user_id=m.kept_id LEFT JOIN users orig ON orig.user_id=m.source_id",
                "m.occurred_at",identity="m.event_name")
            for r in await conn.fetch(sql,*p):
                items.append(dict(r,title=account_merge.event_text(r),description="Инициатор ← присоединённый аккаунт"))

        if "device_add" in types_set:
            sql, p = _build(
                "'device_add' AS event, t.user_id, "
                "COALESCE(t.name, t.short_id) AS title, "
                "t.os AS description, NULL::text AS amount, "
                "NULL::numeric AS amount_num, t.created_at",
                "devices t LEFT JOIN users u ON u.user_id = t.user_id",
                "t.created_at",
            )
            items.extend(dict(r) for r in await conn.fetch(sql, *p))

        if "device_del" in types_set:
            sql, p = _build(
                "'device_del' AS event, t.user_id, "
                "COALESCE(t.name, t.short_id) AS title, "
                "t.os AS description, NULL::text AS amount, "
                "NULL::numeric AS amount_num, t.deleted_at AS created_at",
                "devices_history t LEFT JOIN users u ON u.user_id = t.user_id",
                "t.deleted_at",
            )
            items.extend(dict(r) for r in await conn.fetch(sql, *p))

    registration_total = next((r["registration_total"] for r in items if r["event"] == "registration"), 0)
    items.sort(key=lambda r: r["created_at"] or _dt.min.replace(tzinfo=UTC), reverse=True)
    items = items[:limit]
    out = []
    for r in items:
        ts = iso_utc(r["created_at"])
        out.append({
            "event": r["event"],
            "user_id": r.get("user_id"),
            "display_name": r.get("display_name") or "",
            "title": r.get("title") or "",
            "description": r.get("description") or "",
            "amount": r.get("amount"),
            "amount_num": float(r["amount_num"]) if r.get("amount_num") is not None else None,
            "ts": ts,
            "ts_iso": ts,
        })
    return {"status": "ok", "total": len(out), "registration_total": registration_total, "items": out,
            **meta, "since": s.isoformat(), "until": u.isoformat()}

@router.get("/api/dashboard")
async def api_dashboard(request: Request):
    """KPI-карточки для главной страницы админки."""
    if not _is_authed(request):
        return _need_login_json()
    from datetime import datetime as _dt, timedelta as _td
    now = utc_now()
    zone, meta = await browser_zone(request)
    today = now.astimezone(zone).date()
    d7, end = calendar_range(today - _td(days=6), today, zone)
    d30, _ = calendar_range(today - _td(days=29), today, zone)
    # A.2: исключаем test/family аккаунты из ВСЕЙ аналитики. _exu — для запросов по
    # users (без алиаса), _exsub — для payments/transactions/snapshots (подзапрос).
    _exu = users_store.analytics_exclude_sql("")
    _exsub = users_store.analytics_exclude_subquery("user_id")
    try:
        async with request.app.state.db.acquire() as conn:
            users_total = await conn.fetchval(
                f"SELECT COUNT(*) FROM users WHERE is_deleted = FALSE AND {_exu}"
            )
            users_tg = await conn.fetchval(
                f"SELECT COUNT(*) FROM users WHERE is_deleted = FALSE AND tg_id IS NOT NULL AND {_exu}"
            )
            users_email = await conn.fetchval(
                f"SELECT COUNT(*) FROM users WHERE is_deleted = FALSE AND email IS NOT NULL AND tg_id IS NULL AND {_exu}"
            )
            users_login = await conn.fetchval(
                f"SELECT COUNT(*) FROM users WHERE is_deleted = FALSE AND login IS NOT NULL AND tg_id IS NULL AND email IS NULL AND {_exu}"
            )
            # users_active_30d — «был хоть один income-транз за 30 дней».
            # Специально НЕ ограничиваем до payments: сюда попадают и
            # welcome-бонус, и рефералка — для метрики «сколько юзеров
            # проявляли активность» это ок (получить бонус тоже = активность).
            # Если понадобится «сколько платящих юзеров» — заведём отдельный
            # KPI из payments (см. эпик «Раздельная аналитика трат»).
            users_active_30d = await conn.fetchval(
                f"""SELECT COUNT(DISTINCT user_id) FROM transactions
                   WHERE created_at >= $1 AND created_at < $2 AND type = 'income' AND {_exsub}""",
                d30, end,
            )
            # Доход = реально пришедшие деньги. Источник правды — таблица
            # payments (туда пишет и Platega webhook, и админский endpoint
            # «Зачислить как пополнение» REG-045; welcome-бонусы, реферальные
            # начисления и admin SET-корректировки идут мимо payments —
            # только через transactions type='income'|'action', поэтому
            # ЗДЕСЬ их считать нельзя, иначе доход завышается на бонусы).
            income_7d = await conn.fetchval(
                f"""SELECT COALESCE(SUM(amount), 0)::float8 FROM payments
                   WHERE status = 'confirmed' AND provider IS DISTINCT FROM 'test'
                     AND COALESCE(completed_at, created_at) >= $1 AND COALESCE(completed_at, created_at) < $2
                     AND {_exsub}""",
                d7, end,
            )
            income_30d = await conn.fetchval(
                f"""SELECT COALESCE(SUM(amount), 0)::float8 FROM payments
                   WHERE status = 'confirmed' AND provider IS DISTINCT FROM 'test'
                     AND COALESCE(completed_at, created_at) >= $1 AND COALESCE(completed_at, created_at) < $2
                     AND {_exsub}""",
                d30, end,
            )
            pay_pending = await conn.fetchval(
                "SELECT COUNT(*) FROM payments WHERE status = 'pending'"
            )
            refund_pending = await conn.fetchval(
                "SELECT COUNT(*) FROM payments WHERE status = 'refund_pending'"
            )
            devices_active = await conn.fetchval("SELECT COUNT(*) FROM devices")
            devices_history = await conn.fetchval("SELECT COUNT(*) FROM devices_history")
            servers_total = await conn.fetchval("SELECT COUNT(*) FROM servers")
            servers_active = await conn.fetchval(
                "SELECT COUNT(*) FROM servers WHERE is_active = TRUE"
            )
            errors_24h = await conn.fetchval(
                "SELECT COUNT(*) FROM error_log WHERE ts >= $1 AND level = 'error'",
                now - _td(hours=24),
            ) if await conn.fetchval(
                "SELECT 1 FROM information_schema.tables WHERE table_name='error_log'"
            ) else 0
            traffic_total = await conn.fetchval(
                f"SELECT COALESCE(SUM(total_bytes), 0)::bigint FROM user_traffic_total "
                f"WHERE {_exsub}"
            ) or 0
            traffic_30d = await conn.fetchval(
                f"""SELECT COALESCE(SUM(delta_up_bytes + delta_down_bytes), 0)::bigint
                   FROM device_traffic_snapshots
                   WHERE captured_at >= $1 AND captured_at < $2 AND {_exsub}""",
                d30, end,
            ) or 0
            # A.1: разложение РАСХОДА за 30д на основной vs бонусный баланс. Только
            # строки с заполненным split (spent_from_main IS NOT NULL — т.е. с даты
            # внедрения A.1; старое не бэкфиллится). test/family исключены (_exsub).
            spend_row = await conn.fetchrow(
                f"""SELECT COALESCE(SUM(spent_from_main), 0)::float8  AS main_burn,
                          COALESCE(SUM(spent_from_bonus), 0)::float8 AS bonus_burn
                     FROM transactions
                    WHERE type = 'expense' AND created_at >= $1 AND created_at < $2
                      AND spent_from_main IS NOT NULL AND {_exsub}""",
                d30, end,
            )
            # Классификация по юзеру: «только бонусы» (халявщики) vs «платящие»
            # (тратили с основного). ARPU по платящим = main_burn / кол-во платящих.
            spend_users = await conn.fetchrow(
                f"""SELECT
                       COUNT(*) FILTER (WHERE m = 0 AND b > 0) AS bonus_only,
                       COUNT(*) FILTER (WHERE m > 0)           AS paying
                     FROM (
                       SELECT user_id,
                              SUM(spent_from_main)  AS m,
                              SUM(spent_from_bonus) AS b
                         FROM transactions
                        WHERE type = 'expense' AND created_at >= $1 AND created_at < $2
                          AND spent_from_main IS NOT NULL
                        GROUP BY user_id
                     ) t
                    WHERE {_exsub}""",
                d30, end,
            )
    except Exception as e:
        log.exception("/api/dashboard failed")
        return {"status": "error", "msg": str(e)}
    # A.1: сводка расхода bonus vs main за 30д + доля халявщиков + ARPU по платящим.
    main_burn = float(spend_row["main_burn"]) if spend_row else 0.0
    bonus_burn = float(spend_row["bonus_burn"]) if spend_row else 0.0
    bonus_only = int(spend_users["bonus_only"]) if spend_users else 0
    paying = int(spend_users["paying"]) if spend_users else 0
    classified = bonus_only + paying
    pct_on_bonus = round(100.0 * bonus_only / classified, 1) if classified else 0.0
    arpu_payers = round(main_burn / paying, 2) if paying else 0.0
    return {
        **meta,
        "status": "ok",
        "users": {"total": users_total, "tg": users_tg, "email": users_email,
                  "login": users_login, "active_30d": users_active_30d},
        "income": {"d7": float(income_7d or 0), "d30": float(income_30d or 0)},
        "payments": {"pending": pay_pending, "refund_pending": refund_pending},
        "devices": {"active": devices_active, "history": devices_history},
        "servers": {"total": servers_total, "active": servers_active},
        "traffic": {"total_bytes": int(traffic_total), "d30_bytes": int(traffic_30d)},
        "spend": {"main_burn_30d": main_burn, "bonus_burn_30d": bonus_burn,
                  "bonus_only_users": bonus_only, "paying_users": paying,
                  "pct_on_bonus": pct_on_bonus, "arpu_payers_30d": arpu_payers},
        "errors_24h": int(errors_24h or 0),
    }

@router.get("/api/dashboard/charts")
async def api_dashboard_charts(request: Request):
    """C.4 (roadmap): агрегаты по дням для Chart.js-графиков + топ-5.

    Три графика (последние 30 дней):
      - topups_by_day: сумма income-транзакций (пополнения).
      - traffic_by_day: SUM(delta_up_bytes + delta_down_bytes) из snapshots.
      - registrations_by_day: COUNT новых юзеров.
    Все ряды заполнены календарно (нет-транзакций-в-этот-день → 0),
    чтобы график не «сжимался» на пустых днях.

    Три топ-5:
      - top5_by_balance: (balance_main + balance_bonus) DESC.
      - top5_by_traffic: user_traffic_total.total_bytes DESC.
      - top5_by_topup: SUM(amount_num WHERE type='income') DESC.
    Display name резолвится по REG-040 (email > login > username > #short).
    is_deleted юзеры исключены.
    """
    if not _is_authed(request):
        return _need_login_json()
    from datetime import datetime as _dt, timedelta as _td
    zone, meta = await browser_zone(request)
    today = utc_now().astimezone(zone).date()
    since_date = today - _td(days=29)  # 30 календарных дней ВКЛЮЧАЯ сегодня
    start, end = calendar_range(since_date, today, zone)
    # A.2: исключаем test/family из всех рядов и топ-5. _exu — users без алиаса,
    # _exu_a — users под алиасом u, _exsub — payments/snapshots (подзапрос).
    _exu = users_store.analytics_exclude_sql("")
    _exu_a = users_store.analytics_exclude_sql("u")
    _exsub = users_store.analytics_exclude_subquery("user_id")

    try:
        async with request.app.state.db.acquire() as conn:
            # См. комментарий в api_dashboard про income_7d/income_30d.
            # График «Пополнения по дням» тоже строится из payments —
            # чтобы точно совпадать с виджетом «Доход» на дашборде.
            topup_rows = await conn.fetch(
                f"""SELECT (COALESCE(completed_at, created_at)
                              AT TIME ZONE $3::text)::date AS day,
                          COALESCE(SUM(amount), 0)::float8 AS amount
                     FROM payments
                    WHERE status = 'confirmed' AND provider IS DISTINCT FROM 'test'
                      AND COALESCE(completed_at, created_at) >= $1 AND COALESCE(completed_at, created_at) < $2
                      AND {_exsub}
                    GROUP BY day
                    ORDER BY day""",
                start, end, meta["effective_tz"],
            )
            traffic_rows = await conn.fetch(
                f"""SELECT (captured_at AT TIME ZONE $3::text)::date AS day,
                          COALESCE(SUM(delta_up_bytes), 0)::bigint AS up,
                          COALESCE(SUM(delta_down_bytes), 0)::bigint AS down
                     FROM device_traffic_snapshots
                    WHERE captured_at >= $1 AND captured_at < $2 AND {_exsub}
                    GROUP BY day
                    ORDER BY day""",
                start, end, meta["effective_tz"],
            )
            reg_rows = await conn.fetch(
                f"""SELECT (created_at AT TIME ZONE $3::text)::date AS day,
                          COUNT(*)::int AS cnt
                     FROM users
                    WHERE created_at >= $1 AND created_at < $2
                      AND is_deleted = FALSE
                      AND {_exu}
                    GROUP BY day
                    ORDER BY day""",
                start, end, meta["effective_tz"],
            )

            top_balance_rows = await conn.fetch(
                f"""SELECT u.user_id,
                          {_DISPLAY_NAME_SQL},
                          (u.balance_main + u.balance_bonus)::float8 AS value
                     FROM users u
                    WHERE u.is_deleted = FALSE
                      AND (u.balance_main + u.balance_bonus) > 0
                      AND {_exu_a}
                    ORDER BY value DESC
                    LIMIT 5"""
            )
            top_traffic_rows = await conn.fetch(
                f"""SELECT u.user_id,
                          {_DISPLAY_NAME_SQL},
                          COALESCE(t.total_bytes, 0)::bigint AS value
                     FROM users u
                     LEFT JOIN user_traffic_total t ON t.user_id = u.user_id
                    WHERE u.is_deleted = FALSE
                      AND COALESCE(t.total_bytes, 0) > 0
                      AND {_exu_a}
                    ORDER BY value DESC
                    LIMIT 5"""
            )
            # Топ по реальным пополнениям — тоже из payments, чтобы
            # ранжирование совпадало с виджетом «Доход» и не завышалось
            # welcome-бонусами / рефералкой. См. комментарий в api_dashboard.
            top_topup_rows = await conn.fetch(
                f"""SELECT u.user_id,
                          {_DISPLAY_NAME_SQL},
                          COALESCE(SUM(p.amount), 0)::float8 AS value
                     FROM users u
                     JOIN payments p
                       ON p.user_id = u.user_id
                      AND p.status = 'confirmed' AND p.provider IS DISTINCT FROM 'test'
                    WHERE u.is_deleted = FALSE
                      AND {_exu_a}
                    GROUP BY u.user_id, u.email, u.login, u.username, u.user_short
                    ORDER BY value DESC
                    LIMIT 5"""
            )
    except Exception as e:
        log.exception("/api/dashboard/charts failed")
        return {"status": "error", "msg": str(e)}

    # Календарное заполнение — иначе Chart.js «сжимает» пустые дни.
    days = [(since_date + _td(days=i)) for i in range(30)]
    labels = [d.isoformat() for d in days]

    topup_map = {r["day"]: float(r["amount"]) for r in topup_rows}
    traffic_up_map = {r["day"]: int(r["up"]) for r in traffic_rows}
    traffic_down_map = {r["day"]: int(r["down"]) for r in traffic_rows}
    reg_map = {r["day"]: int(r["cnt"]) for r in reg_rows}

    def _fmt_top(rows):
        return [
            {"user_id": int(r["user_id"]),
             "name": r["display_name"],
             "value": float(r["value"]) if isinstance(r["value"], float) else int(r["value"])}
            for r in rows
        ]

    return {
        **meta,
        "status": "ok",
        "labels": labels,
        "topups_by_day":         [round(topup_map.get(d, 0.0), 2) for d in days],
        "traffic_up_by_day":     [traffic_up_map.get(d, 0) for d in days],
        "traffic_down_by_day":   [traffic_down_map.get(d, 0) for d in days],
        "registrations_by_day":  [reg_map.get(d, 0) for d in days],
        "top5_by_balance":       _fmt_top(top_balance_rows),
        "top5_by_traffic":       _fmt_top(top_traffic_rows),
        "top5_by_topup":         _fmt_top(top_topup_rows),
    }

@router.get("/api/dashboard/traffic_preferences")
async def api_dashboard_traffic_preferences(request: Request):
    """П.10 v3 глобальная аналитика — только топ серверов.

    Per-inbound данных нет (3x-ui `clients/list` не отдаёт разбивку).
      • top_server: топ-1 сервер по SUM(delta) за 30 дней.
      • servers[]: полный ранкинг (топ-10).
    """
    if not _is_authed(request):
        return _need_login_json()
    from datetime import datetime as _dt, timedelta as _td
    zone, meta = await browser_zone(request)
    today = utc_now().astimezone(zone).date()
    since, end = calendar_range(today - _td(days=29), today, zone)

    async with request.app.state.db.acquire() as conn:
        server_rows = await conn.fetch(
            """SELECT s.id AS server_id, s.name,
                      COALESCE(SUM(dts.delta_up_bytes + dts.delta_down_bytes), 0)::bigint AS total
                 FROM servers s
            LEFT JOIN device_traffic_snapshots dts
                   ON dts.server_id = s.id AND dts.captured_at >= $1 AND dts.captured_at < $2
                GROUP BY s.id, s.name
                ORDER BY total DESC
                LIMIT 10""",
            since, end,
        )

    servers = [
        {"server_id":   int(r["server_id"]),
         "name":        r["name"] or f"#{r['server_id']}",
         "total_bytes": int(r["total"] or 0)}
        for r in server_rows
    ]
    return {
        **meta,
        "status":     "ok",
        "top_server": servers[0] if servers else None,
        "servers":    servers,
    }

@router.get("/api/traffic")
async def api_traffic(request: Request, scope: str = "user",
                       user_id: int | None = None,
                       device_id: str | None = None,
                       period: str = "month",
                       custom_from: str = "", custom_to: str = ""):
    """scope=user → суммарно по юзеру (нужен user_id)
       scope=device → по одному устройству (нужен device_id)
       scope=top → топ-20 юзеров по трафику за период
       Период: day|week|month|year|custom (+custom_from/to ISO)."""
    if not _is_authed(request):
        return _need_login_json()
    zone, meta = await browser_zone(request)
    try:
        since, until = _parse_period(period, custom_from, custom_to, zone)
    except (ValueError, OverflowError):
        return {"status": "error", "msg": "Проверьте выбранный период", **meta}
    async with request.app.state.db.acquire() as conn:
        if scope == "device" and device_id:
            data = await users_store.get_device_traffic_period(
                conn, device_id, since, until,
            )
            return {"status": "ok", **meta, "since": since.isoformat(),
                    "until": until.isoformat(), **data,
                    "total_human": users_store.format_bytes(data["total"])}
        if scope == "user" and user_id:
            data = await users_store.get_user_traffic_period(
                conn, int(user_id), since, until,
            )
            devices = await conn.fetch(
                """SELECT d.id, d.short_id, d.device_short, d.name, d.os,
                          COALESCE(SUM(s.delta_up_bytes), 0)::bigint AS up,
                          COALESCE(SUM(s.delta_down_bytes), 0)::bigint AS down
                   FROM devices d
                   LEFT JOIN device_traffic_snapshots s
                     ON s.device_id = d.id
                    AND s.captured_at >= $2 AND s.captured_at < $3
                   WHERE d.user_id = $1
                   GROUP BY d.id, d.short_id, d.device_short, d.name, d.os
                   ORDER BY (COALESCE(SUM(s.delta_up_bytes), 0)
                            + COALESCE(SUM(s.delta_down_bytes), 0)) DESC""",
                int(user_id), since, until,
            )
            return {"status": "ok", **meta, "since": since.isoformat(),
                    "until": until.isoformat(), **data,
                    "total_human": users_store.format_bytes(data["total"]),
                    "devices": [
                        {"id": d["id"], "short_id": d["device_short"] or d["short_id"],
                         "name": d["name"], "os": d["os"],
                         "up": int(d["up"]), "down": int(d["down"]),
                         "total": int(d["up"]) + int(d["down"]),
                         "total_human": users_store.format_bytes(int(d["up"]) + int(d["down"]))}
                        for d in devices
                    ]}
        # scope=top — топ юзеров за период (агрегируем напрямую по user_id).
        # A.2: test/family вне статистики (иначе семейный аккаунт возглавит топ трафика).
        rows = await conn.fetch(
            f"""SELECT u.user_id, u.username, u.email,
                      COALESCE(SUM(s.delta_up_bytes), 0)::bigint AS up,
                      COALESCE(SUM(s.delta_down_bytes), 0)::bigint AS down
               FROM users u
               JOIN device_traffic_snapshots s ON s.user_id = u.user_id
               WHERE s.captured_at >= $1 AND s.captured_at < $2
                 AND u.is_deleted = FALSE
                 AND {users_store.analytics_exclude_sql("u")}
               GROUP BY u.user_id, u.username, u.email
               ORDER BY (COALESCE(SUM(s.delta_up_bytes), 0)
                        + COALESCE(SUM(s.delta_down_bytes), 0)) DESC
               LIMIT 20""",
            since, until,
        )
        return {"status": "ok", **meta, "since": since.isoformat(),
                "until": until.isoformat(),
                "top": [
                    {"user_id": r["user_id"],
                     "username": r["username"] or r["email"] or f"id{r['user_id']}",
                     "up": int(r["up"]), "down": int(r["down"]),
                     "total": int(r["up"]) + int(r["down"]),
                     "total_human": users_store.format_bytes(int(r["up"]) + int(r["down"]))}
                    for r in rows
                ]}

@router.get("/api/config/files")
async def api_config_files(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    return {"status": "ok", "files": config_files.list_files()}

@router.get("/api/config/file")
async def api_config_file_read(request: Request, name: str):
    if not _is_authed(request):
        return _need_login_json()
    from stores import project_settings as project
    if name in project.FILES:
        return {"status":"error","form":project.FILES[name],"msg":"Откройте связанную форму."}
    try:
        import asyncio, json
        raw = await asyncio.to_thread(config_files.read_file,name)
        if name=="business_settings.json" and raw:
            raw=json.dumps({k:v for k,v in json.loads(raw).items() if k not in project.RESERVED},
                           ensure_ascii=False,indent=2)
        return {"status":"ok","content":raw}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.post("/api/config/file/save")
async def api_config_file_save(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    try:
        # save_file_and_invalidate — публикует Redis-invalidate для
        # business_settings.json, чтобы все процессы hot-reload'нулись.
        res = await config_files.save_file_and_invalidate(
            data["name"], data.get("content", "")
        )
        return {"status": "ok", **res}
    except Exception as e:
        return {"status": "error", "msg": str(e)}

@router.get("/api/xray_retry")
async def api_xray_retry(request: Request, limit: int = 200):
    """Sprint 4.A: список pending xray-операций + статистика."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        stats = await xray_retry.get_stats(conn)
        items = await xray_retry.get_recent(conn, limit=limit)
    return {"status": "ok", "stats": stats, "items": items}

@router.post("/api/xray_retry/reconcile")
async def api_xray_retry_reconcile(request: Request):
    """Sprint 4.A.5: ручной запуск reconcile DB↔xray (обычно раз в 6ч
    через arq cron). Полезно после крупных правок (массовый delete,
    миграция, ручная чистка через 3xui UI) — сразу же увидим diff в
    pending_ops."""
    if not _is_authed(request):
        return _need_login_json()
    import time as _t
    from panel import xray_reconcile

    started = _t.monotonic()
    try:
        async with request.app.state.db.acquire() as conn:
            stats = await xray_reconcile.reconcile(conn)
            await audit_log.log_action(
                conn, audit_log.admin_who(request),
                "xray_retry.reconcile", details=stats,
            )
        elapsed = _t.monotonic() - started
        return {"status": "ok", "elapsed_s": round(elapsed, 2), **stats}
    except Exception as e:
        return {"status": "error", "msg": f"{type(e).__name__}: {e}"}

@router.post("/api/xray_retry/revive")
async def api_xray_retry_revive(request: Request):
    """Sprint 4.A: достать dead-letter обратно в очередь (attempts=0,
    scheduled_at=NOW). Для случая когда админ починил сервер."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    op_id = int(data.get("id", 0))
    if not op_id:
        return {"status": "error", "msg": "Нужен id"}
    async with request.app.state.db.acquire() as conn:
        await conn.execute(
            """UPDATE xray_pending_ops
               SET dead = FALSE, attempts = 0, last_error = NULL, scheduled_at = NOW()
               WHERE id = $1""",
            op_id,
        )
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "xray_retry.revive", target=f"op_id={op_id}",
        )
    return {"status": "ok"}

@router.post("/api/xray_retry/cancel")
async def api_xray_retry_cancel(request: Request):
    """Sprint 4.A: удалить pending-задачу (когда уверены, что повтор не
    нужен — например, юзер был удалён)."""
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    op_id = int(data.get("id", 0))
    if not op_id:
        return {"status": "error", "msg": "Нужен id"}
    async with request.app.state.db.acquire() as conn:
        await conn.execute("DELETE FROM xray_pending_ops WHERE id = $1", op_id)
        await audit_log.log_action(
            conn, audit_log.admin_who(request),
            "xray_retry.cancel", target=f"op_id={op_id}",
        )
    return {"status": "ok"}

@router.get("/api/audit")
async def api_audit(request: Request, action_prefix: str = "", limit: int = 200):
    """Sprint 5.A: последние N записей audit_log с опциональным фильтром
    по префиксу action ('user.' → user.delete.hard + user.balance + ...)."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        items = await audit_log.get_recent(
            conn, limit=limit,
            action_prefix=action_prefix.strip() or None,
        )
    return {"status": "ok", "items": items}

@router.get("/api/errors")
async def api_errors(request: Request, level: str = "all"):
    if not _is_authed(request):
        return _need_login_json()
    errors = await error_log.get_recent_errors(level=level, limit=300)
    last24 = await error_log.count_errors_since(24)
    return {"status": "ok", "errors": errors, "last24": last24}

@router.post("/api/errors/clear")
async def api_errors_clear(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    await error_log.clear_errors()
    return {"status": "ok"}

@router.get("/api/telemetry")
async def api_telemetry(request: Request, sub_id: str = "", limit: int = 500,
                        mode: str = "by_app"):
    """Этап исследования: телеметрия /sub в трёх режимах.
      • by_app — сводка по приложениям/ОС (схлопнутые дубли, гл. вопрос ТЗ)
      • by_sub — сводка по подпискам/устройствам (запросы, uniq IP/UA → шеринг)
      • raw    — сырая лента (UA/IP/URL/заголовки), опц. фильтр по sub_id
    """
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        if mode == "by_sub":
            items = await telemetry_store.get_by_sub(conn, limit=limit)
        elif mode == "hwid":
            items = await telemetry_store.get_hwid_summary(conn, limit=limit)
        elif mode == "raw":
            items = await telemetry_store.get_recent(
                conn, limit=limit, sub_id=sub_id.strip() or None,
            )
        else:
            mode = "by_app"
            items = await telemetry_store.get_by_app(conn, limit=limit)
        total = await telemetry_store.count(conn)
    return {"status": "ok", "mode": mode, "items": items, "total": total,
            "enabled": config.SUB_TELEMETRY_ENABLED}

@router.get("/api/telemetry/export")
async def api_telemetry_export(request: Request, sub_id: str = ""):
    """Выгрузка сырья телеметрии в CSV (Excel-совместимый: BOM + ';'-разделитель).
    Опциональный фильтр по sub_id. Для удобной фильтрации/сводных в Excel."""
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        rows = await telemetry_store.export_rows(conn, sub_id=sub_id.strip() or None)
    buf = io.StringIO()
    buf.write(chr(0xFEFF))  # BOM — чтобы Excel открыл UTF-8 без крякозябр
    w = csv.writer(buf, delimiter=";")
    w.writerow(["date_utc", "sub_id", "ip", "user_agent", "url", "raw_headers"])
    for r in rows:
        w.writerow([
            iso_utc(r["ts"]), r["sub_id"], r.get("ip") or "", r.get("user_agent") or "",
            r.get("url") or "", r.get("raw_headers") or "",
        ])
    return Response(content=buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=siha_telemetry.csv"})

@router.post("/api/telemetry/clear")
async def api_telemetry_clear(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    async with request.app.state.db.acquire() as conn:
        await telemetry_store.clear(conn)
    return {"status": "ok"}

@router.get("/api/system/status")
async def api_system_status(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    return {"status": "ok",
            "sihaweb": system_control.service_status("sihaweb"),
            "sihabot": system_control.service_status("sihabot")}

@router.post("/api/system/restart")
async def api_system_restart(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    data = await request.json()
    ok, m = system_control.restart_service(data.get("service", ""))
    return {"status": "ok" if ok else "error", "msg": m}

@router.get("/api/system/metrics")
async def api_system_metrics(request: Request):
    """CPU / RAM / disk / net-скорость хоста через psutil.
    Фронт poll'ит каждые 5 сек, вычисленная скорость — средняя за интервал
    между двумя запросами.

    Если psutil не установлен — возвращаем status=error с install-подсказкой,
    UI гейтит блок через if(j.status==='ok'). Прод: pip install psutil==6.1.0.
    """
    if not _is_authed(request):
        return _need_login_json()
    try:
        import psutil
    except ImportError:
        return {"status": "error",
                "msg": "psutil не установлен (pip install psutil==6.1.0)"}
    global _sys_net_last
    now = _time_mod.monotonic()
    net = psutil.net_io_counters()
    if _sys_net_last:
        dt = max(0.001, now - _sys_net_last["t"])
        net_in_bps = max(0, (net.bytes_recv - _sys_net_last["recv"]) / dt)
        net_out_bps = max(0, (net.bytes_sent - _sys_net_last["sent"]) / dt)
    else:
        net_in_bps = 0.0
        net_out_bps = 0.0
    _sys_net_last = {"t": now, "recv": int(net.bytes_recv),
                     "sent": int(net.bytes_sent)}
    # psutil.cpu_percent(interval=None) — non-blocking, возвращает среднее
    # с прошлого вызова. Первый вызов после старта даст 0.0, дальше корректно.
    cpu_pct = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    try:
        load_avg = list(psutil.getloadavg())  # 1/5/15 мин
    except (AttributeError, OSError):
        load_avg = [0.0, 0.0, 0.0]
    return {
        "status": "ok",
        "cpu": {
            "percent": float(cpu_pct),
            "cores_physical": psutil.cpu_count(logical=False) or 0,
            "cores_logical":  psutil.cpu_count(logical=True) or 0,
            "load_1":  round(load_avg[0], 2),
            "load_5":  round(load_avg[1], 2),
            "load_15": round(load_avg[2], 2),
        },
        "ram": {
            "total": int(ram.total),
            "used":  int(ram.used),
            "percent": float(ram.percent),
        },
        "disk": {
            "total": int(disk.total),
            "used":  int(disk.used),
            "percent": float(disk.percent),
        },
        "net": {
            "in_bps":  int(net_in_bps),
            "out_bps": int(net_out_bps),
        },
    }

