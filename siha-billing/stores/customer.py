"""Shared web / Mini App / bot service. The caller supplies the authenticated owner."""
import asyncio
import base64
import io
import json
import logging
import re
from datetime import datetime, timedelta, UTC
from decimal import Decimal
from uuid import UUID

from core import app_links, db
from stores import (account_merge, pricing, checkout, hwid_connections as hw, project_settings as project,
                    promo_store, raffle, raffle_fraud, slots, subscriptions as subs, trial_store)
from stores.pricing import Invalid
from stores import site_content_store as content

log = logging.getLogger(__name__)


def handle(uid,sid,key):
    return account_merge.proof("connection",f"{uid}/{sid}/{key}")[:24]


async def catalog(pool):
    plans=await project.catalog(pool)
    trial=await pool.fetchrow("""SELECT trial_days AS days,trial_price AS price,trial_devices AS tier
             FROM billing_settings WHERE id=1 AND trial_enabled AND EXISTS(SELECT FROM trial_pools)""",timeout=3)
    return dict(plans=list(plans.values()),trial=dict(trial) if trial else None)


# One batch for the owner's devices, irrespective of how many subscriptions are open.
CONNECTIONS="""
WITH owned AS MATERIALIZED (SELECT s.id,s.device_id,s.next_keep FROM subscriptions s
                           WHERE user_id=$1 AND slot_mode),
bound AS (
 SELECT s.id,h.hwid,h.app_name,h.device_os,h.device_model,h.app_version,h.os_version,h.first_seen
 FROM owned s JOIN device_hwids h ON h.device_id=s.device_id
 UNION
 SELECT s.id,d.hwid,d.app_name,d.device_os,d.device_model,d.app_version,d.os_version,d.hwid_bound_at
 FROM owned s JOIN devices d
 ON d.id=s.device_id WHERE d.hwid IS NOT NULL
)
SELECT s.id sid,z.id,z.hwid_hash,z.generation,z.slot_num,z.last_seen_at,
       b.hwid,b.device_os,b.app_name,b.device_model,b.app_version,b.os_version,r.access,
       coalesce(b.first_seen,z.created_at) AS added_at,
       coalesce(z.hwid_hash=ANY(s.next_keep),false) AS keep
 FROM owned s JOIN subscription_slots z ON z.subscription_id=s.id AND z.revoked_at IS NULL
 JOIN slot_rights r ON r.id=z.id
 LEFT JOIN bound b ON b.id=s.id AND slot_hwid_digest(b.hwid)=z.hwid_hash
 ORDER BY s.id,z.slot_num
"""


def tier_choices(terms, current, tier):
    # A downgrade takes effect at renewal, so it needs a live offer.
    return sorted({tier} | {int(k) for k in terms["prices"] if int(k)>tier} | set(map(int,current)))


async def limits(c,uid,sid):
    """One read per dialog, independent of the number of available device limits."""
    row=await c.fetchrow("""
        SELECT p.terms,p.tier,p.starts_at,p.ends_at,s.next_tier,a.price_tiers,
               b.upgrade_proration_unit AS unit,b.upgrade_proration_rounding AS rounding,
               clock_timestamp() AS at
        FROM subscriptions s JOIN subscription_rights r USING(id)
        JOIN subscription_periods p ON p.id=s.active_period_id
        LEFT JOIN plans a ON a.id=s.plan_id AND a.is_active AND a.billing_period='term'
        CROSS JOIN billing_settings b
        WHERE s.user_id=$1 AND s.id=$2 AND s.slot_mode AND NOT s.is_trial AND r.access='FULL'
              AND b.id=1""",uid,sid,timeout=3)
    if not row:
        raise Invalid("Для изменения лимита нужна действующая подписка. Обновите кабинет.")
    paid=subs.unpack(row["terms"])
    current=subs.unpack(row["price_tiers"]) or {}
    old=row["tier"]
    options=[]
    for tier in tier_choices(paid,current,old):
        if tier==old:
            continue
        item=dict(tier=tier)
        if tier>old:
            terms=subs.upgrade_terms(paid,tier,current)
            try:
                due=pricing.upgrade(terms,old,tier,row["starts_at"],row["ends_at"],row["at"],
                                    unit=row["unit"],rounding=row["rounding"])
                item["due"]=str(due)
            except Invalid as exc:
                left=row["ends_at"]-row["at"]
                if row["rounding"]=="client" and row["unit"]=="hour" and timedelta(0)<left<timedelta(hours=1):
                    item["reason"]="До конца периода меньше полного часа. Можно продлить подписку с новым лимитом."
                else:
                    item["reason"]=str(exc)
                item["renew"]=str(tier) in current and not row["next_tier"]
        options.append(item)
    return dict(tier=old,options=options,end=row["ends_at"],unit=row["unit"],
                rounding=row["rounding"],next_tier=row["next_tier"])


