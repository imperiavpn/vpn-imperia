"""Phone provenance, explicit sanctions and actionable operator alerts."""
import re
from core import db
from stores import chargeback
from stores.pricing import Invalid
from stores.subscriptions import audit


def normalize(value):
    raw=str(value).strip()
    if not re.fullmatch(r"\+?[0-9 ()-]{7,32}",raw):
        raise Invalid("Введите телефон с кодом страны.")
    number=re.sub("[^0-9]","",raw)
    if not raw.startswith("+"):
        if len(number)==10:
            number="7"+number
        elif len(number)==11 and number.startswith("8"):
            number="7"+number[1:]
    if not re.fullmatch("[1-9][0-9]{7,14}",number):
        raise Invalid("Проверьте код страны и длину номера.")
    return "+"+number


async def lock_phone(c,phone):
    await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 42))","raffle:"+phone)


async def save_phone(c,uid,value,actor):
    phone=normalize(value)
    await lock_phone(c,phone)
    await db.lock_user(c,uid)
    if not await c.fetchval("SELECT 1 FROM users WHERE user_id=$1 AND NOT is_deleted",uid):
        raise Invalid("Аккаунт не найден.")
    reason=await c.fetchval("SELECT reason FROM raffle_phone_blacklist WHERE phone=$1 AND active",phone)
    action=await c.fetchval("SELECT blacklist_action FROM billing_settings WHERE id=1 FOR SHARE")
    reject=bool(reason and action=="block_raffle_and_reject_phone")
    await c.execute("INSERT INTO raffle_phone_history(phone,user_id,source) VALUES($1,$2,$3)",
                    phone,uid,"blacklist_attempt" if reason else "profile")
    await c.execute("""
        INSERT INTO raffle_profiles(user_id,phone,blocked,flagged,block_phone)
        VALUES($1,$2,$3,$4,$5)
        ON CONFLICT(user_id) DO UPDATE SET phone=coalesce(excluded.phone,raffle_profiles.phone),
          blocked=raffle_profiles.blocked OR excluded.blocked,
          flagged=raffle_profiles.flagged OR excluded.flagged,
          block_phone=coalesce(excluded.block_phone,raffle_profiles.block_phone)
    """,uid,None if reject else phone,bool(reason),bool(reason and action=="flag_for_ban"),phone if reason else None)
    if not reason:
        # Attach a first contact to previously anonymous entries. Never rewrite a historical phone.
        await c.execute("""
            WITH assigned AS (UPDATE raffle_draw_entries SET phone=$2
             WHERE user_id=$1 AND phone IS NULL AND draw_id IN (SELECT id FROM raffle_draws WHERE stopped_at IS NULL)
             RETURNING draw_id)
            INSERT INTO raffle_phone_history(phone,user_id,source,draw_id)
            SELECT DISTINCT $2,$1,'entry',draw_id FROM assigned
        """,uid,phone)
    if reason:
        await c.execute("""
            INSERT INTO raffle_alerts(user_id,phone,reason,event,urgent)
            VALUES($1,$2,$3,'blacklist_attempt',$4)
        """,uid,phone,reason,action=="flag_for_ban")
    await audit(c,actor,"raffle.phone_attempt" if reason else "raffle.phone",str(uid),
                {"phone":phone,"sanction":action if reason else None,"rejected":reject})
    # A rejected save is a committed result, never an exception rolling back the alert.
    return {"saved":not reject,"restricted":bool(reason),"msg":
            "Номер отклонён. Участие запрещено." if reject else
            "Номер сохранён. Участие запрещено." if reason else "Номер сохранён."}


