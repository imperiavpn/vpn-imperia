"""One-way feed for the closed browser preview. No credentials, real accounts or node records."""
import asyncio
from datetime import datetime
import base64
import json
import logging
from pathlib import Path
import subprocess

DRAW_NUMBERS={}
FEED=Path("/run/imperia-offers62/catalog.json")
# Export in one read-only snapshot. Never accept SQL or a database name from the preview.
PUBLIC_SQL="""
SELECT json_build_object(
 'documents',(SELECT json_object_agg(section,json_build_object('rev',revision,'data',
   CASE WHEN section='project' THEN payload-'appaz_publish_base_url' ELSE payload END)) FROM content_publications),
 'plans',(SELECT coalesce(json_agg(p),'[]') FROM (
    SELECT id,name,description,sort_order,duration_days,price_tiers,base_tickets FROM plans
    WHERE is_active AND NOT is_private AND billing_period='term' AND price_tiers IS NOT NULL
       AND EXISTS(SELECT FROM plan_pools WHERE plan_id=plans.id)) p),
 'settings',(SELECT row_to_json(b) FROM (SELECT hwid_delete_cooldown_minutes,trial_enabled,trial_price,
    trial_days,trial_devices,upgrade_proration_unit,upgrade_proration_rounding,order_ttl_minutes,
    promo_cooldown_seconds,referral_enabled,first_bonus,first_threshold,referral_percent,
    allow_referral_spend,block_spend_during_draw,ticket_step,links_beta,raffle_enabled,accumulate_tickets,
    EXISTS(SELECT FROM trial_pools) AS trial_bound FROM billing_settings WHERE id=1) b),
 'draws',(SELECT coalesce(json_agg(d),'[]') FROM (
     SELECT id AS public_number,name,mode,started_at,scheduled_end_at,stopped_at,sort_by,numbers_visible,step,show_history_period
     FROM raffle_draws ORDER BY id DESC LIMIT 32) d),
 'media',(SELECT coalesce(json_agg(json_build_array(kind,name,mime,encode(content,'base64'))),'[]')
    FROM project_media m WHERE EXISTS (SELECT FROM content_publications p
      WHERE strpos(p.payload::text,'/media/'||m.kind||'/'||m.name)>0)),
 'copy',(SELECT coalesce(json_object_agg(key,value),'{}') FROM site_content
         WHERE lang='ru' AND key LIKE 'client.%'),
 'legal',(SELECT coalesce(json_object_agg(key,text),'{}') FROM bot_messages
          WHERE key IN ('privacy_policy','terms_of_service'))
)
"""


def export():
    result=subprocess.run(["/usr/bin/psql","-XqAt","-v","ON_ERROR_STOP=1","-p","55434","-d","imperiabase",
        "-c","BEGIN READ ONLY; SET LOCAL statement_timeout='4s';"+PUBLIC_SQL+"; COMMIT"],
        stdout=subprocess.PIPE,timeout=8,check=True)
    data=result.stdout
    if len(data)>32*1024*1024 or not json.loads(data)["documents"]:
        raise RuntimeError("Empty or oversized preview feed")
    if not FEED.exists() or FEED.read_bytes()!=data:
        temp=FEED.with_suffix(".tmp")
        temp.write_bytes(data)
        temp.replace(FEED)