def os_label(os_name,version):
    """Human display only. Preserve the client fingerprint for diagnostics."""
    value=" ".join(x.strip() for x in (os_name,version) if x).strip()
    value=re.split(r"\s*(?:\(|,|\[)?\bbuild\b|_\d+\.\d+",value,1,flags=re.I)[0].strip()
    match=re.search(r"\b(windows|win|ios|android|mac\s*os(?:\s*x)?|ipados)\s*[/_ -]?v?(\d{1,3})(?!\d)",value,re.I)
    if not match:
        return None
    labels={"windows":"Windows","win":"Windows","ios":"iOS","ipados":"iPadOS",
            "android":"Android","macos":"macOS","macosx":"macOS"}
    name=labels["".join(match[1].lower().split())]
    return name+" "+match[2]


async def access(c,uid):
    items={}
    # Number before filtering to retain the numbers printed on older receipts.
    rows=await c.fetch("""WITH numbered AS (
        SELECT id,row_number() OVER (ORDER BY created_at,id) AS number FROM subscriptions
        WHERE user_id=$1 AND slot_mode)
        SELECT s.id,s.revision,s.link_version,s.is_trial,s.plan_id,s.next_tier,s.sync_state,n.number,
        p.tier,p.price,p.terms,p.ends_at,r.access,r.until_at,r.paid_until,r.forbidden,r.paused,r.expiry_pause,
        b.hwid_delete_cooldown_minutes,b.links_beta,a.price_tiers,m.exhausted AS month_exhausted
        FROM subscriptions s JOIN numbered n USING(id) JOIN subscription_rights r USING(id)
        JOIN subscription_periods p ON p.id=s.active_period_id CROSS JOIN billing_settings b
        LEFT JOIN plans a ON a.id=s.plan_id AND a.is_active AND a.billing_period='term'
        LEFT JOIN subscription_meter m ON m.sid=s.id
        WHERE s.user_id=$1 AND s.slot_mode AND s.lifeline_archived_at IS NULL ORDER BY s.id DESC""",uid)
    for row in rows:
        rec=dict(row)
        terms=subs.unpack(rec.pop("terms"))
        if rec["access"]=="DENIED":
            rec["access"]="BLOCKED" if rec["forbidden"] or rec["paused"] and not rec["expiry_pause"] else "EXPIRED"
        current=subs.unpack(rec.pop("price_tiers")) or {}
        rec.update(name=terms["name"],days=terms["days"],tiers=tier_choices(terms,current,rec["tier"]),devices=[],blocks=[])
        items[rec["id"]]=rec
    if not items:
        return []
    stats={slot["id"]:slot for sub in await slots.overview(c,uid) for slot in sub["slots"]}
    for dev in await c.fetch(CONNECTIONS,uid):
        data=dict(stats.get(dev["id"],{}))
        data.update(key=handle(uid,dev["sid"],dev["id"]),name=(dev["device_model"] or "").strip(),
                    os_label=os_label(dev["device_os"],dev["os_version"]),
                    os=dev["device_os"],os_version=dev["os_version"],app=dev["app_name"],
                    app_version=dev["app_version"],seen=dev["last_seen_at"],added_at=dev["added_at"],
                    keep=dev["keep"],access=dev["access"])
        data.pop("id",None)
        if dev["sid"] in items:
            items[dev["sid"]]["devices"].append(data)
    for b in await c.fetch("""SELECT s.id,b.hwid,b.permanent,b.blocked_until,b.created_at,b.device_model,b.device_os,
              EXISTS(SELECT FROM hwid_blacklist x WHERE x.hwid=b.hwid) AS restricted
        FROM subscriptions s JOIN device_hwid_blocks b ON b.device_id=s.device_id
        WHERE s.user_id=$1 AND s.slot_mode AND b.reason IN ('manual','cooldown')
        AND (b.permanent OR b.blocked_until>now()) ORDER BY b.created_at DESC""",uid):
        if b["id"] not in items:
            continue
        items[b["id"]]["blocks"].append(dict(
            key=handle(uid,b["id"],(b["hwid"],b["created_at"])),permanent=b["permanent"],
            until=b["blocked_until"],restricted=b["restricted"],name=b["device_model"] or b["device_os"] or "Устройство"))
    return list(items.values())


