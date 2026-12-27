-- Shared subscription URL, independently revocable device slots and rotation clocks.
CREATE TABLE public.device_policy (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    ttl_hours integer NOT NULL DEFAULT 24 CHECK (ttl_hours BETWEEN 1 AND 72),
    update_hours integer NOT NULL DEFAULT 24 CHECK (update_hours BETWEEN 1 AND 72)
);
INSERT INTO public.device_policy DEFAULT VALUES;

CREATE TABLE public.subscription_access (
    subscription_id bigint PRIMARY KEY REFERENCES public.subscriptions(id) ON DELETE CASCADE,
    short_id text NOT NULL CHECK (short_id ~ '^[A-Za-z0-9-]{1,24}$'),
    public_id text NOT NULL UNIQUE CHECK (public_id ~ '^[a-f0-9]{16}$'),
    link_version uuid NOT NULL DEFAULT gen_random_uuid(),
    next_device integer NOT NULL DEFAULT 1 CHECK (next_device > 0),
    next_check_at timestamptz
);
CREATE INDEX subscription_access_due ON public.subscription_access(next_check_at)
    WHERE next_check_at IS NOT NULL;

CREATE TABLE public.subscription_devices (
    subscription_id bigint NOT NULL REFERENCES public.subscription_access ON DELETE CASCADE,
    device_num integer NOT NULL CHECK (device_num > 0),
    hwid_hash bytea NOT NULL CHECK (octet_length(hwid_hash)=32),
    state text NOT NULL CHECK (state IN ('active','paused','removed','blocked')),
    blocked_until timestamptz,
    bound_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    generation bigint NOT NULL DEFAULT 1 CHECK (generation > 0),
    rotated_at timestamptz,
    sync_pending boolean NOT NULL DEFAULT true,
    PRIMARY KEY (subscription_id, device_num),
    UNIQUE (subscription_id, hwid_hash),
    CHECK (blocked_until IS NULL OR state='removed'),
    CHECK (state='active' OR rotated_at IS NULL)
);
CREATE INDEX subscription_devices_recency ON public.subscription_devices
    (subscription_id, last_seen_at DESC, device_num) WHERE state='active';

-- Private simulation of two nodes. Contains no real node addresses or access credentials.
CREATE TABLE public.simulated_device_clients (
    subscription_id bigint NOT NULL,
    device_num integer NOT NULL,
    node text NOT NULL CHECK (node IN ('alpha','beta')),
    email text NOT NULL,
    limit_ip integer NOT NULL DEFAULT 4 CHECK (limit_ip=4),
    generation bigint NOT NULL CHECK (generation > 0),
    client_uuid uuid NOT NULL DEFAULT gen_random_uuid(),
    PRIMARY KEY (subscription_id, device_num, node),
    UNIQUE (node, email),
    FOREIGN KEY (subscription_id, device_num) REFERENCES public.subscription_devices ON DELETE CASCADE
);

GRANT SELECT, UPDATE (ttl_hours,update_hours) ON public.device_policy TO imperia_app;
GRANT SELECT, INSERT, UPDATE (link_version,next_device,next_check_at)
    ON public.subscription_access TO imperia_app;
GRANT SELECT, INSERT, UPDATE (state,blocked_until,bound_at,last_seen_at,generation,rotated_at,sync_pending)
    ON public.subscription_devices TO imperia_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.simulated_device_clients TO imperia_app;