async def sync_draws(c,source):
    """Keep local keys. No participant IDs, ticket counters, phones, entries or tickets."""
    from stores import raffle
    rows=await c.fetch("""SELECT * FROM jsonb_to_recordset($1::jsonb) d(
        name text,mode text,started_at timestamptz,scheduled_end_at timestamptz,
        stopped_at timestamptz,sort_by text,numbers_visible boolean,step numeric,show_history_period boolean)
        ORDER BY started_at DESC""",json.dumps(source))
    by_start={r["started_at"]:r for r in rows}
    opens=[r for r in rows if r["stopped_at"] is None]
    if len(opens)>1 or len(by_start)!=len(rows):
        raise ValueError("Ambiguous preview draw")
    current=await c.fetchrow("SELECT * FROM raffle_draws WHERE stopped_at IS NULL FOR UPDATE")
    if current:
        match=by_start.get(current["started_at"])
        if not match or match["stopped_at"]:
            at=match["stopped_at"] if match else await c.fetchval("SELECT clock_timestamp()")
            await raffle.stop(c,current,at,"preview:catalog",match["sort_by"] if match else None)
    if opens:
        r=opens[0]
        exists=await c.fetchval("SELECT id FROM raffle_draws WHERE started_at=$1",r["started_at"])
        if exists is None:
            await c.execute("""INSERT INTO raffle_draws
                (name,mode,started_at,scheduled_end_at,sort_by,numbers_visible,step)
                VALUES($1,$2,$3,$4,$5,$6,$7)""",r["name"],r["mode"],r["started_at"],
                r["scheduled_end_at"],r["sort_by"],r["numbers_visible"],r["step"])
        else:
            await c.execute("""UPDATE raffle_draws SET scheduled_end_at=$2,sort_by=$3
                WHERE id=$1 AND stopped_at IS NULL""",exists,r["scheduled_end_at"],r["sort_by"])
    # The preview has no background billing worker. Finalize only its own tickets.
    await raffle.current(c)
    await c.execute("""UPDATE raffle_draws a SET numbers_visible=v.visible,show_history_period=v.show_period
        FROM unnest($1::timestamptz[],$2::boolean[],$3::boolean[]) v(started,visible,show_period)
        WHERE a.started_at=v.started AND (a.numbers_visible,a.show_history_period)
            IS DISTINCT FROM (v.visible,v.show_period)""",
        [r["started_at"] for r in rows],[r["numbers_visible"] for r in rows],
        [bool(r["show_history_period"]) for r in rows])


def preview_methods(doc):
    if doc["methods"]:
        return doc
    return {"methods":[dict(id=key,provider="platega",title=title,code=code,enabled=True,site=True,bot=False)
        for key,title,code in (("demo","СБП","2"),("demo_card","Карта","11"),("demo_crypto","Криптовалюта","13"))]}


