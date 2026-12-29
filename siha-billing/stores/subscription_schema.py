"""Additive migration for subscription periods. Only initial settings carry business defaults."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS billing_settings (
    id smallint PRIMARY KEY CHECK (id=1),
    version bigint NOT NULL DEFAULT 1,
    updated_at timestamptz NOT NULL DEFAULT now(),
    trial_enabled boolean NOT NULL,
    trial_days integer CHECK (trial_days>0),
    trial_price numeric(12,2) CHECK (trial_price>=0),
    trial_devices integer CHECK (trial_devices>0),
    referral_enabled boolean NOT NULL,
    first_bonus numeric(12,2) NOT NULL CHECK (first_bonus>=0),
    first_threshold numeric(12,2) NOT NULL CHECK (first_threshold>=0),
    referral_percent numeric(5,2) NOT NULL CHECK (referral_percent BETWEEN 0 AND 100),
    allow_referral_spend boolean NOT NULL,
    block_spend_during_draw boolean NOT NULL,
    ticket_step numeric(12,2) NOT NULL CHECK (ticket_step>0),
    order_ttl_minutes integer NOT NULL CHECK (order_ttl_minutes>0),
    promo_cooldown_seconds integer NOT NULL CHECK (promo_cooldown_seconds>=0),
    CHECK (NOT trial_enabled OR
        (trial_days IS NOT NULL AND trial_price IS NOT NULL AND trial_devices IS NOT NULL))
);
INSERT INTO billing_settings
(id,trial_enabled,trial_days,trial_price,trial_devices,referral_enabled,first_bonus,first_threshold,
 referral_percent,allow_referral_spend,block_spend_during_draw,ticket_step,order_ttl_minutes,promo_cooldown_seconds)
SELECT 1,coalesce(t.enabled,false),t.duration_days,coalesce(t.price,0),t.device_limit,
       true,50,100,10,true,false,100,30,21600
FROM (VALUES(1)) seed(id) LEFT JOIN trial_settings t USING(id)
ON CONFLICT (id) DO NOTHING;

ALTER TABLE devices ADD COLUMN IF NOT EXISTS panel_email text;
ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS grant_devices integer CHECK (grant_devices>0),
    ADD COLUMN IF NOT EXISTS grant_days integer CHECK (grant_days>0);
CREATE TABLE IF NOT EXISTS subscriptions (
    id bigserial PRIMARY KEY,
    device_id varchar(36) NOT NULL UNIQUE REFERENCES devices(id) ON DELETE RESTRICT,
    user_id bigint NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    plan_id integer REFERENCES plans(id) ON DELETE RESTRICT,
    is_trial boolean NOT NULL,
    next_tier integer CHECK (next_tier>0),
    revision bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    active_period_id bigint,
    paid_until timestamptz NOT NULL,
    transition_at timestamptz,
    expiry_pause boolean NOT NULL DEFAULT false,
    sync_at timestamptz,
    sync_state text NOT NULL CHECK (sync_state IN ('pending','ready','partial','error','disabled')),
    sync_attempts integer NOT NULL DEFAULT 0,
    sync_errors jsonb NOT NULL DEFAULT '{}',
    CHECK (is_trial = (plan_id IS NULL))
);
ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS next_keep text[];
CREATE INDEX IF NOT EXISTS idx_subs_owner ON subscriptions(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_subs_due ON subscriptions(transition_at,id) WHERE transition_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_subs_sync ON subscriptions(sync_at,id) WHERE sync_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS subscription_periods (
    id bigserial PRIMARY KEY,
    subscription_id bigint NOT NULL REFERENCES subscriptions(id),
    starts_at timestamptz NOT NULL, ends_at timestamptz NOT NULL,
    source text NOT NULL,
    tier integer NOT NULL CHECK (tier>0),
    price numeric(12,2) NOT NULL CHECK (price>=0),
    quota_gb numeric(12,2),
    terms jsonb NOT NULL,
    CHECK (ends_at>starts_at),
    UNIQUE(subscription_id,starts_at),
    UNIQUE(subscription_id,id)
);
DO $$
BEGIN
 IF NOT EXISTS (SELECT FROM pg_constraint WHERE conrelid='subscriptions'::regclass
                AND conname='subscription_current_period') THEN
   ALTER TABLE subscriptions ADD CONSTRAINT subscription_current_period
     FOREIGN KEY(id,active_period_id) REFERENCES subscription_periods(subscription_id,id);
 END IF;
END $$;
CREATE TABLE IF NOT EXISTS subscription_period_pools (
    period_id bigint NOT NULL REFERENCES subscription_periods(id),
    pool_id integer NOT NULL,
    PRIMARY KEY (period_id,pool_id)
);
CREATE INDEX IF NOT EXISTS idx_period_pool ON subscription_period_pools(pool_id,period_id);
CREATE TABLE IF NOT EXISTS trial_claims (
    user_id bigint PRIMARY KEY REFERENCES users(user_id),
    subscription_id bigint UNIQUE REFERENCES subscriptions(id),
    claimed_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO trial_claims(user_id) SELECT user_id FROM users WHERE trial_granted
ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS subscription_actions (
    request_id uuid PRIMARY KEY,
    subscription_id bigint NOT NULL REFERENCES subscriptions(id),
    actor text NOT NULL, operation text NOT NULL,
    params jsonb NOT NULL, result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_sub_actions ON subscription_actions(subscription_id,created_at DESC);
CREATE TABLE IF NOT EXISTS subscription_slot_history (
    id bigserial PRIMARY KEY, subscription_id bigint NOT NULL REFERENCES subscriptions(id),
    retired_at timestamptz NOT NULL DEFAULT now(), slot jsonb NOT NULL
);
"""