async def history(c,uid,before=None):
    rows=await c.fetch("""SELECT id,CASE WHEN status='pending' AND expires_at<=now() THEN 'expired' ELSE status END status,
        provider,total,created_at,paid_at,expires_at,operation,terms->>'name' AS name,(terms->>'days')::int days,tier
        FROM orders WHERE user_id=$1 AND (created_at,id)<(coalesce($2::timestamptz,'infinity'),$3::uuid)
        ORDER BY created_at DESC,id DESC LIMIT 21""",uid,*(before or (None,UUID(int=0))))
    return dict(rows=[dict(r) for r in rows[:20]],more=len(rows)>20)


async def referrals(c,uid,before=None):
    summary=await c.fetchrow("""SELECT COALESCE(b.available,0) available,COALESCE(b.reserved,0) reserved,
        COALESCE(b.debt,0) debt,u.user_short,s.referral_enabled,
        s.first_bonus,s.first_threshold,s.referral_percent,
        (SELECT jsonb_object_agg(key,value) FROM site_content WHERE lang='ru'
            AND key IN ('client.invite','client.bonus','client.percent')) AS templates,
        s.allow_referral_spend AND NOT
        (s.block_spend_during_draw AND EXISTS(SELECT FROM raffle_draws WHERE stopped_at IS NULL
          AND (scheduled_end_at IS NULL OR scheduled_end_at>now()))) spend
        FROM users u LEFT JOIN referral_balances b ON b.user_id=u.user_id CROSS JOIN billing_settings s
        WHERE u.user_id=$1""",uid)
    events=await c.fetch("""SELECT id,kind,amount,created_at FROM referral_ledger WHERE user_id=$1
           AND id<coalesce($2::bigint,9223372036854775807) ORDER BY id DESC LIMIT 21""",uid,before)
    summary=dict(summary)
    text=content.invitation(subs.unpack(summary.pop("templates")) or {},summary.pop("first_bonus"),
                            summary.pop("first_threshold"),summary.pop("referral_percent"))
    return dict(summary,events=[dict(e) for e in events[:20]],more=len(events)>20,terms=text)


async def draws(c,uid):
    info=await c.fetchrow("""SELECT p.phone,coalesce(p.blocked,false) OR EXISTS(
         SELECT FROM raffle_phone_blacklist x WHERE x.active AND x.phone=p.phone) AS restricted,
         coalesce(b.amount,0) carry FROM users u LEFT JOIN raffle_profiles p USING(user_id)
         LEFT JOIN raffle_balances b USING(user_id) WHERE u.user_id=$1""",uid)
    page=await draw_page(c,uid)
    step=next((d["step"] for d in page["items"] if d["active"]),None)
    wins=await c.fetch("""SELECT d.id,array_agg(t.number::text ORDER BY array_position(d.winning_numbers,t.number)) AS matches
        FROM raffle_draw_entries e JOIN raffle_draws d ON d.id=e.draw_id
        JOIN raffle_tickets t ON t.order_id=e.order_id AND t.number=ANY(d.winning_numbers)
        LEFT JOIN raffle_winner_state s ON s.ticket_id=t.id
        WHERE e.user_id=$1 AND d.stopped_at IS NOT NULL AND d.finalized_at IS NOT NULL
          AND d.winners_published_at IS NOT NULL AND (d.mode='instant' OR d.numbers_visible)
          AND t.void_at IS NULL AND s.read_at IS NULL
        GROUP BY d.id ORDER BY d.id DESC""",uid,timeout=4)
    return dict(info,remaining=max(Decimal(0),step-info["carry"]) if step else None,
                wins=[dict(r) for r in wins],**page)


