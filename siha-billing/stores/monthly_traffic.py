"""UTC calendar counters for HWID subscriptions. Independent of panel resets and renewals."""
import base64
import json
import re

LINK_DDL="""
ALTER TABLE billing_settings
 ADD COLUMN IF NOT EXISTS profile_telegram_enabled boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS profile_telegram_url text NOT NULL DEFAULT '',
 ADD COLUMN IF NOT EXISTS profile_links jsonb NOT NULL DEFAULT '{}'::jsonb;
"""

# The same capabilities drive the editor, validation, and all /sub response paths.
# INCY's premium-url is a standalone third button, unlike the text-dependent announce-url.
LINK_LABELS={"web":"Сайт","telegram":"Telegram бот / канал","support":"Поддержка"}
CLIENT_LINKS={
    "v2raytun":("v2RayTun",(("announce-url","Объявление","telegram"),)),
    "happ":("Happ",(("profile-web-page-url","Сайт","web"),("support-url","Поддержка","telegram"))),
    "incy":("INCY",(("profile-web-page-url","Сайт","web"),("premium-url","Премиум","telegram"),
                    ("support-url","Поддержка","support"))),
}


def layout(saved):
    if isinstance(saved,str):
        saved=json.loads(saved)
    if not isinstance(saved,dict) or set(saved)-CLIENT_LINKS.keys():
        raise ValueError("header_layout")
    result={}
    for key,(_,slots) in CLIENT_LINKS.items():
        values=saved.get(key,[slot[2] for slot in slots])
        if (not isinstance(values,list) or len(values)!=len(slots) or
                any(v not in (*LINK_LABELS,"off") for v in values)):
            raise ValueError("header_layout")
        result[key]=values
    return result


def client_links():
    return [{"id":k,"title":title,"slots":[dict(header=h,label=name) for h,name,_ in slots]}
            for k,(title,slots) in CLIENT_LINKS.items()]


def publication(row,kind,ua=""):
    app=kind
    if kind in (None,"generic"):
        app=next((k for k in CLIENT_LINKS if re.search(r"(?<![a-z0-9])"+re.escape(k)+r"(?![a-z0-9])",ua,re.I)),None)
    out={}
    message=row.get("profile_announce","") if row.get("profile_announce_enabled") else ""
    if app in CLIENT_LINKS:
        choices=layout(row.get("profile_links") or {})[app]
        for (header,_,_),source in zip(CLIENT_LINKS[app][1],choices):
            if source=="off" or not row.get(f"profile_{source}_enabled"):
                continue
            url=row.get(f"profile_{source}_url")
            if url:
                out[header]=url
                if header=="announce-url" and not message:
                    message=LINK_LABELS[source]
    if message:
        if app in ("happ","incy"):
            message=message[:200]
        out["announce"]="base64:"+base64.b64encode(message.encode()).decode()
    return out


