"""Confirm both channels before moving any entitlement. No external I/O under locks."""
import hashlib
import hmac
import json
import secrets
from uuid import uuid4

from core import config, db
from stores import subscriptions, users_store
from stores.pricing import Invalid


def proof(purpose, value):
    return hmac.digest(config.SESSION_SECRET.encode(), f"account-link:{purpose}:{value}".encode(),
                       "sha256").hex()


def code():
    return f"{secrets.randbelow(10**8):08d}"


async def begin(c, uid, session, address="", *, rid=None):
    me = await c.fetchrow("""
        SELECT coalesce(email,CASE WHEN google_id IS NOT NULL THEN google_email END) AS email,tg_id
          FROM users WHERE user_id=$1 AND NOT is_deleted
          AND merged_into_user_id IS NULL FOR UPDATE
    """, uid)
    if not me or bool(me["tg_id"]) == bool(me["email"]):
        raise Invalid("Нужен аккаунт только с Telegram или только с почтой.")
    email = str(me["email"] or address).strip().lower()
    target = await c.fetchrow("""
        SELECT user_id,coalesce(email,google_email) AS email FROM users
         WHERE ((lower(email)=$1 AND email_verified_at IS NOT NULL)
             OR (email IS NULL AND google_id IS NOT NULL AND lower(google_email)=$1))
           AND tg_id IS NULL AND NOT is_deleted AND merged_into_user_id IS NULL
         ORDER BY email IS NULL,user_id LIMIT 1
    """, email)
    if not target or (me["email"] and target["user_id"] != uid):
        raise Invalid("Нужен отдельный аккаунт с подтверждённой почтой без Telegram.")
    rid, otp = rid or uuid4(), code()
    await c.execute("""DELETE FROM account_link_requests WHERE id IN (
        SELECT id FROM account_link_requests WHERE expires_at<=now() LIMIT 50 FOR UPDATE SKIP LOCKED)""")
    if await c.fetchval("""SELECT EXISTS(SELECT FROM account_link_requests
             WHERE (initiator=$1 OR email_user=$2) AND created_at>now()-interval '60 seconds')""",
             uid, target["user_id"]):
        raise Invalid("Повторный запрос доступен через минуту.")
    await c.execute("DELETE FROM account_link_requests WHERE initiator=$1", uid)
    await c.execute("""
        INSERT INTO account_link_requests(id,initiator,session_hash,email_user,address,email_proof,expires_at)
        VALUES($1,$2,$3,$4,$5,$6,clock_timestamp()+interval '6 minutes')
    """, rid, uid, proof("session",session), target["user_id"], target["email"], proof(rid,otp))
    return rid, target["email"], otp


async def begin_signed(c,uid,session,address,*,rid=None):
    """Caller has locked the live customer session. Only prove the other identity."""
    rid,email,otp=await begin(c,uid,session,address,rid=rid)
    if await c.fetchval("""UPDATE account_link_requests r SET telegram_user=u.user_id,telegram_id=u.tg_id
            FROM users u WHERE r.id=$1 AND r.initiator=u.user_id AND u.tg_id IS NOT NULL
              AND r.email_user<>u.user_id RETURNING true""",rid):
        return rid,"email",email,otp
    secret=secrets.token_urlsafe(24)
    if not await c.fetchval("""UPDATE account_link_requests SET email_proof=NULL,bot_proof=$2
            WHERE id=$1 AND initiator=email_user RETURNING true""",rid,proof("bot",secret)):
        raise Invalid("Войдите заново в исходный аккаунт.")
    return rid,"telegram",email,secret


async def get_request(c, uid, session, rid):
    row = await c.fetchrow("""
        SELECT * FROM account_link_requests WHERE id=$1 AND initiator=$2 AND session_hash=$3
          AND expires_at>clock_timestamp() AND attempts<5 FOR UPDATE
    """, rid, uid, proof("session",session))
    if not row:
        raise Invalid("Запрос недействителен. Начните заново в этом браузере.")
    return row