async def draw_page(c,uid,before=None,*,only=None):
    rows=await c.fetch("""
        WITH recent AS (
          SELECT d.id,d.name,d.started_at,d.show_history_period,d.scheduled_end_at,d.mode,d.step,d.stopped_at,
            d.numbers_visible OR d.mode='instant' AS visible,
            (d.stopped_at IS NULL AND (d.scheduled_end_at IS NULL OR d.scheduled_end_at>now())) AS active,
            CASE WHEN d.stopped_at IS NOT NULL AND d.finalized_at IS NOT NULL AND d.winners_published_at IS NOT NULL
                 AND (d.mode='instant' OR d.numbers_visible) THEN d.winning_numbers ELSE '{}'::bigint[] END AS results
          FROM raffle_draws d WHERE ($2::bigint IS NULL OR d.id<$2) AND ($3::bigint IS NULL OR d.id=$3)
        ), page AS (
          SELECT * FROM recent d WHERE d.active OR cardinality(d.results)>0 OR EXISTS(
             SELECT FROM raffle_draw_entries e WHERE e.draw_id=d.id AND e.user_id=$1)
          ORDER BY id DESC LIMIT 13
        )
        SELECT d.*,m.tickets,CASE WHEN d.visible THEN m.numbers END AS numbers
        FROM page d CROSS JOIN LATERAL (
          SELECT count(*) tickets,array_agg(t.number ORDER BY t.number) FILTER(WHERE t.number IS NOT NULL) AS numbers
          FROM raffle_draw_entries e JOIN raffle_tickets t USING(order_id)
          WHERE e.draw_id=d.id AND e.user_id=$1 AND t.void_at IS NULL
        ) m ORDER BY d.id DESC""",uid,before,only,timeout=4)
    items=[]
    for row in rows[:12]:
        item=dict(row)
        own=set(item["numbers"] or ())
        results=item.pop("results")
        item["winning_numbers"]=list(map(str,results))
        item["matches"]=[str(n) for n in results if n in own]
        if own:
            item["numbers"]=[n if n<2**53 else str(n) for n in item["numbers"]]
        items.append(item)
    return dict(items=items,more=len(rows)>12)


async def acknowledge_win(c,uid,did,raw):
    numbers=raffle.ticket_numbers(raw)
    if not numbers:
        raise Invalid("Не указаны выигрышные билеты.")
    # Only the tickets shown in this banner. A later correction must remain unread.
    async with c.transaction():
        valid=await c.fetchval("""SELECT winning_numbers FROM raffle_draws WHERE id=$1
            AND stopped_at IS NOT NULL AND finalized_at IS NOT NULL AND winners_published_at IS NOT NULL
            AND (mode='instant' OR numbers_visible) FOR SHARE""",did,timeout=4)
        if not valid or not set(numbers).issubset(valid):
            raise Invalid("Результаты изменились. Обновите кабинет.")
        saved=await c.fetch("""INSERT INTO raffle_winner_state AS s(ticket_id,read_at)
            SELECT t.id,clock_timestamp() FROM raffle_tickets t JOIN raffle_draw_entries e USING(order_id)
            WHERE t.draw_id=$1 AND e.user_id=$2 AND t.number=ANY($3::bigint[]) AND t.void_at IS NULL
            ON CONFLICT(ticket_id) DO UPDATE SET read_at=coalesce(s.read_at,excluded.read_at)
            RETURNING ticket_id""",did,uid,numbers,timeout=4)
        if len(saved)!=len(numbers):
            raise Invalid("Обновите список билетов.")
    return {"ok":True}


async def cabinet(pool,uid):
    owner=await pool.fetchrow("""SELECT email,(tg_id IS NOT NULL) telegram,(google_id IS NOT NULL) google,trial_granted,
          CASE WHEN email_verified_at IS NOT NULL THEN email
               WHEN email IS NULL AND google_id IS NOT NULL THEN google_email END AS password_email,
          password_hash IS NOT NULL AS has_password,
          is_frozen OR is_chargeback_banned OR subscription_stopped restricted
          FROM users WHERE user_id=$1 AND NOT is_deleted AND merged_into_user_id IS NULL""",uid,timeout=3)
    if not owner:
        raise Invalid("Войдите заново.")
    async def part(fn):
        try:
            async with asyncio.timeout(5),pool.acquire(timeout=3) as c,c.transaction(isolation="repeatable_read",readonly=True):
                return await fn(c,uid)
        except Exception as exc:
            log.error("Customer section %s unavailable: %s",fn.__name__,type(exc).__name__)
            return None
    sections=(access,history,referrals,draws)
    results=await asyncio.gather(*(part(fn) for fn in sections))
    return dict(owner=dict(owner),now=datetime.now(UTC),**dict(zip((fn.__name__ for fn in sections),results)))


