-- One policy per campaign. Activation and referral spending stay in the 004 transaction.
ALTER TABLE public.draw_policies
    ADD COLUMN extra_enabled boolean NOT NULL DEFAULT false,
    ADD COLUMN step_kopecks bigint NOT NULL DEFAULT 35000 CHECK (step_kopecks BETWEEN 1 AND 9007199254740991);

ALTER TABLE public.tariffs ADD COLUMN base_tickets integer NOT NULL DEFAULT 0 CHECK (base_tickets >= 0);
ALTER TABLE public.subscription_checkouts ADD COLUMN base_tickets integer NOT NULL DEFAULT 0
    CHECK (base_tickets >= 0 AND (operation <> 'upgrade' OR base_tickets = 0));

-- Keep the restricted trial creator and save the ticket value in the same statement.
CREATE FUNCTION public.configure_trial(enabled boolean, days integer, price bigint, tickets integer)
RETURNS bigint LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    version_id bigint;
BEGIN
    version_id := public.configure_trial(enabled, days, price);
    UPDATE public.tariffs SET base_tickets=tickets WHERE id=version_id;
    RETURN version_id;
END;
$$;
REVOKE ALL ON FUNCTION public.configure_trial(boolean, integer, bigint, integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.configure_trial(boolean, integer, bigint, integer) TO imperia_app;
GRANT UPDATE (base_tickets) ON public.tariffs TO imperia_app;

-- An immutable batch per confirmed order. Ticket identity = (id, index within batch).
-- Zero-ticket batches retain the monetary remainder, including on an upgrade.
ALTER TABLE public.subscription_checkouts ADD UNIQUE (order_id, user_id);
CREATE TABLE public.draw_awards (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code text NOT NULL REFERENCES public.draw_policies(code),
    order_id uuid NOT NULL UNIQUE REFERENCES public.subscription_orders(order_id),
    user_id bigint NOT NULL,
    FOREIGN KEY (order_id, user_id) REFERENCES public.subscription_checkouts(order_id, user_id),
    step_kopecks bigint CHECK (step_kopecks BETWEEN 1 AND 9007199254740991),
    base_count bigint NOT NULL CHECK (base_count >= 0),
    extra_count bigint NOT NULL CHECK (extra_count >= 0),
    remainder bigint NOT NULL CHECK (remainder >= 0),
    CHECK (step_kopecks IS NOT NULL OR extra_count = 0)
);
CREATE INDEX draw_awards_member ON public.draw_awards(code, user_id, id DESC);

-- Separate from any legacy bonus/phone collection. No contact values in the audit trail.
CREATE TABLE public.draw_contacts (
    user_id bigint PRIMARY KEY REFERENCES public.users(user_id),
    phone text NOT NULL CHECK (phone ~ '^[+]?[0-9]{7,15}$')
);
CREATE TABLE public.draw_contact_events (
    user_id bigint NOT NULL REFERENCES public.users(user_id),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    support_case bigint CHECK (support_case > 0)
);

GRANT UPDATE (extra_enabled, step_kopecks) ON public.draw_policies TO imperia_app;
GRANT SELECT, INSERT ON public.draw_awards, public.draw_contact_events TO imperia_app;
GRANT USAGE ON SEQUENCE public.draw_awards_id_seq TO imperia_app;
GRANT SELECT, INSERT, UPDATE (phone) ON public.draw_contacts TO imperia_app;
