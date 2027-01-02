"""Policy shared by admission, delivery, cache, reconciliation and retention.

The SQL views are deliberately not materialized. An expired grant cannot survive
a stale cache, an overdue transition job or a delayed panel acknowledgement.
"""
import re
import ipaddress
from urllib.parse import urlsplit
from uuid import UUID

from core import config

FULL, LIFELINE, DENIED, DECOY = "FULL", "LIFELINE", "DENIED", "DECOY"


def domain(value):
    name = value.strip().rstrip(".").lower().encode("idna").decode("ascii")
    if len(name)>253 or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", name):
        raise ValueError("Укажите полное имя домена без маски, схемы, порта или пути.")
    if name.endswith((".local",".internal",".localhost",".lan",".home",".arpa")):
        raise ValueError("Внутренний домен недопустим.")
    return name


class DomainListError(ValueError):
    """Report only the line number and reason. The UI can quote its own input."""
    def __init__(self,line,position,reason):
        self.line=line
        self.position=position
        super().__init__(f"Строка {line}, элемент {position} — {reason}")


def domains(values):
    """Validate Xray matchers without changing their scope, order or multiplicity."""
    if isinstance(values,str):
        values=[values]
    result=[]
    number=0
    for value in values:
        for line in re.split(r"\r\n?|\n",value):
            number+=1
            for pos,raw in enumerate(line.split(","),1):
                token=raw.strip().lower()
                if not token:
                    continue
                def reject(reason):
                    raise DomainListError(number,pos,reason)
                if len(result)>=128:
                    reject("допустимо не более 128 элементов.")
                if any(c.isspace() or not c.isprintable() for c in token):
                    reject("внутри значения недопустимы пробелы или управляющие символы.")
                prefix,sep,body=token.partition(":")
                if not sep:
                    body=token
                if sep and prefix=="geosite":
                    if not re.fullmatch(r"[a-z0-9][a-z0-9_@-]*",body):
                        reject("категория geosite должна начинаться с a–z или цифры. Далее допустимы a–z, цифры, дефис, _ и @.")
                elif not sep or prefix in ("full","domain"):
                    try:
                        if body.endswith(".."):
                            raise ValueError
                        domain(body)  # Only validate. Do not rewrite an unprefixed substring.
                    except (ValueError,UnicodeError):
                        reject("укажите публичный домен без маски, схемы, порта и пути.")
                else:
                    reject("допустимы только домен без префикса, domain:, full: или geosite:.")
                result.append(token)
    return result


def decoy(value):
    from panel.xray_json import uri_to_outbound
    v = value.strip()
    if not v:
        return ""
    try:
        p = urlsplit(v)
        if (len(v)>2048 or p.scheme!="vless" or not p.username or p.password is not None
                or not p.port or not p.hostname or any(ord(c)<33 for c in v)):
            raise ValueError
        UUID(p.username)
        try:
            ipaddress.ip_address(p.hostname)
        except ValueError:
            domain(p.hostname)
        if not uri_to_outbound(v,"notice"):
            raise ValueError
    except Exception:
        raise ValueError("Проверьте VLESS URI заглушки.") from None
    return v


ARCHIVE = """
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS lifeline_archived_at timestamptz;
CREATE INDEX IF NOT EXISTS lifeline_archive_due ON subscriptions(paid_until,id)
 WHERE slot_mode AND lifeline_archived_at IS NULL;
"""