# These are initialization defaults only. Keep the existing row and its version.
UPGRADE_PRORATION_SCHEMA = """
ALTER TABLE billing_settings
    ADD COLUMN IF NOT EXISTS upgrade_proration_unit text NOT NULL DEFAULT 'hour'
        CHECK (upgrade_proration_unit IN ('hour','day','second')),
    ADD COLUMN IF NOT EXISTS upgrade_proration_rounding text NOT NULL DEFAULT 'client'
        CHECK (upgrade_proration_rounding IN ('client','half_up','service'));
"""


async def migrate(conn):
    async with conn.transaction():
        await conn.execute("SET LOCAL lock_timeout='3s'")
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('imperia.subscription.schema'))")
        await conn.execute(SCHEMA)
        await conn.execute(UPGRADE_PRORATION_SCHEMA)
        # Import only known term periods. Never infer paid dates or transform wallets.
        await conn.execute("""
            INSERT INTO subscriptions(device_id,user_id,plan_id,is_trial,paid_until,
                                      transition_at,sync_state)
            SELECT d.id,d.user_id,d.plan_id,false,d.expires_at,d.expires_at,'ready'
              FROM devices d JOIN plans p ON p.id=d.plan_id
             WHERE p.billing_period='term' AND p.duration_days>0 AND d.expires_at IS NOT NULL
               AND d.user_id IS NOT NULL AND NOT coalesce(d.is_debug,false)
               AND NOT EXISTS (SELECT FROM subscriptions s WHERE s.device_id=d.id)
            ON CONFLICT(device_id) DO NOTHING
        """)
        await conn.execute("""
            WITH added AS (
              INSERT INTO subscription_periods(subscription_id,starts_at,ends_at,source,tier,
                                               price,quota_gb,terms)
              SELECT s.id,coalesce(d.term_period_start,d.activated_at,
                        s.paid_until-p.duration_days*interval '24 hours'),s.paid_until,
                     'import',coalesce(d.user_count,1),
                     (p.price_tiers->>coalesce(d.user_count,1)::text)::numeric,
                     coalesce((p.quota_tiers->>coalesce(d.user_count,1)::text)::numeric,p.data_quota_gb),
                     jsonb_build_object('name',p.name,'days',p.duration_days,'prices',p.price_tiers,
                        'quotas',coalesce(p.quota_tiers,'{}'),'quota',p.data_quota_gb,
                        'tickets',p.base_tickets,'pools',ARRAY(SELECT pool_id FROM plan_pools
                                                            WHERE plan_id=p.id ORDER BY pool_id))
              FROM subscriptions s JOIN devices d ON d.id=s.device_id JOIN plans p ON p.id=s.plan_id
              WHERE s.active_period_id IS NULL
              RETURNING subscription_id,id,terms
            ), bindings AS (
              INSERT INTO subscription_period_pools(period_id,pool_id)
              SELECT id,jsonb_array_elements_text(terms->'pools')::integer FROM added
            )
            UPDATE subscriptions s SET active_period_id=a.id FROM added a WHERE a.subscription_id=s.id
        """)
        await conn.execute("""
            UPDATE devices d SET panel_email=u.user_short||'_'||d.device_short
              FROM users u WHERE u.user_id=d.user_id AND d.panel_email IS NULL
              AND d.device_short IS NOT NULL AND u.user_short IS NOT NULL
              AND EXISTS(SELECT FROM subscriptions s WHERE s.device_id=d.id)
        """)
