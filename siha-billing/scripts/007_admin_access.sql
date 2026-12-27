-- Local password access remains available to bootstrap or recover Telegram grants.
CREATE TABLE public.imperia_admins (
    telegram_id bigint PRIMARY KEY CHECK (telegram_id BETWEEN 1 AND 4503599627370495),
    role text NOT NULL CHECK (role IN ('full','read_only')),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Keep a spent launch until after the replay window even on logout or revocation.
CREATE TABLE public.imperia_admin_sessions (
    token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash)=32),
    launch_hash bytea NOT NULL UNIQUE CHECK (octet_length(launch_hash)=32),
    telegram_id bigint REFERENCES public.imperia_admins(telegram_id) ON DELETE SET NULL,
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '8 hours'
);
CREATE INDEX imperia_sessions_member ON public.imperia_admin_sessions (telegram_id);
CREATE INDEX imperia_sessions_expiry ON public.imperia_admin_sessions (expires_at);

CREATE TABLE public.imperia_admin_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor_id bigint CHECK (actor_id BETWEEN 1 AND 4503599627370495),
    telegram_id bigint NOT NULL CHECK (telegram_id BETWEEN 1 AND 4503599627370495),
    old_role text CHECK (old_role IN ('full','read_only')),
    new_role text CHECK (new_role IN ('full','read_only')),
    CHECK (actor_id IS DISTINCT FROM telegram_id AND old_role IS DISTINCT FROM new_role)
);

GRANT SELECT, INSERT, UPDATE (role, changed_at), DELETE ON public.imperia_admins TO imperia_app;
GRANT SELECT, INSERT, UPDATE (telegram_id), DELETE ON public.imperia_admin_sessions TO imperia_app;
GRANT INSERT, SELECT ON public.imperia_admin_events TO imperia_app;
GRANT USAGE ON SEQUENCE public.imperia_admin_events_id_seq TO imperia_app;
