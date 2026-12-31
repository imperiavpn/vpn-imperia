"""Only additive changes. No backfill of bearer credentials or raw HWIDs."""
from core import config

PASSWORD_INDEX="""CREATE INDEX IF NOT EXISTS customer_google_login ON users(lower(google_email))
 WHERE google_id IS NOT NULL AND email IS NULL"""

PROFILE_DDL = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name varchar(255),
 ADD COLUMN IF NOT EXISTS last_name varchar(255);
CREATE INDEX IF NOT EXISTS account_merges_occurred ON account_merges(occurred_at DESC);
"""

EVENT_DDL = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS primary_identity text CHECK(primary_identity IN ('email','telegram')),
 ADD COLUMN IF NOT EXISTS event_name text;
ALTER TABLE account_merges ADD COLUMN IF NOT EXISTS event_name text,
 ADD COLUMN IF NOT EXISTS source_name text, ADD COLUMN IF NOT EXISTS owner_name text;
ALTER TABLE transactions ADD COLUMN IF NOT EXISTS event_name text;
ALTER TABLE devices ADD COLUMN IF NOT EXISTS event_name text;
ALTER TABLE devices_history ADD COLUMN IF NOT EXISTS event_name text;

CREATE OR REPLACE FUNCTION event_identity(u users) RETURNS text LANGUAGE sql STABLE AS $$
 SELECT coalesce(
   CASE WHEN u.primary_identity='email' THEN coalesce(nullif(u.email,''),nullif(u.google_email,'')) END,
   CASE WHEN u.tg_id IS NOT NULL THEN coalesce('@'||nullif(ltrim(u.username,'@'),''),
     nullif(u.full_name,''), 'Telegram ID '||u.tg_id) END,
   nullif(u.email,''),nullif(u.google_email,''),nullif(u.login,''),nullif(u.username,''),
   '#'||u.user_short,'ID '||u.user_id)
$$;

-- Freeze at INSERT, before a merge can move foreign keys or refresh the Telegram profile.
CREATE OR REPLACE FUNCTION capture_event_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' THEN
   NEW.event_name:=OLD.event_name;
   IF TG_TABLE_NAME='account_merges' THEN
     NEW.source_name:=OLD.source_name;
     NEW.owner_name:=OLD.owner_name;
   END IF;
 ELSIF TG_TABLE_NAME='users' THEN
   NEW.event_name:=event_identity(NEW::users);
 ELSIF TG_TABLE_NAME='account_merges' THEN
   SELECT event_identity(u),coalesce(u.email,u.google_email),
     coalesce('@'||nullif(ltrim(u.username,'@'),''),nullif(u.full_name,''),'Telegram ID '||u.tg_id)
   INTO NEW.event_name,NEW.owner_name,NEW.source_name FROM users u WHERE u.user_id=NEW.kept_id;
 ELSE
   SELECT event_identity(u) INTO NEW.event_name FROM users u WHERE u.user_id=NEW.user_id;
   NEW.event_name:=coalesce(NEW.event_name,'ID '||NEW.user_id);
 END IF;
 RETURN NEW;
END $$;
"""

# Executed once, before installing the immutable-column triggers. A purchase predating
# the email account necessarily belongs to the original Telegram account.
EVENT_BACKFILL = """
UPDATE users u SET primary_identity=CASE WHEN m.actor_id=m.kept_id THEN 'email' ELSE 'telegram' END
 FROM account_merges m WHERE u.user_id=m.kept_id AND u.primary_identity IS NULL;
UPDATE account_merges m SET owner_name=coalesce(m.report->>'email_label',u.email,u.google_email),
 source_name=coalesce(nullif(regexp_replace(m.report->>'telegram_label',' [(]TG [0-9]+[)]$',''),''),
   '@'||nullif(ltrim(o.username,'@'),''),nullif(o.full_name,''),
   CASE WHEN u.tg_id::text=m.report->>'telegram' THEN
       coalesce('@'||nullif(ltrim(u.username,'@'),''),nullif(u.full_name,'')) END,
   'Telegram ID '||(m.report->>'telegram'))
 FROM users u,users o WHERE m.kept_id=u.user_id AND m.source_id=o.user_id;
UPDATE account_merges m SET event_name=coalesce(
 CASE WHEN m.actor_id=m.kept_id THEN m.owner_name ELSE m.source_name END,event_identity(u)),
 owner_name=coalesce(m.owner_name,u.email,u.google_email)
 FROM users u WHERE m.kept_id=u.user_id AND m.event_name IS NULL;
UPDATE users u SET event_name=coalesce((SELECT m.source_name FROM account_merges m WHERE m.source_id=u.user_id LIMIT 1),
 (SELECT m.owner_name FROM account_merges m WHERE m.kept_id=u.user_id LIMIT 1),event_identity(u))
 WHERE u.event_name IS NULL;
"""