async def owned(c,uid,sid):
    await db.lock_user(c,uid)
    s=await subs._locked(c,uid,sid)
    if not s["slot_mode"]:
        raise Invalid("Для подписки не подключены индивидуальные устройства.")
    return s


async def device(c,uid,sid,action,data):
    actor=f"user:{uid}"
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        s=await owned(c,uid,sid)
        did=s["device_id"]
        key=data.get("key")
        if action=="reset":
            if data.get("version")!=s["link_version"]:
                raise Invalid("Ссылка уже изменилась.")
            count=await slots.rotate(c,uid,sid,actor,replace_link=True)
            return {"rotated":count,"version":s["link_version"]+1}
        if action=="unblock":
            rows=await c.fetch("""SELECT hwid,created_at FROM device_hwid_blocks
                 WHERE device_id=$1 AND reason IN ('manual','cooldown') FOR UPDATE""",did)
            chosen=next((b for b in rows if handle(uid,sid,(b["hwid"],b["created_at"]))==key),None)
            if not chosen or not await hw.unblock_connection(c,did,chosen["hwid"]):
                raise Invalid("Блокировка уже снята или недоступна.")
        else:
            rows=await c.fetch(CONNECTIONS,uid)
            item=next((r for r in rows if r["sid"]==sid and handle(uid,sid,r["id"])==key),None)
            if not item or not item["hwid"] or item["generation"]!=data.get("generation"):
                raise Invalid("Устройство или ключ уже изменились. Обновите список.")
            if action=="rotate":
                if item["access"] not in ("FULL","LIFELINE"):
                    raise Invalid("Доступ к устройству ограничен.")
                return {"rotated":await slots.rotate(c,uid,sid,actor,slot=item["id"],expected=item["generation"])}
            if action=="delete":
                minutes=await c.fetchval("SELECT hwid_delete_cooldown_minutes FROM billing_settings WHERE id=1")
                await hw.delete_connection(c,did,item["hwid"],cooldown_hours=minutes/60)
            elif action=="block":
                await hw.block_connection(c,did,item["hwid"])
            else:
                raise Invalid("Неизвестное действие.")
        await subs.audit(c,actor,"customer."+action,f"subscription={sid}",{})
        return {"done":True}


async def schedule(c,uid,sid,data):
    async with c.transaction():
        s=await owned(c,uid,sid)
        tier=data.get("tier")
        keep=[]
        if tier is not None:
            rows=[r for r in await c.fetch(CONNECTIONS,uid) if r["sid"]==sid]
            keys=data.get("keep",[])
            keep=[r["hwid_hash"] for r in rows if handle(uid,sid,r["id"]) in keys]
            if len(keep)!=len(keys) or len(keep)!=min(tier,len(rows)):
                raise Invalid("Выберите устройства, которые хотите оставить.")
        if data.get("revision")!=s["revision"]:
            raise Invalid("Подписка изменилась. Обновите страницу.")
        return await subs.execute(c,uid=uid,actor=f"user:{uid}",operation="down" if tier else "cancel_down",
            sid=sid,tier=tier,keep=keep or None,request_id=data["request_id"],revision=s["revision"])


def public_method(m):
    code=m.get("code")
    kind={"2":"sbp","sbp":"sbp","11":"card","12":"card","mir_card":"card","card":"card",
          "13":"crypto","sber_pay":"bank","mir_pay":"bank","xtr":"stars","test":"test"}.get(code,"payment")
    if kind == "stars":
        return dict(id=m["id"],title=m["title"],kind=kind,rub_per_star=m["rub_per_star"],
                    rate_num=m.get("rate_num"),rate_den=m.get("rate_den"))
    return dict(id=m["id"],title=m["title"],kind=kind)


async def quote(c,uid,p,channel="site"):
    async with c.transaction():
        await db.lock_user(c,uid)
        cfg=await c.fetchrow("SELECT order_ttl_minutes,ticket_step FROM billing_settings WHERE id=1 FOR SHARE")
        result=await checkout.price(c,uid,p)
        _,tier,_,terms,due,info=result
        methods=await checkout.available_methods(c,channel,uid,requested=p.method)
        if p.referral>due:
            raise Invalid("Сумма списания больше цены заказа.")
        tickets=None
        if p.operation in ("grant","renew"):
            tickets=raffle.preview_tickets(await raffle.ticket_context(c,uid),terms["tickets"],
                                           terms["prices"],due,p.referral)
        return dict(total=str(due),name=terms["name"],days=terms["days"],tier=tier,detail=info,tickets=tickets,
                    expires_minutes=cfg["order_ttl_minutes"],stamp=checkout.quote_identity(result,cfg,methods,channel),
                    methods=[public_method(m) for m in methods])