async def verify(c, row, otp, channel):
    # Return on mismatch so the failed attempt commits.
    rid = row["id"]
    expected = row[channel + "_proof"]
    if not expected or (channel=="telegram" and row["email_proof"] is not None):
        raise Invalid("Сначала подтвердите предыдущий шаг.")
    if not hmac.compare_digest(expected,proof(rid,otp)):
        await c.execute("UPDATE account_link_requests SET attempts=attempts+1 WHERE id=$1",rid)
        return None
    if channel=="email" and row["telegram_id"] and row["telegram_user"]==row["initiator"]:
        await c.execute("UPDATE account_link_requests SET email_proof=NULL WHERE id=$1",rid)
        return True
    if channel=="email":
        secret = secrets.token_urlsafe(24)
        await c.execute("""UPDATE account_link_requests SET email_proof=NULL,bot_proof=$2
                           WHERE id=$1""", rid,proof("bot",secret))
        return secret
    await c.execute("UPDATE account_link_requests SET telegram_proof=NULL WHERE id=$1",rid)
    return True


async def bot_challenge(c, token, tg_id):
    """Private chat only. The code must be entered in the original browser."""
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        row = await c.fetchrow("""
            SELECT id,initiator,email_user FROM account_link_requests
            WHERE bot_proof=$1 AND email_proof IS NULL AND telegram_id IS NULL
              AND attempts<5 AND expires_at>clock_timestamp() FOR UPDATE
        """, proof("bot",token))
        if not row:
            return None
        sender = await c.fetchrow("SELECT * FROM users WHERE tg_id=$1",tg_id)
        if sender and (sender["email"] or sender["is_deleted"] or sender["merged_into_user_id"]):
            return None
        source = sender["user_id"] if sender else None
        if row["initiator"] not in (source,row["email_user"]):
            return None
        otp = code()
        await c.execute("""UPDATE account_link_requests SET bot_proof=NULL,telegram_user=$2,
            telegram_id=$3,telegram_proof=$4 WHERE id=$1""",
            row["id"],source,tg_id,proof(row["id"],otp))
        return otp


async def _parent(c, first, members):
    if not first or first in members:
        return None
    loop = await c.fetchval("""
        WITH RECURSIVE ancestors AS (
          SELECT user_id,invited_by FROM users WHERE user_id=$1 AND NOT is_deleted
          UNION
          SELECT u.user_id,u.invited_by FROM users u JOIN ancestors a ON u.user_id=a.invited_by
        )
        SELECT NOT EXISTS(SELECT FROM ancestors WHERE invited_by IS NULL)
            OR EXISTS(SELECT FROM ancestors WHERE user_id=ANY($2::bigint[]))
    """, first,members)
    return None if loop else first