async def migrate_events(c):
    await c.execute(EVENT_DDL)
    if await c.fetchval("""SELECT EXISTS(SELECT FROM pg_trigger WHERE tgrelid='users'::regclass
                            AND tgname='capture_event_name')"""):
        return
    await c.execute(EVENT_BACKFILL)
    for table,when in (("transactions","created_at"),("devices","created_at"),("devices_history","deleted_at")):
        await c.execute(f"""UPDATE {table} t SET event_name=coalesce(
           CASE WHEN t.{when}<u.created_at THEN m.source_name
                WHEN t.{when}<m.occurred_at THEN u.event_name END,event_identity(u))
           FROM users u LEFT JOIN account_merges m ON m.kept_id=u.user_id
           WHERE u.user_id=t.user_id AND t.event_name IS NULL""")
    for table in ("users","transactions","devices","devices_history","account_merges"):
        columns="event_name,source_name,owner_name" if table=="account_merges" else "event_name"
        await c.execute(f"""CREATE TRIGGER capture_event_name BEFORE INSERT OR UPDATE OF {columns}
                            ON {table} FOR EACH ROW EXECUTE FUNCTION capture_event_identity()""")


DDL = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at timestamptz,
 ADD COLUMN IF NOT EXISTS terms_source text CHECK (terms_source IN ('bot','web'));
CREATE TABLE IF NOT EXISTS offer_revision(
 id smallint PRIMARY KEY CHECK(id=1), revision bigint NOT NULL);
INSERT INTO offer_revision VALUES(1,1) ON CONFLICT DO NOTHING;
CREATE OR REPLACE FUNCTION bump_offer_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 UPDATE offer_revision SET revision=revision+1 WHERE id=1;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER customer_offer_changed AFTER INSERT OR UPDATE OR DELETE ON plans
 FOR EACH STATEMENT EXECUTE FUNCTION bump_offer_revision();
CREATE OR REPLACE TRIGGER customer_plan_binding AFTER INSERT OR UPDATE OR DELETE ON plan_pools
 FOR EACH STATEMENT EXECUTE FUNCTION bump_offer_revision();
CREATE OR REPLACE TRIGGER customer_trial_binding AFTER INSERT OR UPDATE OR DELETE ON trial_pools
 FOR EACH STATEMENT EXECUTE FUNCTION bump_offer_revision();
CREATE OR REPLACE TRIGGER customer_trial_changed AFTER UPDATE OF trial_days,trial_price,trial_enabled,trial_devices
 ON billing_settings FOR EACH STATEMENT EXECUTE FUNCTION bump_offer_revision();