SCHEMA = ARCHIVE + """
ALTER TABLE billing_settings
 ADD COLUMN IF NOT EXISTS lifeline_mode text NOT NULL DEFAULT 'disabled'
     CHECK(lifeline_mode IN ('disabled','days','unlimited')),
 ADD COLUMN IF NOT EXISTS lifeline_days int NOT NULL DEFAULT 7 CHECK(lifeline_days BETWEEN 1 AND 3650),
 ADD COLUMN IF NOT EXISTS lifeline_domains text[] NOT NULL DEFAULT '{}',
 ADD COLUMN IF NOT EXISTS sub_decoy text NOT NULL DEFAULT '',
 ADD COLUMN IF NOT EXISTS policy_seeded boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS policy_revision bigint NOT NULL DEFAULT 1,
 ADD COLUMN IF NOT EXISTS links_beta boolean NOT NULL DEFAULT false,
 ADD COLUMN IF NOT EXISTS geo_mode text NOT NULL DEFAULT 'server' CHECK(geo_mode IN ('direct','server'));
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS lifeline_denied boolean NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS policy_expirations ON subscriptions(paid_until,id) WHERE slot_mode;
CREATE OR REPLACE FUNCTION slot_hwid_digest(text) RETURNS text IMMUTABLE STRICT LANGUAGE sql
 AS $$ SELECT encode(sha256(convert_to($1,'UTF8')),'hex') $$;
CREATE INDEX IF NOT EXISTS policy_blacklist ON hwid_blacklist (slot_hwid_digest(hwid));
CREATE TABLE IF NOT EXISTS lifeline_endpoints(
 server_id int PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
 inbound_id int, tag text, outbound jsonb, applied_domains text[],
 checked_at timestamptz, next_check timestamptz NOT NULL DEFAULT now(),
 error text, ready boolean NOT NULL DEFAULT false,
 CHECK(NOT ready OR (inbound_id IS NOT NULL AND outbound IS NOT NULL AND error IS NULL)));
CREATE INDEX IF NOT EXISTS lifeline_check_due ON lifeline_endpoints(next_check);
CREATE TABLE IF NOT EXISTS lifeline_clients(
 slot_id bigint PRIMARY KEY REFERENCES subscription_slots(id),
 server_id int NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
 email text NOT NULL UNIQUE, sealed text NOT NULL CHECK(left(sealed,3)='f1:'),
 generation bigint NOT NULL, expires timestamptz, ip_limit int NOT NULL,
 ready boolean NOT NULL DEFAULT false, retiring boolean NOT NULL DEFAULT false,
 due_at timestamptz DEFAULT now(), attempts int NOT NULL DEFAULT 0, error text,
 ticket bigint NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS lifeline_jobs ON lifeline_clients(server_id,due_at) WHERE due_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS lifeline_deadline ON lifeline_clients(expires) WHERE NOT retiring;
ALTER TABLE lifeline_clients ADD COLUMN IF NOT EXISTS verify_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS life_verify_due ON lifeline_clients(verify_at,slot_id) WHERE NOT retiring;
CREATE INDEX IF NOT EXISTS live_hwid_lookup ON subscription_slots(hwid_hash) WHERE revoked_at IS NULL;
CREATE OR REPLACE FUNCTION lifeline_recheck() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE sub bigint; owner_id bigint; device text; fp text;
BEGIN
 IF TG_TABLE_NAME='billing_settings' THEN
  UPDATE lifeline_clients SET verify_at=now() WHERE NOT retiring;
 ELSIF TG_TABLE_NAME='subscription_slots' THEN
  UPDATE lifeline_clients SET verify_at=now() WHERE slot_id=NEW.id;
 ELSIF TG_TABLE_NAME IN ('device_hwid_blocks','hwid_blacklist') THEN
  fp=slot_hwid_digest(CASE WHEN TG_OP='DELETE' THEN OLD.hwid ELSE NEW.hwid END);
  IF TG_TABLE_NAME='device_hwid_blocks' THEN
   device=CASE WHEN TG_OP='DELETE' THEN OLD.device_id ELSE NEW.device_id END;
  END IF;
  UPDATE lifeline_clients l SET verify_at=now() FROM subscription_slots z
   WHERE l.slot_id=z.id AND z.hwid_hash=fp AND z.revoked_at IS NULL;
  UPDATE subscription_slot_nodes n SET due_at=now(),ticket=ticket+1
   FROM subscription_slots z JOIN subscriptions s ON s.id=z.subscription_id
   WHERE n.slot_id=z.id AND z.hwid_hash=fp AND z.revoked_at IS NULL
    AND (device IS NULL OR device=s.device_id);
 ELSE
  IF TG_TABLE_NAME='devices' THEN device=NEW.id;
  ELSIF TG_TABLE_NAME='users' THEN owner_id=NEW.user_id;
  ELSE sub=NEW.id; END IF;
  UPDATE lifeline_clients l SET verify_at=now() FROM subscription_slots z
   JOIN subscriptions s ON s.id=z.subscription_id WHERE z.id=l.slot_id
   AND (s.id=sub OR s.user_id=owner_id OR s.device_id=device);
 END IF;
 RETURN NULL;
END $$;
CREATE OR REPLACE TRIGGER life_admin AFTER UPDATE OF lifeline_denied,paid_until,active_period_id,expiry_pause
 ON subscriptions FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_device AFTER UPDATE OF expires_at,is_paused,term_blocked,paused_at
 ON devices FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_account AFTER UPDATE OF is_frozen,is_deleted,subscription_stopped,is_chargeback_banned
 ON users FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_slot AFTER UPDATE OF revoked_at,generation
 ON subscription_slots FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_block AFTER INSERT OR UPDATE OR DELETE
 ON device_hwid_blocks FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_global_block AFTER INSERT OR UPDATE OR DELETE
 ON hwid_blacklist FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE OR REPLACE TRIGGER life_settings AFTER UPDATE OF lifeline_mode,lifeline_days,slot_ip_limit
 ON billing_settings FOR EACH ROW EXECUTE FUNCTION lifeline_recheck();
CREATE TABLE IF NOT EXISTS lifeline_rollouts(
 server_id int PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
 revision bigint NOT NULL, status text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS geo_sources(
 id bigserial PRIMARY KEY, name text NOT NULL CHECK(name IN ('geoip.dat','geosite.dat')),
 url text NOT NULL, sha256 text NOT NULL CHECK(sha256 ~ '^[0-9a-f]{64}$'),
 priority int NOT NULL CHECK(priority BETWEEN 0 AND 9999), enabled boolean NOT NULL,
 error text, checked_at timestamptz, UNIQUE(name,url));
CREATE INDEX IF NOT EXISTS geo_priority ON geo_sources(name,priority,id) WHERE enabled;
CREATE TABLE IF NOT EXISTS geo_artifacts(
 name text PRIMARY KEY CHECK(name IN ('geoip.dat','geosite.dat')),
 source_id bigint REFERENCES geo_sources(id) ON DELETE SET NULL, sha256 text NOT NULL,
 size_bytes bigint NOT NULL, etag text, updated_at timestamptz NOT NULL, checked_at timestamptz NOT NULL);
CREATE TABLE IF NOT EXISTS geo_heartbeat(
 id int PRIMARY KEY CHECK(id=1), updated_at timestamptz, next_sync timestamptz, error text);
INSERT INTO geo_heartbeat(id) VALUES(1) ON CONFLICT DO NOTHING;

"""