async def inspect(c, row):
    keep, src = row["email_user"], row["telegram_user"]
    ids = [keep,src] if src else [keep]
    if row["email_proof"] or not row["telegram_id"] or row["telegram_proof"] or row["bot_proof"]:
        raise Invalid("Подтвердите оба канала.")
    await db.lock_two_users(c,keep,src or keep)
    people = await c.fetch("""
        SELECT * FROM users WHERE user_id=ANY($1::bigint[]) AND NOT is_deleted
        AND merged_into_user_id IS NULL ORDER BY user_id FOR UPDATE
    """, ids)
    users = {u["user_id"]:u for u in people}
    owner=users.get(keep)
    if (len(users)!=len(ids) or owner["tg_id"] or (owner["email"] or owner["google_email"])!=row["address"]
        or not (owner["email_verified_at"] if owner["email"] else owner["google_id"]) or any(
            u["credentials_changed_at"] and u["credentials_changed_at"]>=row["created_at"] for u in people)
        or (src and (users[src]["tg_id"]!=row["telegram_id"] or users[src]["email"]))
        or (not src and await c.fetchval("SELECT EXISTS(SELECT FROM users WHERE tg_id=$1)",row["telegram_id"]))):
        raise Invalid("Учётные данные изменились. Подтвердите их заново.")
    if len({u["google_id"] for u in people if u["google_id"]})>1:
        raise Invalid("К аккаунтам привязаны разные профили Google. Сначала обратитесь в поддержку.")
    first = min(people,key=lambda u:(u["created_at"],u["user_id"]))
    parent = await _parent(c,first["invited_by"],ids)
    items = await c.fetch("""
        SELECT s.id,s.user_id,s.paid_until,s.next_tier,p.tier,p.quota_gb,
               p.terms->>'name' AS name, s.is_trial
        FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
        WHERE s.user_id=ANY($1::bigint[]) AND s.paid_until>now() ORDER BY s.id
    """,ids)
    phones = await c.fetch("""SELECT p.*, EXISTS(SELECT FROM raffle_phone_blacklist b
         WHERE b.active AND b.phone=p.phone) AS listed FROM raffle_profiles p
         WHERE p.user_id=ANY($1::bigint[]) ORDER BY p.user_id FOR UPDATE""",ids)
    counts = dict(await c.fetchrow("""
       SELECT (SELECT count(*) FROM orders WHERE user_id=ANY($1::bigint[])) AS orders,
       (SELECT count(*) FROM payments WHERE user_id=ANY($1)) AS payments,
       (SELECT count(*) FROM devices WHERE user_id=ANY($1)) AS devices,
       (SELECT count(*) FROM user_promo_activations WHERE user_id=ANY($1)) AS promotions,
       (SELECT count(*) FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
        WHERE e.user_id=ANY($1) AND t.void_at IS NULL) AS tickets,
       (SELECT coalesce(sum(amount),0) FROM raffle_balances WHERE user_id=ANY($1)) AS carry,
       EXISTS(SELECT FROM trial_claims WHERE user_id=ANY($1)) AS claimed
    """,ids))
    balances = await c.fetchrow("""SELECT coalesce(sum(available),0) AS available,
          coalesce(sum(reserved),0) AS reserved, coalesce(sum(debt),0) AS debt
          FROM referral_balances WHERE user_id=ANY($1::bigint[])""",ids)
    report = dict(counts, **dict(balances), subscriptions=[dict(x) for x in items],
        phone_options=sorted({p["phone"] for p in phones if p["phone"]}),
        flagged=any(p["flagged"] for p in phones),
        blocked=any(p["blocked"] or p["listed"] for p in phones),
        restricted=any(u["is_chargeback_banned"] or u["is_frozen"] or u["subscription_stopped"] for u in people),
        trial_used=counts["claimed"] or any(u["trial_granted"] for u in people),
        inviter=parent, kept=keep, source=src, telegram=str(row["telegram_id"]))
    # Keep timestamps explicit in JSON. Do not copy any account credentials.
    for sub in report["subscriptions"]:
        sub["paid_until"]=sub["paid_until"].isoformat()
    return json.loads(subscriptions.encode(report))


async def preview(c,row):
    report=await inspect(c,row)
    digest=proof(row["id"],subscriptions.encode(report))
    await c.execute("UPDATE account_link_requests SET preview_hash=$2 WHERE id=$1",row["id"],digest)
    return {"report":report,"revision":digest}