CREATE TABLE IF NOT EXISTS customer_sessions(
 digest text PRIMARY KEY, user_id bigint NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
 generation bigint NOT NULL, expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS client_session_expiry ON customer_sessions(expires_at);
CREATE INDEX IF NOT EXISTS client_session_owner ON customer_sessions(user_id);
ALTER TABLE customer_sessions ADD COLUMN IF NOT EXISTS mini boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS mini_launches(digest text PRIMARY KEY, expires_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS mini_expiry ON mini_launches(expires_at);
CREATE TABLE IF NOT EXISTS google_requests(
 id uuid PRIMARY KEY, binding text NOT NULL, owner_id bigint REFERENCES users(user_id) ON DELETE CASCADE,
 mini boolean NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(), expires_at timestamptz NOT NULL,
 nonce text NOT NULL, verifier text NOT NULL, challenge text UNIQUE, browser text, code_hash text UNIQUE,
 subject text, email text, attempts smallint NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS google_request_expiry ON google_requests(expires_at);
CREATE INDEX IF NOT EXISTS google_request_owner ON google_requests(owner_id);
CREATE TABLE IF NOT EXISTS telegram_login_requests(
 id uuid PRIMARY KEY, browser_hash text NOT NULL, challenge text UNIQUE,
 email text, telegram_id bigint, proof text, ref text, attach bigint,
 attempts integer NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 expires_at timestamptz NOT NULL, consumed_at timestamptz,
 CHECK (email IS NULL OR telegram_id IS NULL));
CREATE INDEX IF NOT EXISTS login_expiry ON telegram_login_requests(expires_at);
CREATE INDEX IF NOT EXISTS login_browser ON telegram_login_requests(browser_hash) WHERE consumed_at IS NULL;

-- Compacted transactional change log. Older transactions cannot be skipped by
-- readers advancing to the snapshot's xmin rather than the largest sequence.
CREATE TABLE IF NOT EXISTS sub_link_versions(
 sid bigint PRIMARY KEY, version bigint NOT NULL, stamp bigint NOT NULL,
 event bigserial UNIQUE NOT NULL);
CREATE INDEX IF NOT EXISTS sub_link_stamp ON sub_link_versions(stamp,sid);
CREATE OR REPLACE FUNCTION notify_subscription_link() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN
   IF NOT OLD.slot_mode THEN RETURN NULL; END IF;
   INSERT INTO sub_link_versions(sid,version,stamp)
   VALUES(OLD.id,-1,pg_current_xact_id()::text::bigint)
   ON CONFLICT(sid) DO UPDATE SET version=-1, stamp=excluded.stamp, event=excluded.event;
 ELSE
   IF TG_OP='UPDATE' AND NEW.link_version=OLD.link_version AND NEW.slot_mode=OLD.slot_mode
     THEN RETURN NULL; END IF;
   INSERT INTO sub_link_versions(sid,version,stamp)
   VALUES(NEW.id,CASE WHEN NEW.slot_mode THEN NEW.link_version ELSE -1 END,pg_current_xact_id()::text::bigint)
   ON CONFLICT(sid) DO UPDATE SET version=excluded.version, stamp=excluded.stamp, event=excluded.event;
 END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER customer_link_change AFTER INSERT OR UPDATE OF link_version,slot_mode OR DELETE
 ON subscriptions FOR EACH ROW EXECUTE FUNCTION notify_subscription_link();
INSERT INTO sub_link_versions(sid,version,stamp)
 SELECT id,link_version,pg_current_xact_id()::text::bigint FROM subscriptions WHERE slot_mode
 ON CONFLICT(sid) DO NOTHING;
"""

async def migrate(c):
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='30s'")
        await c.execute("SELECT pg_advisory_xact_lock(620062)")
        if not await c.fetchval("""SELECT EXISTS(SELECT FROM pg_attribute
                WHERE attrelid='billing_settings'::regclass
                AND attname='hwid_delete_cooldown_minutes' AND NOT attisdropped)"""):
            minutes = int(config.SUB_HWID_DELETE_COOLDOWN_H)*60
            if not 0 <= minutes <= 525600:
                raise ValueError("Проверьте прежний срок блокировки HWID.")
            await c.execute("""ALTER TABLE billing_settings ADD COLUMN hwid_delete_cooldown_minutes
                integer NOT NULL DEFAULT 60 CHECK(hwid_delete_cooldown_minutes BETWEEN 0 AND 525600)""")
            if minutes != 60:
                await c.execute("UPDATE billing_settings SET hwid_delete_cooldown_minutes=$1",minutes)
        from stores import telegram_schema
        await c.execute(DDL)
        await c.execute(PASSWORD_INDEX)
        await c.execute(PROFILE_DDL)
        await migrate_events(c)
        from stores import auth_policy
        await c.execute(auth_policy.DDL)
        await auth_policy.seed(c)
        await c.execute(telegram_schema.DDL)
        await telegram_schema.migrate_phrases(c)
        from stores import legal
        await legal.seed(c)
