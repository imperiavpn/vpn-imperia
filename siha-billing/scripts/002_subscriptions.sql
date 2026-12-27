-- New catalogue. Retain the 001 tables for inactive legacy readers and their FKs.
UPDATE public.plans SET is_active = false WHERE is_active;

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE public.tariffs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL CHECK (btrim(name) <> ''),
    description text NOT NULL DEFAULT '',
    duration_days integer NOT NULL CHECK (duration_days > 0),
    base_devices integer NOT NULL CHECK (base_devices > 0),
    is_active boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, duration_days)
);

-- A single tier represents a fixed tariff. A published version is priced in kopecks.
CREATE TABLE public.tariff_tiers (
    tariff_id bigint NOT NULL REFERENCES public.tariffs(id) ON DELETE CASCADE,
    device_limit integer NOT NULL CHECK (device_limit > 0),
    total_kopecks bigint NOT NULL CHECK (total_kopecks >= 0),
    PRIMARY KEY (tariff_id, device_limit),
    UNIQUE (tariff_id, device_limit, total_kopecks)
);
ALTER TABLE public.tariffs ADD CONSTRAINT tariffs_require_base_tier
    FOREIGN KEY (id, base_devices) REFERENCES public.tariff_tiers(tariff_id, device_limit)
    DEFERRABLE INITIALLY DEFERRED;

-- One stable subscription per account, including after a lapse.
CREATE TABLE public.subscriptions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id bigint NOT NULL UNIQUE REFERENCES public.users(user_id),
    auto_renew boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Keep a future renewal separate from the current entitlement. End is exclusive.
CREATE TABLE public.subscription_periods (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    subscription_id bigint NOT NULL REFERENCES public.subscriptions(id),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    tariff_id bigint NOT NULL,
    duration_days integer NOT NULL,
    device_limit integer NOT NULL,
    total_kopecks bigint NOT NULL,
    FOREIGN KEY (tariff_id, duration_days) REFERENCES public.tariffs(id, duration_days),
    FOREIGN KEY (tariff_id, device_limit, total_kopecks)
        REFERENCES public.tariff_tiers(tariff_id, device_limit, total_kopecks),
    CHECK (isfinite(starts_at) AND isfinite(ends_at) AND
           ends_at - starts_at = duration_days * interval '24 hours'),
    UNIQUE (id, subscription_id, tariff_id),
    EXCLUDE USING gist (subscription_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&)
);
CREATE INDEX subscription_periods_latest
    ON public.subscription_periods(subscription_id, ends_at DESC);

-- Idempotency key comes from the order, never from a webhook delivery ID.
-- Only confirmed operations are recorded here. No provider credentials or payloads.
CREATE TABLE public.subscription_orders (
    order_id uuid PRIMARY KEY,
    subscription_id bigint NOT NULL,
    period_id bigint NOT NULL,
    tariff_id bigint NOT NULL,
    operation text NOT NULL CHECK (operation IN ('purchase', 'renew', 'upgrade')),
    device_limit integer NOT NULL,
    total_kopecks bigint NOT NULL,
    paid_kopecks bigint NOT NULL CHECK (paid_kopecks BETWEEN 0 AND total_kopecks),
    confirmed_at timestamptz NOT NULL CHECK (isfinite(confirmed_at)),
    CHECK (operation = 'upgrade' OR paid_kopecks = total_kopecks),
    FOREIGN KEY (period_id, subscription_id, tariff_id)
        REFERENCES public.subscription_periods(id, subscription_id, tariff_id),
    FOREIGN KEY (tariff_id, device_limit, total_kopecks)
        REFERENCES public.tariff_tiers(tariff_id, device_limit, total_kopecks)
);
CREATE UNIQUE INDEX subscription_period_origin
    ON public.subscription_orders(period_id) WHERE operation <> 'upgrade';

GRANT SELECT ON public.tariffs, public.tariff_tiers TO imperia_app;
GRANT SELECT, INSERT ON public.subscriptions, public.subscription_periods,
    public.subscription_orders TO imperia_app;
GRANT UPDATE (device_limit, total_kopecks) ON public.subscription_periods TO imperia_app;
GRANT USAGE ON SEQUENCE public.subscriptions_id_seq, public.subscription_periods_id_seq TO imperia_app;