async def _move_devices(c,keep,src):
    rows = await c.fetch("""
        SELECT id,user_id,device_short,panel_email FROM devices WHERE user_id IN ($1,$2)
        ORDER BY id FOR UPDATE
    """,keep,src)
    if any(not r["panel_email"] for r in rows):
        raise Invalid("Не удалось подтвердить адрес 3x-ui. Нужна проверка устройства.")
    occupied = {r["device_short"] for r in rows if r["user_id"]==keep}
    used = occupied | {r["device_short"] for r in rows}
    updates = []
    for r in rows:
        if r["user_id"]==src and r["device_short"] and r["device_short"] in occupied:
            for _ in range(64):
                new = secrets.token_hex(2).upper()
                if new not in used:
                    used.add(new)
                    updates.append((r["id"],new))
                    break
            else:
                raise Invalid("Нет свободного номера устройства.")
    if updates:
        await c.execute("""UPDATE devices d SET device_short=x.short FROM
            unnest($1::text[],$2::text[]) x(id,short) WHERE d.id=x.id""",
            [u[0] for u in updates],[u[1] for u in updates])
    await c.execute("UPDATE devices SET user_id=$1 WHERE user_id=$2",keep,src)
    return len(updates)


async def _rights(c,keep,src):
    # Duplicate entitlements give one right. Retain the source record as history.
    await c.execute("""INSERT INTO tariff_access(user_id,plan_id,kind,created_at)
        SELECT $1,plan_id,kind,created_at FROM tariff_access WHERE user_id=$2
        ON CONFLICT(user_id,plan_id) DO UPDATE SET kind=CASE
        WHEN 'deny' IN (excluded.kind,tariff_access.kind) THEN 'deny' ELSE 'allow' END""",keep,src)
    await c.execute("""INSERT INTO user_allowed_plans(user_id,plan_id,granted_at,granted_by)
        SELECT $1,plan_id,granted_at,granted_by FROM user_allowed_plans WHERE user_id=$2
        ON CONFLICT DO NOTHING""",keep,src)
    await c.execute("""INSERT INTO user_promo_activations(user_id,code,activated_at,bonus_credited)
        SELECT $1,code,activated_at,bonus_credited FROM user_promo_activations WHERE user_id=$2
        ON CONFLICT(user_id,code) DO UPDATE SET activated_at=greatest(excluded.activated_at,
        user_promo_activations.activated_at)""",keep,src)
    await c.execute("""UPDATE trial_claims SET user_id=$1 WHERE user_id=$2
        AND NOT EXISTS(SELECT FROM trial_claims WHERE user_id=$1)""",keep,src)
    await c.execute("""INSERT INTO notification_views(notification_id,user_id,viewed_at,dismissed_at)
        SELECT notification_id,$1,viewed_at,dismissed_at FROM notification_views WHERE user_id=$2
        ON CONFLICT DO NOTHING""",keep,src)
    await c.execute("""INSERT INTO notification_log(user_id,kind,ref_key,channel,sent_at,ok,error)
        SELECT $1,kind,ref_key,channel,sent_at,ok,error FROM notification_log WHERE user_id=$2
        ON CONFLICT DO NOTHING""",keep,src)


