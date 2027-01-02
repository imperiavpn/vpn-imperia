"""Transactional access grants. No provider, panel or Redis I/O inside a transaction."""
import json
from decimal import Decimal
from uuid import UUID

from core import db
from stores import pricing, server_store, users_store
from stores.pricing import Invalid


def encode(value):
    return json.dumps(value, default=str, ensure_ascii=False)


def unpack(value):
    return json.loads(value, parse_float=Decimal) if isinstance(value, str) else value


async def audit(conn, actor, action, target, details):
    # Mandatory part of the grant. An audit failure must abort the transaction.
    await conn.execute("""
        INSERT INTO audit_log(who,action,target,details) VALUES($1,$2,$3,$4::jsonb)
    """, actor, action, target, encode(details))


async def offer(conn, plan_id, *, trial=False):
    if trial:
        cfg = await conn.fetchrow("""
            SELECT trial_days,trial_price,trial_devices,
                ARRAY(SELECT pool_id FROM trial_pools WHERE trial_id=1 ORDER BY pool_id) pools
            FROM billing_settings WHERE id=1 AND trial_enabled FOR SHARE
        """)
        if not cfg:
            raise Invalid("Пробный доступ выключен.")
        return dict(name="Пробный доступ", days=cfg["trial_days"], pools=cfg["pools"],
                    prices={str(cfg["trial_devices"]): str(cfg["trial_price"])},
                    quotas={}, quota=None, tickets=0)
    row = await conn.fetchrow("""
        SELECT name, duration_days, price_tiers, quota_tiers, data_quota_gb, base_tickets,
               ARRAY(SELECT pool_id FROM plan_pools WHERE plan_id=p.id ORDER BY pool_id) pools
        FROM plans p WHERE id=$1 AND is_active AND billing_period='term' FOR SHARE
    """, plan_id)
    if not row or not row["duration_days"] or not row["price_tiers"]:
        raise Invalid("Доступный тариф на фиксированный срок не найден.")
    return dict(name=row["name"], days=row["duration_days"], pools=row["pools"],
                prices=unpack(row["price_tiers"]), quotas=unpack(row["quota_tiers"]) or {},
                quota=row["data_quota_gb"], tickets=row["base_tickets"])


async def overview(conn, uid):
    user = await conn.fetchrow("""
        SELECT user_id,username,login,trial_granted FROM users
        WHERE user_id=$1 AND NOT coalesce(is_deleted,false)
    """, uid)
    if not user:
        raise Invalid("Пользователь не найден.")
    rows = await conn.fetch("""
        SELECT s.id,s.plan_id,s.is_trial,s.next_tier,s.paid_until,s.revision,
               (SELECT jsonb_agg(jsonb_build_object(
                    'key',encode(sha256(convert_to(h.hwid,'UTF8')),'hex'),
                    'name',coalesce(nullif(h.device_model,''),nullif(h.device_os,''),'Устройство'))
                    ORDER BY h.first_seen,h.hwid) FROM device_hwids h WHERE h.device_id=d.id) slots,
               (SELECT last.tier FROM subscription_periods last
                WHERE last.subscription_id=s.id ORDER BY last.starts_at DESC LIMIT 1) last_tier,
               s.sync_state,s.sync_errors,p.starts_at,p.ends_at,p.tier,p.price,
               p.quota_gb,p.terms,d.device_short,d.term_used_bytes,
               d.term_blocked,d.is_paused, s.paid_until<=now() expired
        FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
             JOIN devices d ON d.id=s.device_id
        WHERE s.user_id=$1 ORDER BY s.id DESC
    """, uid)
    # Older standalone tariff installations do not yet have the HWID schema.
    usage={}
    if rows and await conn.fetchval("SELECT to_regclass('subscription_meter') IS NOT NULL"):
        usage={r["sid"]:r for r in await conn.fetch("""
            SELECT sid,uploaded+downloaded AS used,cap,exhausted FROM subscription_meter
            WHERE sid=ANY($1::bigint[])""",[r["id"] for r in rows],timeout=3)}
    items = []
    for r in rows:
        item = dict(r)
        if (meter:=usage.get(item["id"])) is not None:
            item.update(terms_monthly=True,term_used_bytes=meter["used"],
                        quota_gb=meter["cap"]/1024**3,term_blocked=item["term_blocked"] or meter["exhausted"])
        terms = unpack(item.pop("terms"))
        item.update(slots=unpack(item["slots"]) or [],name=terms["name"], tiers=sorted(map(int,terms["prices"])),
                    pools=terms["pools"],sync_errors=unpack(item["sync_errors"]))
        for key in ("paid_until","starts_at","ends_at"):
            item[key] = item[key].isoformat()
        items.append(item)
    return dict(user=dict(user), items=items)