async def review(c,actor,action,data):
    aid=data.get("alert_id")
    alert=None
    if aid:
        alert=await c.fetchrow("SELECT * FROM raffle_alerts WHERE id=$1 FOR UPDATE",aid)
        if not alert:
            raise Invalid("Уведомление не найдено.")
    if action=="resolve" and alert:
        await c.execute("""UPDATE raffle_alerts SET resolved_at=clock_timestamp(),resolved_by=$2
                           WHERE id=$1 AND resolved_at IS NULL""",aid,actor)
        await audit(c,actor,"raffle.resolve",str(aid),{})
        return
    uid=data.get("user_id") or (alert["user_id"] if alert else None)
    phone=alert["phone"] if alert else data.get("phone")
    if uid and alert and uid!=alert["user_id"] and not await c.fetchval(
            "SELECT 1 FROM raffle_phone_history WHERE user_id=$1 AND phone=$2",uid,phone):
        raise Invalid("Аккаунт не связан с номером.")
    if action in ("blacklist","both","remove"):
        phone=normalize(phone)
        await lock_phone(c,phone)
        if action=="remove":
            if not await c.fetchval("""UPDATE raffle_phone_blacklist SET active=false,removed_at=clock_timestamp(),
                        removed_by=$2 WHERE phone=$1 AND active RETURNING id""",phone,actor):
                raise Invalid("Номер уже снят с блокировки.")
        else:
            reason=str(data.get("reason") or (alert["reason"] if alert else "")).strip()
            if not 1<=len(reason)<=500:
                raise Invalid("Нужна причина длиной до 500 символов.")
            await c.execute("""
                INSERT INTO raffle_phone_blacklist(phone,reason,user_id,order_id,actor)
                VALUES($1,$2,$3,$4,$5) ON CONFLICT(phone) WHERE active DO NOTHING
            """,phone,reason,uid,alert["order_id"] if alert else None,actor)
    if action in ("ban","both","suspend","restore"):
        if not uid or not await c.fetchval("SELECT 1 FROM users WHERE user_id=$1",uid):
            raise Invalid("Выберите аккаунт.")
        if action in ("ban","both"):
            await chargeback.ban_user(c,uid)
            await c.execute("""UPDATE subscriptions SET sync_at=now(),sync_state='pending',
                              sync_attempts=0,revision=revision+1 WHERE user_id=$1""",uid)
        else:
            if action=="restore" and await c.fetchval("""
                SELECT 1 FROM raffle_profiles p JOIN raffle_phone_blacklist b
                ON b.phone IN (p.phone,p.block_phone) AND b.active WHERE p.user_id=$1
                UNION ALL
                SELECT 1 FROM raffle_phone_history h JOIN raffle_phone_blacklist b
                ON b.phone=h.phone AND b.active WHERE h.user_id=$1 AND h.source='merge_restriction'
            """,uid):
                raise Invalid("Сначала снимите номер с ЧС.")
            await c.execute("""
                INSERT INTO raffle_profiles(user_id,blocked) VALUES($1,$2)
                ON CONFLICT(user_id) DO UPDATE SET blocked=$2,
                 flagged=CASE WHEN $2 THEN raffle_profiles.flagged ELSE false END,
                 block_phone=CASE WHEN $2 THEN raffle_profiles.block_phone END
            """,uid,action=="suspend")
    elif action not in ("blacklist","remove"):
        raise Invalid("Неизвестная санкция.")
    await audit(c,actor,"raffle."+action,str(uid or phone),
                dict(phone=phone,alert=aid,reason=data.get("reason")))


async def records(c,kind,query,offset,limit):
    if kind=="alerts":
        items=await c.fetch("""
            SELECT a.*,count(*) OVER() total,
              ARRAY(SELECT coalesce(t.number::text,'ID '||t.id) FROM raffle_tickets t
                    WHERE t.void_order=a.order_id ORDER BY t.number,t.id) tickets
            FROM raffle_alerts a WHERE resolved_at IS NULL
            ORDER BY urgent DESC,id DESC LIMIT $1 OFFSET $2
        """,limit,offset)
    else:
        items=await c.fetch("""
            SELECT *,count(*) OVER() total FROM raffle_phone_blacklist
            WHERE $3='' OR phone LIKE '%'||$3||'%' ORDER BY active DESC,id DESC LIMIT $1 OFFSET $2
        """,limit,offset,re.sub("[^0-9]","",query))
    links=await c.fetch("""
        SELECT h.phone,h.user_id,max(h.created_at) last_seen,u.username,u.is_chargeback_banned banned,
               p.blocked,p.flagged
        FROM raffle_phone_history h LEFT JOIN users u ON h.user_id=u.user_id
        LEFT JOIN raffle_profiles p ON h.user_id=p.user_id
        WHERE h.phone=ANY($1::text[]) GROUP BY h.phone,h.user_id,u.username,u.is_chargeback_banned,p.blocked,p.flagged
        ORDER BY h.user_id
    """,list({r["phone"] for r in items if r["phone"]}))
    grouped={}
    for link in links:
        grouped.setdefault(link["phone"],[]).append(dict(link))
    return dict(items=[dict(r,accounts=grouped.get(r["phone"],[])) for r in items],
                total=items[0]["total"] if items else 0)