SCHEMA=LINK_DDL+"""
ALTER TABLE billing_settings
 ADD COLUMN IF NOT EXISTS slot_month_gb int NOT NULL DEFAULT 1024 CHECK(slot_month_gb BETWEEN 0 AND 10000000),
 ADD COLUMN IF NOT EXISTS profile_web_enabled boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS profile_web_url text NOT NULL DEFAULT '',
 ADD COLUMN IF NOT EXISTS profile_support_enabled boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS profile_support_url text NOT NULL DEFAULT '',
 ADD COLUMN IF NOT EXISTS profile_announce_enabled boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS profile_announce text NOT NULL DEFAULT '';
ALTER TABLE lifeline_clients
 ADD COLUMN IF NOT EXISTS meter_up bigint NOT NULL DEFAULT 0,
 ADD COLUMN IF NOT EXISTS meter_down bigint NOT NULL DEFAULT 0,
 ADD COLUMN IF NOT EXISTS meter_at timestamptz;
CREATE TABLE IF NOT EXISTS subscription_months(
 sid bigint NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
 month_utc date NOT NULL, uploaded bigint NOT NULL CHECK(uploaded>=0),
 downloaded bigint NOT NULL CHECK(downloaded>=0), dirty boolean NOT NULL DEFAULT true,
 blocked boolean NOT NULL DEFAULT false, PRIMARY KEY(sid,month_utc));
CREATE INDEX IF NOT EXISTS subscription_month_dirty ON subscription_months(month_utc,sid) WHERE dirty;
CREATE INDEX IF NOT EXISTS subscription_month_blocked ON subscription_months(month_utc,sid) WHERE blocked;
CREATE OR REPLACE FUNCTION slot_current_month() RETURNS date LANGUAGE sql STABLE AS $$
 SELECT date_trunc('month',statement_timestamp() AT TIME ZONE 'UTC')::date
$$;
-- One transition table per INSERT, including multi-slot, multi-user collector batches.
CREATE OR REPLACE FUNCTION slot_count_traffic() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO subscription_months(sid,month_utc,uploaded,downloaded)
 SELECT s.id,date_trunc('month',d.captured_at AT TIME ZONE 'UTC')::date,
        sum(d.delta_up_bytes),sum(d.delta_down_bytes)
 FROM incoming_traffic d JOIN subscriptions s ON s.device_id=d.device_id AND s.slot_mode
 GROUP BY 1,2 HAVING sum(d.delta_up_bytes+d.delta_down_bytes)>0 ORDER BY 1,2
 ON CONFLICT(sid,month_utc) DO UPDATE SET
  uploaded=subscription_months.uploaded+excluded.uploaded,
  downloaded=subscription_months.downloaded+excluded.downloaded,dirty=true;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER slot_meter_insert AFTER INSERT ON device_traffic_snapshots
 REFERENCING NEW TABLE AS incoming_traffic FOR EACH STATEMENT EXECUTE FUNCTION slot_count_traffic();

CREATE OR REPLACE VIEW subscription_meter AS
 SELECT z.*,cap>0 AND uploaded+downloaded>=cap AS exhausted FROM (
 SELECT s.id AS sid,coalesce(m.uploaded,0) uploaded,coalesce(m.downloaded,0) downloaded,
   trunc(coalesce(nullif((a.quota_tiers->>p.tier::text)::numeric,0),
         nullif(a.data_quota_gb,0)::numeric,b.slot_month_gb)*1073741824::numeric)::bigint cap
 FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
 LEFT JOIN plans a ON a.id=s.plan_id
 JOIN billing_settings b ON b.id=1
 LEFT JOIN subscription_months m ON m.sid=s.id AND m.month_utc=slot_current_month()
 WHERE s.slot_mode) z;
CREATE OR REPLACE FUNCTION slot_meter_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='billing_settings' THEN
  UPDATE subscription_months SET dirty=true WHERE month_utc=slot_current_month();
 ELSIF TG_TABLE_NAME='plans' THEN
  UPDATE subscription_months m SET dirty=true FROM subscriptions s
   WHERE s.id=m.sid AND s.plan_id=NEW.id AND month_utc=slot_current_month();
 ELSE
  UPDATE subscription_months SET dirty=true WHERE sid=NEW.subscription_id AND month_utc=slot_current_month();
 END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER meter_defaults AFTER UPDATE OF slot_month_gb ON billing_settings
 FOR EACH ROW WHEN (OLD.slot_month_gb IS DISTINCT FROM NEW.slot_month_gb) EXECUTE FUNCTION slot_meter_changed();
CREATE OR REPLACE TRIGGER meter_plan AFTER UPDATE OF data_quota_gb,quota_tiers ON plans
 FOR EACH ROW EXECUTE FUNCTION slot_meter_changed();
CREATE OR REPLACE TRIGGER meter_tier AFTER UPDATE OF tier ON subscription_periods
 FOR EACH ROW EXECUTE FUNCTION slot_meter_changed();
CREATE OR REPLACE FUNCTION slot_meter_period_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 UPDATE subscription_months SET dirty=true WHERE sid=NEW.id AND month_utc=slot_current_month();
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER meter_period AFTER UPDATE OF active_period_id,plan_id ON subscriptions
 FOR EACH ROW EXECUTE FUNCTION slot_meter_period_changed();
"""

BACKFILL="""
INSERT INTO subscription_months(sid,month_utc,uploaded,downloaded)
SELECT s.id,slot_current_month(),sum(d.delta_up_bytes),sum(d.delta_down_bytes)
FROM device_traffic_snapshots d JOIN subscriptions s ON s.device_id=d.device_id AND s.slot_mode
WHERE d.captured_at>=slot_current_month()::timestamp AT TIME ZONE 'UTC'
 AND d.captured_at<=statement_timestamp()
GROUP BY s.id ON CONFLICT DO NOTHING
"""