async def _billing(c,keep,src,report):
    if await c.fetchval("""SELECT count(*) FROM orders WHERE user_id IN ($1,$2)
        AND operation='trial' AND status IN ('creating','unknown','pending','disputed')""",
        keep,src) > int(not report["trial_used"]):
        raise Invalid("Дождитесь закрытия незавершённых пробных заказов.")
    for tab in ("referral_balances","raffle_balances"):
        fields = ("available","reserved","debt") if tab=="referral_balances" else ("amount",)
        names = ",".join(fields)
        add = ",".join(f"{n}={tab}.{n}+excluded.{n}" for n in fields)
        await c.execute(f"""WITH moved AS (DELETE FROM {tab} WHERE user_id=$2 RETURNING {names})
            INSERT INTO {tab}(user_id,{names}) SELECT $1,{names} FROM moved
            ON CONFLICT(user_id) DO UPDATE SET {add}""",keep,src)
    # Retain both first order references if both accounts had already earned rewards.
    await c.execute("""UPDATE referral_first SET invitee=$1 WHERE invitee=$2 AND
        NOT EXISTS(SELECT FROM referral_first WHERE invitee=$1)""",keep,src)
    # A pending invoice for either account must not pay a self-referral.
    await c.execute("""UPDATE orders SET policy=jsonb_set(policy,'{inviter}',
        CASE WHEN user_id IN ($1,$2) THEN 'null'::jsonb ELSE to_jsonb($1::bigint) END)
        WHERE (policy->>'inviter')::bigint IN ($1,$2)
          AND (user_id IN ($1,$2) OR (policy->>'inviter')::bigint=$2)
          AND status IN ('pending','creating','unknown','disputed','review')""",keep,src)
    if await c.fetchval("""SELECT EXISTS(SELECT FROM billing_outbox
        WHERE user_id IN ($1,$2) AND lease IS NOT NULL AND state='sending')""",keep,src):
        raise Invalid("Идёт отправка билетов. Повторите через минуту.")
    # Never re-enqueue an already sent or uncertain delivery.
    await c.execute("""UPDATE billing_outbox a SET state=b.state, error_code=b.error_code,
        updated_at=b.updated_at FROM billing_outbox b WHERE a.draw_id=b.draw_id
        AND a.user_id=$1 AND b.user_id=$2 AND
        (b.state='sent' OR (b.state='uncertain' AND a.state<>'sent')
           OR (a.state='skipped' AND b.state='pending'))""",keep,src)
    await c.execute("""UPDATE billing_outbox b SET state='skipped',error_code='merged_duplicate'
        WHERE b.user_id=$2 AND b.state='pending' AND EXISTS(
          SELECT FROM billing_outbox a WHERE a.draw_id=b.draw_id AND a.user_id=$1)""",keep,src)
    await c.execute("""UPDATE billing_outbox b SET user_id=$1 WHERE b.user_id=$2 AND NOT EXISTS(
        SELECT FROM billing_outbox a WHERE a.draw_id=b.draw_id AND a.user_id=$1)""",keep,src)