async def _locked(conn, uid, sid):
    row = await conn.fetchrow("""
        SELECT s.*,p.starts_at,p.ends_at,p.tier,p.terms,d.term_blocked,d.is_paused
        FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
             JOIN devices d ON d.id=s.device_id
        WHERE s.id=$1 AND s.user_id=$2 FOR UPDATE OF s,d
    """, sid, uid)
    if not row:
        raise Invalid("Подписка не найдена у этого пользователя.")
    return row


def upgrade_terms(paid, tier, prices, quotas=None):
    """Keep the original ladder. Extend it only by the newly selected tier."""
    key = str(tier)
    if key in paid["prices"]:
        return paid
    if key not in prices:
        raise Invalid("Такого лимита устройств нет в тарифе.")
    updated = dict(paid, prices={**paid["prices"], key: prices[key]})
    if quotas and key in quotas:
        updated["quotas"] = {**paid["quotas"], key: quotas[key]}
    return updated


def renewal_tier(sub, previous, requested):
    scheduled = sub["next_tier"] or previous
    if requested is None or requested == scheduled:
        return scheduled
    if sub["next_tier"]:
        raise Invalid("Сначала отмените отложенное снижение лимита.")
    if requested <= sub["tier"] or requested < previous:
        raise Invalid("Для снижения лимита выберите устройства, которые хотите оставить.")
    return requested


async def _upgrade_quote(conn, sub, tier):
    policy = await conn.fetchrow("""
        SELECT upgrade_proration_unit, upgrade_proration_rounding, clock_timestamp() AS at
        FROM billing_settings WHERE id=1 FOR SHARE
    """)
    if not policy:
        raise Invalid("Не найдены настройки биллинга для расчёта доплаты.")
    unit = policy["upgrade_proration_unit"]
    rounding = policy["upgrade_proration_rounding"]
    amount = pricing.upgrade(unpack(sub["terms"]), sub["tier"], tier, sub["starts_at"],
                             sub["ends_at"], policy["at"], unit=unit, rounding=rounding)
    return amount, {"unit": unit, "rounding": rounding, "at": policy["at"].isoformat()}


async def quote(conn, uid, sid, tier):
    async with conn.transaction():
        s = await _locked(conn, uid, sid)
        if s["is_trial"]:
            raise Invalid("У пробного доступа фиксированный лимит.")
        amount, policy = await _upgrade_quote(conn, s, tier)
        return {"amount": str(amount), "revision": s["revision"], **policy,
                "until": s["ends_at"].isoformat()}


async def _new_device(conn, uid, plan_id, terms, tier, start, end, os):
    from stores.device_service import _gen_unique_device_id
    did = await _gen_unique_device_id(conn)
    short = await users_store.allocate_device_short(conn, uid)
    owner = await users_store.ensure_user_short(conn, uid)
    await conn.execute("""
        INSERT INTO devices(id,short_id,device_short,user_id,plan_id,name,os,panel_email,
            user_count,activated_at,plan_changed_at,expires_at,auto_renew,delete_on_expiry,
            assigned_server_ids,synced_server_ids,term_period_start)
        VALUES($1,$2::text,$2::text,$3,$4,$5,$6,$7,$8,$9,$9,$10,false,false,'{}','{}',$9)
    """, did,short,uid,plan_id,terms["name"],os,users_store.email_for_device(owner,short),
        tier,start,end)
    sid = await conn.fetchval("""
        INSERT INTO subscriptions(device_id,user_id,plan_id,is_trial,paid_until,
                                  transition_at,sync_state,sync_at)
        VALUES($1,$2,$3,$4,$5,$5,'pending',now()) RETURNING id
    """, did,uid,plan_id,plan_id is None,end)
    return sid, did


