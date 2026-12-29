"""Квоты подписок на фиксированный срок. Один счётчик на подписку для всех её серверов."""
from datetime import timedelta

from stores import bypass, users_store


def base_limit(row):
    return bypass.tier_quota_gb(row["user_count"], users_store._parse_price_tiers(row["quota_tiers"]),
                                row["data_quota_gb"])


def progress(row):
    base = base_limit(row)
    if not base:
        return None  # остаток бонуса не превращает безлимит в конечную квоту
    total = bypass.effective_quota_gb(base, row["bonus"])
    return bypass.quota_progress(row["term_used_bytes"], total)


async def account(conn, device_ids=None):
    """После сбора снимков. Вызывается внутри транзакции. Не сбрасывает статистику.

    Дельты уже учитывают сбросы панелей. Храним итог отдельно от архива снимков,
    чтобы очистка старых снимков не вернула трафик на длинных тарифах.
    """
    rows = await conn.fetch("""
        SELECT d.id, d.user_id, d.user_count, d.term_blocked, d.is_paused, d.term_used_bytes,
               d.term_period_start, d.term_snapshot_id, d.data_quota_gb_bonus AS bonus,
               CASE WHEN a.id IS NULL THEN p.data_quota_gb ELSE a.quota_gb END data_quota_gb,
               CASE WHEN a.id IS NULL THEN p.quota_tiers END quota_tiers,
               p.duration_days, a.id AS managed,
               greatest(d.activated_at, d.plan_changed_at) AS started,
               now() AS current_utc,
               NOT u.subscription_stopped AND (d.expires_at IS NULL OR d.expires_at > now()) AS can_resume
          FROM devices d JOIN plans p ON p.id=d.plan_id JOIN users u ON u.user_id=d.user_id
          LEFT JOIN subscriptions sub ON sub.device_id=d.id
          LEFT JOIN subscription_periods a ON a.id=sub.active_period_id
         WHERE p.billing_period='term' AND NOT coalesce(sub.slot_mode,false) AND d.activated_at IS NOT NULL
           AND ($1::text[] IS NULL OR d.id=ANY($1))
           AND (sub.id IS NULL OR (a.starts_at<=statement_timestamp() AND statement_timestamp()<a.ends_at))
           AND (p.data_quota_gb > 0 OR p.quota_tiers IS NOT NULL OR d.term_period_start IS NOT NULL)
         ORDER BY d.id FOR UPDATE OF d
    """,device_ids)
    # Один запрос на все подписки. При пропуске нескольких сроков перенос
    # бонуса считаем отдельно по каждому, включая сроки без трафика.
    deltas = {}
    if rows:
        records = await conn.fetch("""
            SELECT d.id, max(s.id) AS last_id, sum(s.delta_up_bytes+s.delta_down_bytes)::bigint AS bytes,
                   CASE WHEN sub.id IS NOT NULL THEN 0 ELSE floor(extract(epoch FROM s.captured_at - a.start_at) /
                         (86400::numeric * p.duration_days))::bigint END AS period
              FROM devices d JOIN plans p ON p.id=d.plan_id
              LEFT JOIN subscriptions sub ON sub.device_id=d.id
              CROSS JOIN LATERAL (SELECT greatest(d.term_period_start,
                   d.activated_at, d.plan_changed_at) AS start_at) a
              JOIN device_traffic_snapshots s ON s.device_id=d.id
               AND s.id > d.term_snapshot_id AND s.captured_at >= a.start_at
               AND s.captured_at <= statement_timestamp()
             WHERE d.id=ANY($1::text[])
             GROUP BY d.id, period ORDER BY d.id, period
        """, [r["id"] for r in rows])
        for record in records:
            deltas.setdefault(record["id"], []).append(record)
    updates, transitions = [], []
    for row in rows:
        base = base_limit(row)
        start = row["term_period_start"]
        cursor, used, bonus = row["term_snapshot_id"], row["term_used_bytes"], row["bonus"]
        if row.get("managed"):
            # Never reset on a tier change. Only _apply_period starts a new counter.
            for delta in deltas.get(row["id"], []):
                used += delta["bytes"]
                cursor = max(cursor, delta["last_id"])
        elif not base:
            if start is None and not row["term_blocked"]:
                continue
            start, cursor, used = None, 0, 0
        else:
            if start is None or start < row["started"]:
                start, cursor, used = row["started"], 0, 0
            # Интервалы [начало, конец). Снимок на границе принадлежит новому сроку.
            periods = max(0, (row["current_utc"] - start).days // row["duration_days"])
            current = 0
            for delta in deltas.get(row["id"], []):
                if delta["period"] > current:
                    bonus = bypass.carry_bonus_gb(used // (1024 ** 3), base, bonus)
                    current, used = delta["period"], 0
                used += delta["bytes"]
                cursor = max(cursor, delta["last_id"])
            if periods > current:
                bonus = bypass.carry_bonus_gb(used // (1024 ** 3), base, bonus)
                used = 0
            start += timedelta(days=periods * row["duration_days"])
        limit = bypass.quota_bytes(bypass.effective_quota_gb(base, bonus)) if base else 0
        exhausted = bool(limit and used >= limit)
        # Не снимаем чужую паузу, глобальную блокировку или истечение срока.
        blocked = exhausted and (row["term_blocked"] or not row["is_paused"])
        paused = row["is_paused"]
        if blocked:
            paused = True
        elif row["term_blocked"] and row["can_resume"]:
            paused = False
        if paused != row["is_paused"]:
            transitions.append((row["user_id"], row["id"], paused))
        if (start, cursor, used, bonus, blocked, paused) != (
                row["term_period_start"], row["term_snapshot_id"], row["term_used_bytes"],
                row["bonus"], row["term_blocked"], row["is_paused"]):
            updates.append((row["id"], start, cursor, used, bonus, blocked, paused))
    await conn.executemany("""
        UPDATE devices SET term_period_start=$2, term_snapshot_id=$3, term_used_bytes=$4,
                           data_quota_gb_bonus=$5, term_blocked=$6, is_paused=$7
         WHERE id=$1
    """, updates)
    if transitions:
        await conn.execute("""
            UPDATE subscriptions SET revision=revision+1,sync_state='pending',sync_at=now(),
                sync_attempts=0 WHERE device_id=ANY($1::text[])
        """,[r[1] for r in transitions])
    return transitions


async def reconcile(pool):
    from stores import device_service, sub_cache
    async with pool.acquire() as conn:
        async with conn.transaction():
            transitions = await account(conn)
        managed = set()
        if transitions:
            managed = {r[0] for r in await conn.fetch(
                "SELECT device_id FROM subscriptions WHERE device_id=ANY($1::text[])",[r[1] for r in transitions])}
        for user_id, device_id, paused in transitions:
            if device_id in managed:
                continue
            await sub_cache.invalidate_device(device_id)
            await device_service.enqueue_resume_xray(
                conn, user_id, disable_device_ids=[device_id] if paused else [],
                enable_device_ids=[] if paused else [device_id])