async def _move(c,report,phone):
    keep,src = report["kept"],report["source"]
    report["renumbered"]=await _move_devices(c,keep,src)
    await _rights(c,keep,src)
    await _billing(c,keep,src,report)
    await c.execute("""INSERT INTO raffle_phone_history(phone,user_id,source)
        SELECT phone,$1,'merge' FROM raffle_profiles WHERE user_id IN ($1,$2) AND phone IS NOT NULL""",keep,src)
    # More than one blocked number may have been attached to the two identities.
    await c.execute("""INSERT INTO raffle_phone_history(phone,user_id,source)
        SELECT DISTINCT x.phone,$1::bigint,'merge_restriction' FROM raffle_profiles p
        CROSS JOIN LATERAL unnest(ARRAY[p.phone,p.block_phone]) x(phone)
        JOIN raffle_phone_blacklist b ON b.phone=x.phone AND b.active WHERE p.user_id IN ($1,$2)""",keep,src)
    await c.execute("""INSERT INTO raffle_profiles(user_id,phone,blocked,flagged,block_phone)
        SELECT $1,$3::text,$4,coalesce(bool_or(flagged),false),max(block_phone)
        FROM raffle_profiles WHERE user_id IN ($1,$2) ON CONFLICT(user_id)
        DO UPDATE SET phone=excluded.phone,blocked=excluded.blocked,flagged=excluded.flagged,
        block_phone=excluded.block_phone""",keep,src,phone,report["blocked"])
    await c.execute("DELETE FROM raffle_profiles WHERE user_id=$1",src)
    for table in ("subscriptions","payments","orders","transactions","devices_history",
                  "device_traffic_snapshots","referral_ledger","chargeback_reviews","hwid_blacklist",
                  "identity_history","raffle_phone_history","raffle_alerts","raffle_phone_blacklist",
                  "raffle_draw_entries"):
        await c.execute(f"UPDATE {table} SET user_id=$1 WHERE user_id=$2",keep,src)
    for table,column in (("partner_earnings","partner_id"),("partner_earnings","referral_id"),
                         ("partner_withdrawals","partner_id"),("promo_codes","owner_user_id"),
                         ("notifications","target_user_id")):
        await c.execute(f"UPDATE {table} SET {column}=$1 WHERE {column}=$2",keep,src)
    await c.execute("""UPDATE support_threads SET web_session=NULL WHERE user_id IN ($1,$2)""",keep,src)
    await c.execute("""UPDATE support_threads s SET user_id=$1 WHERE s.user_id=$2 AND
        (status<>'open' OR NOT EXISTS(SELECT FROM support_threads WHERE user_id=$1 AND status='open'))""",keep,src)
    await c.execute("UPDATE users SET invited_by=$1 WHERE invited_by=$2 AND user_id NOT IN ($1,$2)",keep,src)
    # Free unique login identifiers before moving them. Keep the original user_short reserved.
    old=await c.fetchrow("SELECT * FROM users WHERE user_id=$1",src)
    await c.execute("""UPDATE users SET tg_id=NULL,google_id=NULL,google_email=NULL,login=NULL,
        password_hash=NULL,invited_by=NULL,is_deleted=true,merged_into_user_id=$1,
        balance_main=0,balance_bonus=0,partner_debt_rub=0,is_partner=false WHERE user_id=$2""",keep,src)
    flags=("bonus_given","phone_bonus_given","email_bonus_given","trial_granted","is_frozen",
           "subscription_stopped","is_chargeback_banned","excluded_from_analytics",
           "referral_first_topup_bonus_given","referral_first_device_bonus_given","referral_activated_notified")
    assignments=", ".join(f"{f}=coalesce(u.{f},false) OR coalesce(s.{f},false)" for f in flags)
    await c.execute(f"""UPDATE users u SET {assignments},
        username=s.username, first_name=s.first_name, last_name=s.last_name, full_name=s.full_name,
        login=coalesce(u.login,$3), google_id=coalesce(u.google_id,$4),
        google_email=coalesce(u.google_email,$5), is_partner=coalesce(u.is_partner,false) OR $6,
        phone=coalesce(u.phone,s.phone),invited_by=$7,
        balance_main=u.balance_main+$8,balance_bonus=u.balance_bonus+$9,
        partner_debt_rub=coalesce(u.partner_debt_rub,0)+$10,
        referral_revshare_total=coalesce(u.referral_revshare_total,0)+coalesce(s.referral_revshare_total,0),
        frozen_at=coalesce(u.frozen_at,s.frozen_at),chargeback_banned_at=coalesce(u.chargeback_banned_at,s.chargeback_banned_at),
        terms_accepted_at=coalesce(u.terms_accepted_at,s.terms_accepted_at),
        terms_source=coalesce(u.terms_source,s.terms_source),
        subscription_stopped_at=coalesce(u.subscription_stopped_at,s.subscription_stopped_at)
        FROM users s WHERE u.user_id=$1 AND s.user_id=$2""",keep,src,old["login"],old["google_id"],
        old["google_email"],bool(old["is_partner"]),report["inviter"],old["balance_main"],
        old["balance_bonus"],old["partner_debt_rub"] or 0)