async def _add_period(conn, sid, terms, start, end, tier, source):
    pid = await conn.fetchval("""
        INSERT INTO subscription_periods(subscription_id,starts_at,ends_at,tier,price,
                                         quota_gb,terms,source)
        VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8) RETURNING id
    """, sid,start,end,tier,pricing.tier_price(terms,tier),pricing.quota(terms,tier),
        encode(terms),source)
    await conn.execute("""
        INSERT INTO subscription_period_pools(period_id,pool_id) SELECT $1,unnest($2::int[])
    """,pid,terms["pools"])
    return pid


async def _apply_period(conn, sid, did, pid, tier, start, end, unpause, keep=None):
    from stores.hwid_connections import resize_term_slots
    await resize_term_slots(conn, sid, did, tier,keep=keep)
    await conn.execute("""
        UPDATE devices SET user_count=$2,expires_at=$3,term_period_start=$4,
            term_used_bytes=0,term_snapshot_id=0,term_blocked=false,
            is_paused=CASE WHEN $5 THEN false ELSE is_paused END,
            paused_at=CASE WHEN $5 THEN NULL ELSE paused_at END, key_string=NULL
        WHERE id=$1
    """, did,tier,end,start,unpause)
    await conn.execute("""
        UPDATE subscriptions SET active_period_id=$2,transition_at=$3,expiry_pause=false,lifeline_archived_at=NULL,
               sync_state='pending',sync_at=now(),sync_attempts=0,sync_errors='{}',
               revision=revision+1 WHERE id=$1
    """,sid,pid,end)


async def advance(conn, sid, now):
    """Lock subscriptions before devices. Never roll over to an unpaid period."""
    s = await conn.fetchrow("SELECT * FROM subscriptions WHERE id=$1 FOR UPDATE",sid)
    if not s or not s["transition_at"] or s["transition_at"] > now:
        return
    did = s["device_id"]
    d = await conn.fetchrow("SELECT term_blocked,is_paused FROM devices WHERE id=$1 FOR UPDATE",did)
    p = await conn.fetchrow("""
        SELECT * FROM subscription_periods WHERE subscription_id=$1 AND starts_at<=$2
        AND ends_at>$2 ORDER BY starts_at DESC LIMIT 1
    """,sid,now)
    if p:
        await _apply_period(conn,sid,did,p["id"],p["tier"],p["starts_at"],p["ends_at"],
                            s["expiry_pause"] or d["term_blocked"],unpack(p["terms"]).get("keep"))
    else:
        await conn.execute("UPDATE devices SET is_paused=true,key_string=NULL WHERE id=$1",did)
        await conn.execute("""
            UPDATE subscriptions SET transition_at=NULL,expiry_pause=$2,sync_state='pending',
                sync_at=now(),sync_attempts=0,revision=revision+1 WHERE id=$1
        """,sid,not d["is_paused"] or d["term_blocked"])
    await audit(conn,"system","subscription.transition",f"subscription={sid}",
                {"period":p["id"] if p else None,"expired":not p})