RIGHTS = """
CREATE OR REPLACE VIEW subscription_rights AS
 SELECT q.*, CASE
 WHEN forbidden THEN 'DENIED'
 WHEN starts_at<=statement_timestamp() AND statement_timestamp()<least(ends_at,expires_at,paid_until)
     AND NOT paused THEN 'FULL'
 WHEN slot_mode AND NOT lifeline_denied AND paid_until<=statement_timestamp()
     AND ends_at<=statement_timestamp() AND expires_at<=statement_timestamp()
     AND (NOT paused OR expiry_pause)
     AND (lifeline_mode='unlimited' OR (lifeline_mode='days' AND statement_timestamp()<until_at))
 THEN 'LIFELINE' ELSE 'DENIED' END AS access
 FROM (
 SELECT s.id,s.device_id,s.user_id,s.slot_mode,s.lifeline_denied,s.paid_until,
        (s.expiry_pause AND d.paused_at IS NULL) expiry_pause,d.expires_at,p.starts_at,p.ends_at,b.lifeline_mode,
        coalesce(d.is_paused,false) paused,
        (s.lifeline_archived_at IS NOT NULL OR coalesce(u.is_deleted,false) OR u.is_frozen OR u.is_chargeback_banned
         OR u.subscription_stopped OR d.term_blocked OR
          EXISTS(SELECT FROM subscription_meter m WHERE m.sid=s.id AND m.exhausted)) forbidden,
        CASE WHEN b.lifeline_mode='days' THEN
           d.expires_at+make_interval(hours=>24*b.lifeline_days) END until_at
 FROM subscriptions s JOIN subscription_periods p ON p.id=s.active_period_id
 JOIN devices d ON s.device_id=d.id JOIN users u ON u.user_id=d.user_id
 JOIN billing_settings b ON b.id=1
 ) q;
CREATE OR REPLACE VIEW slot_rights AS
 SELECT z.id, r.id AS subscription_id,r.until_at,
 CASE WHEN z.revoked_at IS NOT NULL OR r.access='DENIED' THEN 'DENIED'
 WHEN EXISTS(SELECT FROM hwid_blacklist h WHERE slot_hwid_digest(h.hwid)=z.hwid_hash)
   OR EXISTS(SELECT FROM device_hwid_blocks h WHERE h.device_id=r.device_id
      AND (h.permanent OR h.blocked_until>statement_timestamp())
      AND slot_hwid_digest(h.hwid)=z.hwid_hash)
 THEN 'DECOY' ELSE r.access END AS access
 FROM subscription_slots z JOIN subscription_rights r ON r.id=z.subscription_id;
"""