async def migrate(c):
    first=not await c.fetchval("SELECT to_regclass('subscription_months') IS NOT NULL")
    await c.execute(SCHEMA)
    if first:
        await c.execute(BACKFILL)


async def life_samples(c,node,samples,at):
    # Lifeline identities have their own counters. Reuse the same snapshot pipeline.
    rows=[row for row in samples if row[0].startswith("lifeline-")]
    if not rows:
        return
    names,up,down=map(list,zip(*rows))
    await c.execute("""
        WITH old AS MATERIALIZED (
          SELECT l.slot_id,s.device_id,s.user_id,f.u,f.d,
           CASE WHEN f.u<l.meter_up THEN f.u ELSE f.u-l.meter_up END du,
           CASE WHEN f.d<l.meter_down THEN f.d ELSE f.d-l.meter_down END dd
          FROM unnest($2::text[],$3::bigint[],$4::bigint[]) f(email,u,d)
          JOIN lifeline_clients l ON l.email=f.email AND l.server_id=$1
          JOIN subscription_slots z ON z.id=l.slot_id JOIN subscriptions s ON s.id=z.subscription_id
          WHERE l.meter_at IS NULL OR l.meter_at<$5 ORDER BY l.slot_id FOR UPDATE OF l
        ), delta AS (
          UPDATE lifeline_clients l SET meter_up=o.u,meter_down=o.d,meter_at=$5
          FROM old o WHERE l.slot_id=o.slot_id RETURNING o.*
        )
        INSERT INTO device_traffic_snapshots(device_id,user_id,server_id,captured_at,
            up_bytes,down_bytes,delta_up_bytes,delta_down_bytes)
        SELECT device_id,user_id,$1,$5,sum(u),sum(d),sum(du),sum(dd)
        FROM delta GROUP BY device_id,user_id HAVING sum(du+dd)>0
    """,node,names,up,down,at,timeout=5)


async def reconcile(pool):
    # Requeue existing identities only when crossing a threshold, including month rollover.
    # A worker retry always reads the current rights (including independent admin bans).
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'")
        return await c.fetchval("""
          WITH due AS MATERIALIZED (
            SELECT sid,month_utc,blocked FROM subscription_months
            WHERE dirty OR (blocked AND month_utc<slot_current_month())
            ORDER BY month_utc,sid LIMIT 256 FOR UPDATE SKIP LOCKED
          ), checked AS (
            UPDATE subscription_months m SET dirty=false,
              blocked=(q.month_utc=slot_current_month() AND coalesce(v.exhausted,false))
            FROM due q LEFT JOIN subscription_meter v ON v.sid=q.sid
            WHERE m.sid=q.sid AND m.month_utc=q.month_utc
            RETURNING m.sid,q.blocked IS DISTINCT FROM m.blocked AS changed
          ), affected AS MATERIALIZED (
            SELECT DISTINCT sid FROM checked WHERE changed
          ), resume AS (
            UPDATE subscriptions s SET sync_at=now() FROM affected a
            WHERE s.id=a.sid AND s.sync_state='disabled' AND s.paid_until>now()
              AND NOT EXISTS(SELECT FROM subscription_meter m WHERE m.sid=s.id AND m.exhausted)
          ), jobs AS (
            UPDATE subscription_slot_nodes n SET due_at=now(),attempts=0,error=NULL,ticket=n.ticket+1
            FROM subscription_slots z JOIN affected a ON z.subscription_id=a.sid
            WHERE z.id=n.slot_id AND z.revoked_at IS NULL
          ), life AS (
            UPDATE lifeline_clients l SET verify_at=now()
            FROM subscription_slots z JOIN affected a ON z.subscription_id=a.sid
            WHERE z.id=l.slot_id AND NOT l.retiring
          )
          SELECT count(*) FROM affected
        """,timeout=6)


def headers(row,expiry,*,kind=None,ua=""):
    until=int(expiry.timestamp()) if expiry else 0
    out={"subscription-userinfo":f"upload={row['uploaded']}; download={row['downloaded']}; total={row['cap']}; expire={until}"}
    out.update(publication(row,kind,ua))
    return out