async def purchase(pool,uid,p,stamp,channel="site",sender=None):
    if not stamp:
        if p.method:
            async with pool.acquire(timeout=3) as c:
                await checkout.available_methods(c,channel,uid,requested=p.method)
        raise Invalid("Сначала проверьте сумму.")
    return await checkout.create(pool,uid,p,send=sender,channel=channel,expected=stamp)


async def promo(c,uid,code,sid):
    async with c.transaction():
        await db.lock_user(c,uid)
        code=promo_store.normalize(code)
        row=await c.fetchrow("""SELECT kind,grant_plan_id,grant_devices,grant_days FROM promo_codes
                               WHERE code=$1 FOR UPDATE""",code)
        if not row or row["kind"] not in ("gift","partner"):
            raise Invalid("Промокод не найден.")
        plan=row["grant_plan_id"]
        if row["kind"]=="partner" and not plan:
            plan=await c.fetchval("SELECT id FROM plans WHERE is_active AND bonus_role='promo' AND billing_period='term'")
        if not plan or not await c.fetchval("SELECT 1 FROM plans WHERE id=$1 AND billing_period='term' AND is_active FOR SHARE",plan):
            raise Invalid("Не выбран действующий тариф для промокода.")
        did=(await owned(c,uid,sid))["device_id"] if sid else None
        if row["kind"]=="gift":
            await promo_store.activate_gift_code(c,uid,code,extend_device_id=did)
        else:
            await promo_store.activate_partner_code(c,uid,code,extend_device_id=did,term_plan=plan)
        return {"done":True}


async def free_trial(c,uid):
    result=await trial_store.grant_trial(c,uid)
    return {"days":result["days"]}


def qr(text):
    import qrcode
    stream=io.BytesIO()
    qrcode.make(text).save(stream,format="PNG")
    return "data:image/png;base64,"+base64.b64encode(stream.getvalue()).decode()


# Only registered import formats may open an external application from the web cabinet.
IMPORT_PREFIX={"incy":"incy://import/", "happ":"happ://add/", "v2raytun":"v2raytun://import/"}


async def connection(pool,uid,sid,guard,base,app=None,platform=None,encrypted=False):
    row=await pool.fetchrow("""SELECT s.device_id,s.link_version,r.access,b.links_beta
          FROM subscriptions s JOIN subscription_rights r USING(id) CROSS JOIN billing_settings b
          WHERE s.user_id=$1 AND s.id=$2 AND s.slot_mode""",uid,sid,timeout=3)
    if not row or row["access"] not in ("FULL","LIFELINE"):
        raise Invalid("Подписка недоступна.")
    version=row["link_version"]
    if not base or not await guard.expose(sid,version):
        raise Invalid("Обновляем ссылку. Повторите через несколько секунд.")
    url=base.rstrip("/")+"/sub/"+slots.link(sid,version)
    catalog=project.current("apps")
    layout=catalog["os_layout"]
    active={row["app"] for group in layout.values() for row in group}
    link=None
    if app:
        if app not in active or (platform and not any(x["app"]==app for x in layout.get(platform,[]))):
            raise Invalid("Приложение недоступно для этой системы.")
        if encrypted and row["links_beta"]:
            link=await app_links.build_app_link_cached(row["device_id"],app,url,platform)
    secure=bool(link and link.encrypted and link.deeplink)
    # A plain QR always contains /sub itself. In beta, copy, QR and import must agree.
    payload=link.deeplink if secure else url
    imports={}
    if secure:
        imports[app]=payload
    else:
        for key in active:
            prefix=IMPORT_PREFIX.get(catalog["apps"][key]["encoder"])
            if prefix:
                imports[key]=prefix+url
    image=await asyncio.to_thread(qr,payload)
    if not await pool.fetchval("""SELECT 1 FROM subscriptions s JOIN subscription_rights r USING(id)
          WHERE s.id=$1 AND s.user_id=$2 AND s.link_version=$3 AND r.access IN ('FULL','LIFELINE')""",
          sid,uid,version,timeout=3):
        raise Invalid("Доступ или адрес изменился. Обновите кабинет.")
    return dict(url=payload,qr=image,imports=imports,import_url=imports.get(app),
                encrypted=secure,beta=row["links_beta"])
