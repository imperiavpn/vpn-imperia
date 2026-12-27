-- Trial versions are private, even when enabled. Older versions back existing quotes.
ALTER TABLE public.tariffs ADD COLUMN is_trial boolean NOT NULL DEFAULT false;
CREATE UNIQUE INDEX one_enabled_trial ON public.tariffs (is_trial)
    WHERE is_trial AND is_active;

-- The application can configure a one-device trial without general catalogue writes.
CREATE FUNCTION public.configure_trial(enabled boolean, days integer, price bigint)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    version_id bigint;
BEGIN
    IF days NOT BETWEEN 1 AND 3650 OR price NOT BETWEEN 0 AND 9007199254740991 THEN
        RAISE EXCEPTION 'Invalid trial settings';
    END IF;
    PERFORM pg_advisory_xact_lock(604183, 3);
    UPDATE public.tariffs SET is_active=false WHERE is_trial AND is_active;
    INSERT INTO public.tariffs(name, duration_days, base_devices, is_active, is_trial)
        VALUES ('Пробный доступ', days, 1, enabled, true) RETURNING id INTO version_id;
    INSERT INTO public.tariff_tiers(tariff_id, device_limit, total_kopecks)
        VALUES (version_id, 1, price);
    RETURN version_id;
END;
$$;
REVOKE ALL ON FUNCTION public.configure_trial(boolean, integer, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.configure_trial(boolean, integer, bigint) TO imperia_app;

ALTER TABLE public.subscription_orders DROP CONSTRAINT subscription_orders_operation_check;
ALTER TABLE public.subscription_orders ADD CHECK (operation IN ('trial','purchase','renew','upgrade'));
CREATE UNIQUE INDEX subscription_trial_once ON public.subscription_orders(subscription_id)
    WHERE operation = 'trial';

-- A quote fixes the exact charge. Settlement is recorded in the existing journal.
CREATE TABLE public.subscription_checkouts (
    order_id uuid PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES public.users(user_id),
    operation text NOT NULL CHECK (operation IN ('trial','purchase','renew','upgrade')),
    tariff_id bigint NOT NULL,
    duration_days integer NOT NULL,
    device_limit integer NOT NULL,
    total_kopecks bigint NOT NULL,
    due_kopecks bigint NOT NULL CHECK (due_kopecks BETWEEN 0 AND total_kopecks),
    created_at timestamptz NOT NULL CHECK (isfinite(created_at)),
    expires_at timestamptz NOT NULL CHECK (isfinite(expires_at) AND expires_at > created_at),
    cancelled_at timestamptz CHECK (cancelled_at >= created_at AND cancelled_at < expires_at),
    upgrade_period_id bigint REFERENCES public.subscription_periods(id),
    previous_limit integer,
    previous_end timestamptz,
    FOREIGN KEY (tariff_id, duration_days) REFERENCES public.tariffs(id, duration_days),
    FOREIGN KEY (tariff_id, device_limit, total_kopecks)
        REFERENCES public.tariff_tiers(tariff_id, device_limit, total_kopecks),
    CHECK (operation = 'trial' OR due_kopecks > 0),
    CHECK (operation <> 'trial' OR device_limit = 1),
    CHECK (operation = 'upgrade' OR due_kopecks = total_kopecks),
    CHECK ((operation = 'upgrade') = (upgrade_period_id IS NOT NULL)),
    CHECK (operation <> 'upgrade' OR
        (previous_limit IS NOT NULL AND previous_limit < device_limit
         AND previous_end IS NOT NULL AND expires_at <= previous_end))
);
CREATE INDEX subscription_checkouts_pending ON public.subscription_checkouts(user_id, expires_at)
    WHERE cancelled_at IS NULL;
GRANT SELECT, INSERT, UPDATE (cancelled_at) ON public.subscription_checkouts TO imperia_app;
