"""Additive migration. Existing paid clients keep their identity until explicitly migrated."""
SQL = """
ALTER TABLE billing_settings
 ADD COLUMN IF NOT EXISTS slot_ip_limit int NOT NULL DEFAULT 4 CHECK(slot_ip_limit BETWEEN 1 AND 100),
 ADD COLUMN IF NOT EXISTS slot_rotate_hours int NOT NULL DEFAULT 24 CHECK(slot_rotate_hours BETWEEN 1 AND 8760),
 ADD COLUMN IF NOT EXISTS slot_force_hours int NOT NULL DEFAULT 72 CHECK(slot_force_hours BETWEEN 1 AND 8760),
 ADD COLUMN IF NOT EXISTS slot_profile_hours int NOT NULL DEFAULT 12 CHECK(slot_profile_hours BETWEEN 1 AND 168),
 ADD COLUMN IF NOT EXISTS template_minutes int NOT NULL DEFAULT 15 CHECK(template_minutes BETWEEN 1 AND 1440),
 ADD COLUMN IF NOT EXISTS traffic_seconds int NOT NULL DEFAULT 3600 CHECK(traffic_seconds BETWEEN 15 AND 3600),
 ADD COLUMN IF NOT EXISTS slot_revision bigint NOT NULL DEFAULT 1;
ALTER TABLE billing_settings ALTER COLUMN traffic_seconds SET DEFAULT 3600;
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS slot_mode boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS link_version bigint NOT NULL DEFAULT 0;
ALTER TABLE subscriptions ALTER COLUMN slot_mode SET DEFAULT true;
ALTER TABLE subscriptions ALTER COLUMN link_version SET DEFAULT 1;

CREATE TABLE IF NOT EXISTS subscription_slots(
 id bigserial PRIMARY KEY,
 subscription_id bigint NOT NULL REFERENCES subscriptions(id),
 slot_num bigint NOT NULL CHECK(slot_num>0),
 hwid_hash text NOT NULL,
 panel_email text NOT NULL UNIQUE,
 sealed text NOT NULL CHECK(left(sealed,3)='f1:'),
 generation bigint NOT NULL DEFAULT 1,
 created_at timestamptz NOT NULL DEFAULT now(),
 rotated_at timestamptz NOT NULL DEFAULT now(),
 last_seen_at timestamptz NOT NULL DEFAULT now(),
 revoked_at timestamptz,
 UNIQUE(subscription_id,slot_num)
);
CREATE UNIQUE INDEX IF NOT EXISTS slot_hwid_live ON subscription_slots(subscription_id,hwid_hash)
 WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS slot_rotation_due ON subscription_slots(rotated_at,id) WHERE revoked_at IS NULL;
CREATE TABLE IF NOT EXISTS node_outbound_templates(
 server_id int REFERENCES servers(id) ON DELETE CASCADE,
 inbound_id int NOT NULL,
 title text NOT NULL, outbound jsonb NOT NULL,
 PRIMARY KEY(server_id,inbound_id)
);
CREATE TABLE IF NOT EXISTS subscription_node_sync(
 server_id int PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
 revision bigint NOT NULL DEFAULT 0,
 snapshot text, checked_at timestamptz, requested_at timestamptz,
 error text, traffic_at timestamptz, traffic_error text
);
ALTER TABLE subscription_node_sync
 ADD COLUMN IF NOT EXISTS structure_revision text,
 ADD COLUMN IF NOT EXISTS probe_email text,
 ADD COLUMN IF NOT EXISTS probe_started_at timestamptz;
CREATE TABLE IF NOT EXISTS subscription_slot_nodes(
 slot_id bigint REFERENCES subscription_slots(id),
 server_id int REFERENCES servers(id) ON DELETE CASCADE,
 generation bigint NOT NULL DEFAULT 0, template_revision bigint NOT NULL DEFAULT 0,
 active boolean NOT NULL DEFAULT false, ticket bigint NOT NULL DEFAULT 1,
 due_at timestamptz DEFAULT now(), attempts int NOT NULL DEFAULT 0, error text,
 up_last bigint NOT NULL DEFAULT 0, down_last bigint NOT NULL DEFAULT 0,
 up_sum bigint NOT NULL DEFAULT 0, down_sum bigint NOT NULL DEFAULT 0,
 sampled_at timestamptz, synced_at timestamptz,
 PRIMARY KEY(slot_id,server_id)
);
CREATE INDEX IF NOT EXISTS slot_jobs_due ON subscription_slot_nodes(due_at,slot_id) WHERE due_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS slot_jobs_server ON subscription_slot_nodes(server_id,slot_id);
CREATE INDEX IF NOT EXISTS slot_due_by_server ON subscription_slot_nodes(server_id,due_at,slot_id)
 WHERE due_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS subscription_worker_heartbeat(
 id int PRIMARY KEY CHECK(id=1), updated_at timestamptz, last_error text
);
INSERT INTO subscription_worker_heartbeat(id) VALUES(1) ON CONFLICT DO NOTHING;

CREATE OR REPLACE FUNCTION queue_subscription_slots(sid bigint, only_slot bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO subscription_slot_nodes(slot_id,server_id)
 SELECT z.id,n.id FROM subscription_slots z JOIN subscriptions s ON s.id=z.subscription_id
 JOIN devices d ON d.id=s.device_id JOIN servers n ON n.id=ANY(d.assigned_server_ids)
 WHERE s.id=sid AND z.revoked_at IS NULL AND (only_slot IS NULL OR only_slot=z.id)
 ON CONFLICT DO NOTHING;
 UPDATE subscription_slot_nodes n SET due_at=now(),attempts=0,error=NULL,ticket=ticket+1
 FROM subscription_slots z WHERE n.slot_id=z.id AND z.subscription_id=sid
 AND (only_slot IS NULL OR z.id=only_slot) AND (z.revoked_at IS NULL OR active OR synced_at IS NULL OR due_at IS NOT NULL);
END $$;

CREATE OR REPLACE FUNCTION slot_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.panel_email,NEW.subscription_id,NEW.slot_num,NEW.hwid_hash)
 IS DISTINCT FROM (OLD.panel_email,OLD.subscription_id,OLD.slot_num,OLD.hwid_hash)
 OR (OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at)
 OR (NEW.sealed IS DISTINCT FROM OLD.sealed AND NEW.generation<>OLD.generation+1)
 THEN RAISE EXCEPTION 'immutable slot identity'; END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER slot_identity BEFORE UPDATE ON subscription_slots
 FOR EACH ROW EXECUTE FUNCTION slot_guard();
CREATE OR REPLACE FUNCTION slot_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.revoked_at IS NULL THEN
   INSERT INTO subscription_slot_nodes(slot_id,server_id)
   SELECT NEW.id,x.id FROM subscriptions s JOIN devices d ON s.device_id=d.id
    JOIN servers x ON x.id=ANY(d.assigned_server_ids)
   WHERE s.id=NEW.subscription_id ON CONFLICT DO NOTHING;
 END IF;
 IF TG_OP='UPDATE' THEN
   UPDATE subscription_slot_nodes SET ticket=ticket+1,attempts=0,error=NULL,due_at=now()
    WHERE slot_id=NEW.id;
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER slot_changed AFTER INSERT OR UPDATE OF generation,revoked_at
 ON subscription_slots FOR EACH ROW EXECUTE FUNCTION slot_changed();

CREATE OR REPLACE FUNCTION slot_rights_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE sub bigint;
BEGIN
 IF TG_TABLE_NAME='users' THEN
   FOR sub IN SELECT id FROM subscriptions WHERE user_id=NEW.user_id AND slot_mode LOOP
    PERFORM queue_subscription_slots(sub);
   END LOOP;
 ELSIF TG_TABLE_NAME='devices' THEN
   SELECT id INTO sub FROM subscriptions WHERE device_id=NEW.id AND slot_mode;
   IF sub IS NOT NULL THEN PERFORM queue_subscription_slots(sub); END IF;
 ELSIF NEW.slot_mode THEN PERFORM queue_subscription_slots(NEW.id);
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER slot_user AFTER UPDATE OF is_deleted,is_frozen,subscription_stopped,is_chargeback_banned
 ON users FOR EACH ROW EXECUTE FUNCTION slot_rights_changed();
CREATE OR REPLACE TRIGGER slot_device AFTER UPDATE OF assigned_server_ids,is_paused,expires_at
 ON devices FOR EACH ROW EXECUTE FUNCTION slot_rights_changed();
CREATE OR REPLACE TRIGGER slot_subscription AFTER UPDATE OF revision,sync_state,user_id
 ON subscriptions FOR EACH ROW EXECUTE FUNCTION slot_rights_changed();

CREATE OR REPLACE FUNCTION slot_dirty_templates() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 UPDATE subscription_node_sync SET requested_at=now();
 RETURN NULL;
END $$;
DO $$
DECLARE t text;
BEGIN
 FOREACH t IN ARRAY ARRAY['inbound_host_overrides','connection_templates'] LOOP
 EXECUTE format('CREATE OR REPLACE TRIGGER slot_refresh AFTER INSERT OR UPDATE OR DELETE ON %I
 FOR EACH STATEMENT EXECUTE FUNCTION slot_dirty_templates()',t);
 END LOOP;
END $$;
CREATE OR REPLACE TRIGGER slot_server_refresh AFTER INSERT OR UPDATE OF is_active,host,client_host,port,base_path
 ON servers FOR EACH STATEMENT EXECUTE FUNCTION slot_dirty_templates();
"""

async def migrate(conn):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='4s'")
        await conn.execute(SQL)