async def confirm(c,row,revision,phone):
    report=await inspect(c,row)
    if not row["preview_hash"] or not hmac.compare_digest(row["preview_hash"],revision) or not hmac.compare_digest(
            revision,proof(row["id"],subscriptions.encode(report))):
        raise Invalid("Данные изменились. Проверьте предварительный просмотр ещё раз.")
    options=report["phone_options"]
    if len(options)>1 and phone not in options:
        raise Invalid("Выберите основной номер для розыгрыша.")
    phone=phone if len(options)>1 else next(iter(options),None)
    keep,src=report["kept"],report["source"]
    ids=[keep,src] if src else [keep]
    if src:
        telegram=await c.fetchrow("SELECT username,full_name FROM users WHERE user_id=$1",src)
        report["telegram_label"]=telegram_label(row["telegram_id"],telegram["username"],telegram["full_name"])
        await _move(c,report,phone)
    report["email_label"]=row["address"]
    report["phone"]=phone
    if not await c.fetchval("SELECT expires_at>clock_timestamp() FROM account_link_requests WHERE id=$1",row["id"]):
        raise Invalid("Время подтверждения истекло. Начните заново.")
    await c.execute("""UPDATE users SET tg_id=$2,trial_granted=$3,primary_identity=$4 WHERE user_id=$1""",
                    keep,row["telegram_id"],report["trial_used"],"email" if row["initiator"]==keep else "telegram")
    await users_store.remember_identity(c,keep,"tg",row["telegram_id"])
    await users_store.remember_identity(c,keep,"email",row["address"])
    await c.execute("""UPDATE users SET auth_generation=auth_generation+1, credentials_changed_at=clock_timestamp(),
       magic_token=NULL,magic_token_expires_at=NULL,tg_link_token=NULL,tg_link_token_expires_at=NULL,
       email_verification_code=NULL,email_verification_expires_at=NULL,resurrected_at=NULL
       WHERE user_id=ANY($1::bigint[])""",ids)
    await c.execute("""INSERT INTO account_merges(id,kept_id,source_id,actor_id,report)
        VALUES($1,$2,$3,$4,$5::jsonb)""",row["id"],keep,src,row["initiator"],subscriptions.encode(report))
    await subscriptions.audit(c,f"user:{row['initiator']}","user.merge.confirm",f"user:{keep}",
        {"merge_id":str(row["id"]),"source":src,"subscriptions":len(report["subscriptions"]),
         "orders":report["orders"],"tickets":report["tickets"],"renumbered":report.get("renumbered",0)})
    await c.execute("""DELETE FROM account_link_requests WHERE initiator=ANY($1::bigint[])
        OR email_user=ANY($1) OR telegram_user=ANY($1)""",ids)
    return ids


def telegram_label(tg_id,username,full_name):
    label="@"+username.lstrip("@") if username else full_name
    return f"{label} (TG {tg_id})" if label else f"TG {tg_id}"


# Snapshot names when possible. For pre-existing merges use the archived profile
# and the original Telegram ID recorded by the merge transaction.
EVENT_FIELDS="""m.kept_id,m.source_id,m.actor_id,coalesce(m.report->>'email_label',m.owner_name) AS email_label,
    coalesce(m.report->>'telegram_label',m.source_name||' (TG '||(m.report->>'telegram')||')') AS telegram_label,m.report->>'telegram' AS telegram,
    coalesce(u.email,u.google_email) AS current_email,orig.username AS original_username,
    orig.full_name AS original_name,orig.created_at AS original_created"""


def event_text(r):
    email=r["email_label"] or r["current_email"] or f"ID {r['kept_id']}"
    tg=r["telegram_label"] or telegram_label(r["telegram"],r["original_username"],r["original_name"])
    return f"{email} ← {tg}" if r["actor_id"]==r["kept_id"] else f"{tg} ← {email}"


async def history(c,uid):
    rows=await c.fetch(f"""SELECT m.id,m.occurred_at,m.report,{EVENT_FIELDS} FROM account_merges m
        JOIN users u ON u.user_id=m.kept_id LEFT JOIN users orig ON orig.user_id=m.source_id
        WHERE m.kept_id=$1 OR m.source_id=$1 ORDER BY m.occurred_at DESC LIMIT 50""",uid)
    return [dict(id=str(r["id"]),when=r["occurred_at"].isoformat(),kept=r["kept_id"],
                 source=r["source_id"],actor=r["actor_id"],description=event_text(r),
                 registered=r["original_created"].isoformat() if r["original_created"] else None,
                 report=json.loads(r["report"])) for r in rows]
