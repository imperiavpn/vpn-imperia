"""Transactional account linking. Re-runnable independently of the old workers."""
SQL = """
ALTER TABLE users ADD COLUMN IF NOT EXISTS merged_into_user_id bigint REFERENCES users(user_id),
                  ADD COLUMN IF NOT EXISTS auth_generation bigint NOT NULL DEFAULT 0,
                  ADD COLUMN IF NOT EXISTS credentials_changed_at timestamptz;
CREATE INDEX IF NOT EXISTS users_merged_into_idx ON users(merged_into_user_id)
 WHERE merged_into_user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS merge_email_lookup ON users(lower(email)) WHERE email IS NOT NULL;
UPDATE devices d SET panel_email=u.user_short||'_'||d.device_short
 FROM users u WHERE u.user_id=d.user_id AND d.panel_email IS NULL
 AND d.device_short IS NOT NULL AND u.user_short IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS devices_panel_email_idx ON devices(panel_email);
CREATE OR REPLACE FUNCTION preserve_panel_email() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' AND OLD.panel_email IS NOT NULL AND NEW.panel_email IS DISTINCT FROM OLD.panel_email THEN
   RAISE EXCEPTION 'Immutable panel identity';
 END IF;
 IF NEW.panel_email IS NULL AND NEW.device_short IS NOT NULL THEN
   SELECT user_short||'_'||NEW.device_short INTO NEW.panel_email FROM users WHERE user_id=NEW.user_id;
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER devices_preserve_panel BEFORE INSERT OR UPDATE OF panel_email,device_short
 ON devices FOR EACH ROW EXECUTE FUNCTION preserve_panel_email();

CREATE TABLE IF NOT EXISTS account_link_requests(
 id uuid PRIMARY KEY, initiator bigint NOT NULL REFERENCES users, session_hash text NOT NULL,
 email_user bigint NOT NULL REFERENCES users, address text NOT NULL, email_proof text,
 telegram_user bigint REFERENCES users, telegram_id bigint, bot_proof text UNIQUE, telegram_proof text,
 attempts smallint NOT NULL DEFAULT 0, preview_hash text, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 expires_at timestamptz NOT NULL, UNIQUE(initiator)
);
CREATE INDEX IF NOT EXISTS link_address_idx ON account_link_requests(email_user);
CREATE INDEX IF NOT EXISTS link_telegram_idx ON account_link_requests(telegram_user);
CREATE INDEX IF NOT EXISTS link_expiry_idx ON account_link_requests(expires_at);
CREATE TABLE IF NOT EXISTS account_merges(
 id uuid PRIMARY KEY, kept_id bigint NOT NULL REFERENCES users, source_id bigint UNIQUE REFERENCES users,
 actor_id bigint NOT NULL REFERENCES users, occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 report jsonb NOT NULL, CHECK (kept_id IS DISTINCT FROM source_id)
);
CREATE INDEX IF NOT EXISTS account_merges_kept_idx ON account_merges(kept_id,occurred_at DESC);
CREATE INDEX IF NOT EXISTS orders_inviter_idx ON orders(((policy->>'inviter')::bigint));
CREATE INDEX IF NOT EXISTS users_merge_inviter ON users(invited_by) WHERE invited_by IS NOT NULL;
CREATE INDEX IF NOT EXISTS merge_outbox_user ON billing_outbox(user_id);
CREATE INDEX IF NOT EXISTS merge_partner_referrals ON partner_earnings(referral_id);
CREATE INDEX IF NOT EXISTS merge_phone_alerts ON raffle_alerts(user_id);
"""


async def migrate(conn):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='4s'; SET LOCAL statement_timeout='60s'")
        await conn.execute(SQL)
