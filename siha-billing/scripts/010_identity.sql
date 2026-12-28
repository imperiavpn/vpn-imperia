-- One successful link per account. Keep both original IDs for support, never credentials.
CREATE TABLE public.imperia_identity_links (
    account_id bigint PRIMARY KEY REFERENCES public.users(user_id),
    retired_id bigint UNIQUE REFERENCES public.users(user_id),
    last_award bigint NOT NULL DEFAULT 0,
    linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (retired_id IS DISTINCT FROM account_id)
);
GRANT SELECT, INSERT ON public.imperia_identity_links TO imperia_app;

-- A linked account owns both immutable billing identities. A member can never log in separately.
CREATE FUNCTION public.imperia_account(uid bigint) RETURNS bigint
LANGUAGE sql STABLE STRICT AS $$
    SELECT coalesce((SELECT account_id FROM public.imperia_identity_links WHERE retired_id=uid),uid)
$$;

CREATE FUNCTION public.imperia_members(uid bigint) RETURNS bigint[]
LANGUAGE sql STABLE STRICT AS $$
    SELECT ARRAY[root] || ARRAY(SELECT retired_id FROM public.imperia_identity_links
                               WHERE account_id=root AND retired_id IS NOT NULL)
    FROM (SELECT public.imperia_account(uid) AS root) AS owner
$$;

-- Before the first shared award, carry both final remainders. Thereafter use just the newest one.
CREATE FUNCTION public.imperia_remainder(uid bigint, campaign text) RETURNS bigint
LANGUAGE sql STABLE STRICT AS $$
    WITH latest AS (
        SELECT DISTINCT ON (user_id) id,remainder FROM public.draw_awards
        WHERE code=campaign AND user_id=ANY(public.imperia_members(uid))
        ORDER BY user_id,id DESC
    )
    SELECT CASE WHEN max(id) > coalesce((SELECT last_award FROM public.imperia_identity_links
                                         WHERE account_id=public.imperia_account(uid)),0)
           THEN (SELECT remainder FROM latest ORDER BY id DESC LIMIT 1)
           ELSE coalesce(sum(remainder),0)::bigint END FROM latest
$$;
GRANT UPDATE (thread_id,request_id) ON public.imperia_support_payloads TO imperia_app;