WATCH = """
CREATE OR REPLACE FUNCTION lifeline_watch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO lifeline_endpoints(server_id,error)
 VALUES(NEW.id,CASE WHEN NEW.is_active THEN 'pending' ELSE 'inactive' END)
 ON CONFLICT(server_id) DO UPDATE SET ready=false,error=excluded.error,next_check=now();
 IF NOT NEW.is_active THEN
   DELETE FROM pool_connections pc USING server_pools sp
    WHERE pc.pool_id=sp.id AND pc.server_id=NEW.id AND sp.pool_kind='lifeline';
   UPDATE lifeline_clients SET verify_at=now() WHERE server_id=NEW.id AND NOT retiring;
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER lifeline_server AFTER INSERT OR UPDATE OF is_active,host,client_host,port,base_path
 ON servers FOR EACH ROW EXECUTE FUNCTION lifeline_watch();
INSERT INTO lifeline_endpoints(server_id,error) SELECT id,'pending' FROM servers ON CONFLICT DO NOTHING;
"""


async def migrate(conn):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='4s'")
        from stores import monthly_traffic
        await conn.execute(SCHEMA)
        await monthly_traffic.migrate(conn)
        await conn.execute(RIGHTS)
        await conn.execute(WATCH)
        if await conn.fetchval("SELECT NOT policy_seeded FROM billing_settings WHERE id=1 FOR UPDATE"):
            raw=config._env("LIFELINE_ALLOW_DOMAINS","")
            seed=domains(raw)
            await conn.execute("""UPDATE billing_settings SET lifeline_domains=$1,
                sub_decoy=$2,policy_seeded=true WHERE id=1""",seed,decoy(config.SUB_JSON_DECOY_URI or ""))


async def protected(conn, uid):
    return await conn.fetchval("""SELECT EXISTS(SELECT FROM subscription_rights
        WHERE user_id=$1 AND access IN ('FULL','LIFELINE'))""",uid)
