-- Public invitations must not disclose a billing or Telegram identifier.
ALTER TABLE public.users ADD COLUMN invitation uuid NOT NULL DEFAULT gen_random_uuid() UNIQUE;
GRANT UPDATE (auto_renew) ON public.subscriptions TO imperia_app;

-- One signed launch can create at most one session across both Mini App entry points.
CREATE TABLE public.imperia_launches (
    launch_hash bytea PRIMARY KEY CHECK (octet_length(launch_hash)=32),
    expires_at timestamptz NOT NULL DEFAULT clock_timestamp() + interval '10 minutes'
);
INSERT INTO public.imperia_launches(launch_hash)
SELECT launch_hash FROM public.imperia_admin_sessions WHERE expires_at > now();
GRANT SELECT, INSERT, DELETE ON public.imperia_launches TO imperia_app;

-- Keep the existing thread / session / message journal. Never accept a Telegram file ID from HTTP.
CREATE TABLE public.imperia_support_payloads (
    message_id bigint PRIMARY KEY REFERENCES public.support_messages(id) ON DELETE CASCADE,
    thread_id bigint NOT NULL REFERENCES public.support_threads(id) ON DELETE CASCADE,
    request_id uuid NOT NULL,
    attachment bytea CHECK (octet_length(attachment) BETWEEN 1 AND 2097152),
    UNIQUE (thread_id, request_id)
);
GRANT SELECT, INSERT ON public.imperia_support_payloads TO imperia_app;