async def apply(pool,d):
    from stores import project_settings
    async with pool.acquire(timeout=4) as c,c.transaction():
        if not await c.fetchval("SELECT current_user='imperia_client62' AND current_database()='imperia_client62'"):
            raise RuntimeError("Refusing to import outside the preview")
        await c.execute("SET LOCAL statement_timeout='5s'")
        for section,row in d["documents"].items():
            doc=row["data"]
            if section=="project":
                doc["appaz_publish_base_url"]=""
            rev=row["rev"]
            if section=="payments":
                doc=preview_methods(doc)
                # Independent local revision, including the upgrade from the original single demo method.
                rev*=2
            await c.execute("""INSERT INTO content_revisions(section,revision,payload,actor)
                VALUES($1,$2,$3,'preview') ON CONFLICT DO NOTHING""",section,rev,json.dumps(doc))
            await c.execute("UPDATE project_settings SET revision=$2 WHERE section=$1 AND revision<$2",section,rev)
        for kind,name,mime,data in d["media"]:
            await c.execute("INSERT INTO project_media(kind,name,mime,content) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING",
                            kind,name,mime,base64.b64decode(data))
        from stores.site_content_store import CLIENT_COPY, validate_copy
        if "copy" in d:
            for name,spec in CLIENT_COPY.items():
                key="client."+name
                value=d["copy"].get(key,"")
                validate_copy(name,value)
                await c.execute("""INSERT INTO site_content(key,lang,value,title,placeholders,updated_at,updated_by)
                       VALUES($1,'ru',$2,$3,$4,now(),'preview')
                       ON CONFLICT(key,lang) DO UPDATE SET value=excluded.value,updated_at=now()
                       WHERE site_content.value IS DISTINCT FROM excluded.value""",
                       key,value,spec["title"],spec["placeholders"])
        for key,text in d["legal"].items():
            await c.execute("""INSERT INTO bot_messages(key,title,text) VALUES($1,$1,$2)
                           ON CONFLICT(key) DO UPDATE SET text=excluded.text""",key,text)
        plan_ids=[p["id"] for p in d["plans"]]
        await c.execute("UPDATE plans SET is_active=false WHERE is_active AND NOT id=ANY($1::int[])",plan_ids)
        await c.execute("""INSERT INTO plans(id,name,description,duration_days,price_tiers,sort_order,base_tickets,
               billing_period,price_per_day,is_active,is_private)
           SELECT id,name,description,duration_days,price_tiers,sort_order,base_tickets,'term',0,true,false
           FROM jsonb_to_recordset($1::jsonb) p(id int,name text,description text,duration_days int,
                  price_tiers jsonb,sort_order int,base_tickets int)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name,description=excluded.description,
             duration_days=excluded.duration_days,price_tiers=excluded.price_tiers,sort_order=excluded.sort_order,
             base_tickets=excluded.base_tickets,is_active=true,is_private=false""",json.dumps(d["plans"]))
        await c.execute("INSERT INTO plan_pools(plan_id,pool_id) SELECT unnest($1::int[]),1 ON CONFLICT DO NOTHING",plan_ids)
        s=d["settings"]
        await c.execute("""UPDATE billing_settings b SET
            hwid_delete_cooldown_minutes=d.hwid_delete_cooldown_minutes,
            trial_enabled=d.trial_enabled,trial_price=d.trial_price,trial_days=d.trial_days,
            trial_devices=d.trial_devices,upgrade_proration_unit=d.upgrade_proration_unit,
            upgrade_proration_rounding=d.upgrade_proration_rounding,order_ttl_minutes=d.order_ttl_minutes,
            promo_cooldown_seconds=d.promo_cooldown_seconds,referral_enabled=d.referral_enabled,
            first_bonus=d.first_bonus,first_threshold=d.first_threshold,referral_percent=d.referral_percent,
            allow_referral_spend=d.allow_referral_spend,block_spend_during_draw=d.block_spend_during_draw,
            ticket_step=d.ticket_step,links_beta=d.links_beta
            FROM jsonb_populate_record(NULL::billing_settings,$1) d WHERE b.id=1""",json.dumps(s))
        if "draws" in d:
            await c.execute("""UPDATE billing_settings SET raffle_enabled=$1,accumulate_tickets=$2 WHERE id=1""",
                            s["raffle_enabled"],s["accumulate_tickets"])
            await sync_draws(c,d["draws"])
        await c.execute("DELETE FROM trial_pools WHERE trial_id=1")
        if s["trial_bound"] and s["trial_enabled"]:
            await c.execute("""INSERT INTO trial_settings(id,enabled,duration_days,price,device_limit)
              SELECT id,true,trial_days,trial_price,trial_devices FROM billing_settings WHERE id=1
              ON CONFLICT(id) DO UPDATE SET enabled=true,duration_days=excluded.duration_days,
                price=excluded.price,device_limit=excluded.device_limit""")
            await c.execute("INSERT INTO trial_pools(trial_id,pool_id) VALUES(1,1)")
    if "draws" in d:
        DRAW_NUMBERS.clear()
        DRAW_NUMBERS.update({datetime.fromisoformat(r["started_at"]):r["public_number"]
                             for r in d["draws"] if r.get("public_number")})
    await project_settings.refresh(pool)


async def follow(pool):
    previous=None
    while True:
        try:
            stamp=await asyncio.to_thread(lambda:FEED.stat().st_mtime_ns)
            if stamp!=previous:
                data=await asyncio.to_thread(lambda:json.loads(FEED.read_bytes()))
                await apply(pool,data)
                previous=stamp
                logging.info("Preview feed applied")
        except Exception as exc:
            logging.error("Preview feed unavailable: %s",type(exc).__name__)
        await asyncio.sleep(3)


if __name__=="__main__":
    export()
