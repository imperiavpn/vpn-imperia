"""Only additive changes. No backfill of bearer credentials or raw HWIDs."""
from core import config

DDL = """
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
        await c.execute(telegram_schema.DDL)