async def execute(conn, *, uid, operation, actor, request_id, plan_id=None, sid=None,
                  tier=None, revision=None, os="any", gift_days=None, gift_until=None,
                  settlement=None, keep=None, snapshot=None, policy=None):
    """Called by trusted server handlers only. Settlement is internal, never HTTP input."""
    req = UUID(str(request_id))
    params = dict(uid=uid,plan_id=plan_id,sid=sid,tier=tier,revision=revision,keep=keep,
                  gift_days=gift_days,gift_until=gift_until.isoformat() if gift_until else None)
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='3s'")
        await db.lock_user(conn,uid)
        prior = await conn.fetchrow("SELECT * FROM subscription_actions WHERE request_id=$1",req)
        if prior:
            if (prior["actor"],prior["operation"],unpack(prior["params"])) != (actor,operation,params):
                raise Invalid("Идентификатор действия уже использован для других параметров.")
            return unpack(prior["result"])
        account = await conn.fetchrow("""
            SELECT trial_granted,is_deleted,is_frozen,is_chargeback_banned,subscription_stopped
            FROM users WHERE user_id=$1 FOR UPDATE
        """,uid)
        if not account or account["is_deleted"]:
            raise Invalid("Пользователь не найден.")
        if account["is_frozen"] or account["is_chargeback_banned"] or account["subscription_stopped"]:
            raise Invalid("Проверьте блокировку или остановку подписок пользователя.")
        now = await conn.fetchval("SELECT clock_timestamp()")
        if sid is not None:
            if not await conn.fetchval(
                    "SELECT 1 FROM subscriptions WHERE id=$1 AND user_id=$2 FOR UPDATE",sid,uid):
                raise Invalid("Подписка не найдена у этого пользователя.")
            await advance(conn,sid,now)
            sub = await _locked(conn,uid,sid)
            if revision is not None and revision != sub["revision"]:
                raise Invalid("Подписка изменилась. Обновите данные и повторите расчёт.")
            if sub["is_trial"]:
                raise Invalid("Пробный доступ выдаётся однократно без продления.")
            if plan_id is not None and sub["plan_id"] != plan_id:
                raise Invalid("Этот код выдан для другого тарифа.")
            plan_id = sub["plan_id"]
            did = sub["device_id"]
        else:
            sub = None

        if operation in ("grant","renew","trial","gift"):
            trial = operation == "trial"
            if (operation=="renew" and not sub) or (operation in ("grant","trial") and sub):
                raise Invalid("Проверьте вид операции.")
            if trial:
                plan_id = None
                if account["trial_granted"] or await conn.fetchval(
                        "SELECT 1 FROM trial_claims WHERE user_id=$1",uid):
                    raise Invalid("Пробный доступ уже был получен.")
            terms = snapshot or await offer(conn,plan_id,trial=trial)
            if trial:
                tier = int(next(iter(terms["prices"])))
            elif sub:
                if operation=="gift" and tier and tier != sub["tier"]:
                    raise Invalid("Для продления выберите подписку с тем же лимитом устройств.")
                previous = await conn.fetchval("""
                    SELECT tier FROM subscription_periods WHERE subscription_id=$1
                    ORDER BY starts_at DESC LIMIT 1
                """,sid)
                tier = sub["tier"] if operation=="gift" else renewal_tier(sub, previous, tier)
                if operation=="renew" and sub["next_keep"]:
                    terms["keep"] = list(sub["next_keep"])
            elif tier is None:
                tier = min(map(int,terms["prices"]))
            amount = pricing.tier_price(terms,tier)
            if trial and amount and settlement is None:
                raise Invalid("Пробный доступ платный. Требуется подтверждённая оплата.")
            if settlement is not None and Decimal(settlement) != amount:
                raise Invalid("Сумма оплаты не совпала с ценой.")
            if not terms["pools"]:
                raise Invalid("Выберите пулы для выдачи доступа.")
            if not await server_store.resolve_servers_for_plan(conn,plan_id or 0,pool_ids=terms["pools"]):
                raise Invalid("В выбранных пулах нет доступных серверов.")
            start = max(sub["paid_until"], now) if sub else now
            end = gift_until or pricing.period_end(start,gift_days or terms["days"])
            if end <= start:
                raise Invalid("Срок подарка не продлевает эту подписку.")
            if not sub:
                sid,did = await _new_device(conn,uid,plan_id,terms,tier,start,end,os)
            pid = await _add_period(conn,sid,terms,start,end,tier,operation)
            await conn.execute("""
                UPDATE subscriptions SET paid_until=$2,
                    next_tier=CASE WHEN $3 THEN next_tier END,
                    next_keep=CASE WHEN $3 THEN next_keep END,revision=revision+1 WHERE id=$1
            """,sid,end,operation=="gift")
            if start == now:
                await _apply_period(conn,sid,did,pid,tier,start,end,
                                    not sub or sub["expiry_pause"] or sub["term_blocked"],terms.get("keep"))
            if trial:
                await conn.execute("INSERT INTO trial_claims(user_id,subscription_id) VALUES($1,$2)",uid,sid)
                await conn.execute("UPDATE users SET trial_granted=true WHERE user_id=$1",uid)
            result = dict(id=sid,tier=tier,start=start.isoformat(),until=end.isoformat(),
                          price=str(amount),days=terms["days"],scheduled=start>now)
        elif operation in ("upgrade","down","cancel_down") and sub:
            terms = unpack(sub["terms"])
            if operation=="upgrade":
                if snapshot is not None and policy and settlement is not None:
                    if policy["end"] != sub["ends_at"].isoformat() or not sub["tier"] < tier or now>=sub["ends_at"]:
                        raise Invalid("Зафиксированный апгрейд больше не применим.")
                    terms = upgrade_terms(terms, tier, snapshot["prices"], snapshot.get("quotas"))
                    amount = Decimal(settlement)
                else:
                    amount, policy = await _upgrade_quote(conn, sub, tier)
                if settlement is not None and Decimal(settlement)!=amount:
                    raise Invalid("Сумма доплаты изменилась.")
                cap = pricing.quota(terms,tier)
                await conn.execute("""
                    UPDATE subscription_periods SET tier=$2,price=$3,quota_gb=$4,terms=$5::jsonb WHERE id=$1
                """,sub["active_period_id"],tier,pricing.tier_price(terms,tier),cap,encode(terms))
                from stores.hwid_connections import resize_term_slots
                await resize_term_slots(conn,sid,did,tier)
                await conn.execute("""
                    UPDATE devices SET user_count=$2 WHERE id=$1
                """,did,tier)
                await conn.execute("""
                    UPDATE subscriptions SET revision=revision+1,sync_state='pending',
                           sync_at=now(),sync_attempts=0 WHERE id=$1
                """,sid)
                if not await conn.fetchval("SELECT slot_mode FROM subscriptions WHERE id=$1",sid):
                    from stores import term_quota
                    await term_quota.account(conn, device_ids=[did])
                result = dict(id=sid,tier=tier,price=str(amount),until=sub["ends_at"].isoformat(), **policy)
            else:
                if operation=="down":
                    current = await offer(conn,plan_id)
                    pricing.tier_price(current,tier)
                    if keep:
                        count = await conn.fetchval("""
                            SELECT count(*) FROM device_hwids WHERE device_id=$1
                            AND encode(sha256(convert_to(hwid,'UTF8')),'hex')=ANY($2::text[])
                        """,did,keep)
                        if count!=len(keep) or count>tier:
                            raise Invalid("Проверьте выбранные устройства.")
                    if tier>=sub["tier"] or sub["paid_until"]<=now:
                        raise Invalid("Выберите меньший тир у действующей подписки.")
                else:
                    tier = None
                await conn.execute("""
                    UPDATE subscriptions SET next_tier=$2,next_keep=$3,revision=revision+1 WHERE id=$1
                """,sid,tier,keep if tier else None)
                result = dict(id=sid,next_tier=tier,from_date=sub["paid_until"].isoformat())
        else:
            raise Invalid("Недопустимое действие с подпиской.")
        await conn.execute("""
            INSERT INTO subscription_actions(request_id,subscription_id,actor,operation,params,result)
            VALUES($1,$2,$3,$4,$5::jsonb,$6::jsonb)
        """,req,sid,actor,operation,encode(params),encode(result))
        await audit(conn,actor,"subscription."+operation,f"subscription={sid}",
                    dict(user_id=uid,request_id=str(req),settled=settlement is not None,**result))
        return result
