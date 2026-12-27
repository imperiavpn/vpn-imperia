-- New subscription accounting only. Legacy payments and wallet balances stay untouched.
CREATE TABLE public.draw_policies (
    code text PRIMARY KEY CHECK (code ~ '^[A-Z0-9_-]{1,48}$'),
    allow_referral boolean NOT NULL DEFAULT false
);

CREATE TABLE public.billing_rules (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    threshold_kopecks bigint NOT NULL DEFAULT 10000 CHECK (threshold_kopecks BETWEEN 0 AND 9007199254740991),
    bonus_kopecks bigint NOT NULL DEFAULT 5000 CHECK (bonus_kopecks BETWEEN 0 AND 9007199254740991),
    rate_bps integer NOT NULL DEFAULT 1000 CHECK (rate_bps BETWEEN 0 AND 10000),
    active_draw text REFERENCES public.draw_policies(code)
);
INSERT INTO public.billing_rules DEFAULT VALUES;

CREATE TABLE public.subscription_promos (
    code text PRIMARY KEY CHECK (code ~ '^[A-Z0-9_-]{1,48}$'),
    kind text NOT NULL CHECK (kind IN ('fixed','percent')),
    value bigint NOT NULL CHECK (value BETWEEN 1 AND 9007199254740991),
    max_uses integer NOT NULL CHECK (max_uses > 0),
    expires_at timestamptz NOT NULL CHECK (isfinite(expires_at)),
    enabled boolean NOT NULL DEFAULT true,
    CHECK (kind <> 'percent' OR value <= 10000)
);

-- due_kopecks is the price before discounts (including proration for upgrades).
ALTER TABLE public.subscription_checkouts
    ADD COLUMN promo_code text REFERENCES public.subscription_promos(code),
    ADD COLUMN discount_kopecks bigint NOT NULL DEFAULT 0 CHECK (discount_kopecks >= 0),
    ADD COLUMN referral_kopecks bigint NOT NULL DEFAULT 0 CHECK (referral_kopecks >= 0),
    ADD COLUMN draw_code text REFERENCES public.draw_policies(code),
    ADD CHECK ((promo_code IS NULL) = (discount_kopecks = 0)),
    ADD CHECK (discount_kopecks + referral_kopecks <= due_kopecks);
CREATE INDEX subscription_promo_claims ON public.subscription_checkouts(promo_code, user_id)
    WHERE promo_code IS NOT NULL AND cancelled_at IS NULL;

-- Keep the cash component and the two non-cash components separately.
ALTER TABLE public.subscription_orders
    DROP CONSTRAINT subscription_orders_check1,
    ADD COLUMN discount_kopecks bigint NOT NULL DEFAULT 0 CHECK (discount_kopecks >= 0),
    ADD COLUMN referral_kopecks bigint NOT NULL DEFAULT 0 CHECK (referral_kopecks >= 0),
    ADD CHECK (paid_kopecks + discount_kopecks + referral_kopecks <= total_kopecks),
    ADD CHECK (operation = 'upgrade' OR
               paid_kopecks + discount_kopecks + referral_kopecks = total_kopecks);

-- A checkout UUID is the invoice reference. Only verified terminal events belong here.
CREATE TABLE public.subscription_payments (
    payment_id text NOT NULL CHECK (length(payment_id) BETWEEN 1 AND 128),
    order_id uuid NOT NULL REFERENCES public.subscription_checkouts(order_id),
    amount_kopecks bigint NOT NULL CHECK (amount_kopecks > 0),
    successful boolean NOT NULL,
    result text NOT NULL CHECK (result IN ('settled','failed','review')),
    received_at timestamptz NOT NULL CHECK (isfinite(received_at)),
    PRIMARY KEY (payment_id, successful),
    CHECK (successful = (result <> 'failed'))
);
CREATE UNIQUE INDEX subscription_settled_once ON public.subscription_payments(order_id)
    WHERE result='settled';
CREATE INDEX subscription_payment_history ON public.subscription_payments(order_id);

CREATE TABLE public.referral_entries (
    order_id uuid NOT NULL REFERENCES public.subscription_orders(order_id),
    user_id bigint NOT NULL REFERENCES public.users(user_id),
    payer_id bigint NOT NULL REFERENCES public.users(user_id),
    kind text NOT NULL CHECK (kind IN ('first','share','spend')),
    amount_kopecks bigint NOT NULL,
    PRIMARY KEY (order_id, kind),
    CHECK ((kind='spend' AND amount_kopecks < 0 AND payer_id=user_id)
        OR (kind IN ('first','share') AND amount_kopecks >= 0 AND payer_id<>user_id))
);
CREATE UNIQUE INDEX referral_first_once ON public.referral_entries(payer_id) WHERE kind='first';
CREATE INDEX referral_balance ON public.referral_entries(user_id);

GRANT SELECT, INSERT, UPDATE (allow_referral) ON public.draw_policies TO imperia_app;
GRANT SELECT, UPDATE ON public.billing_rules TO imperia_app;
GRANT SELECT, INSERT, UPDATE (enabled) ON public.subscription_promos TO imperia_app;
GRANT SELECT, INSERT ON public.subscription_payments, public.referral_entries TO imperia_app;
