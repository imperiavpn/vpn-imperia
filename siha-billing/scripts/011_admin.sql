-- Price changes publish new rows. Historical contracts keep their original tiers.
ALTER TABLE public.tariffs ADD COLUMN superseded boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT current_tariffs_only CHECK (NOT (is_active AND superseded));

CREATE FUNCTION public.publish_tariff(previous bigint, title text, days integer, tickets integer,
    enabled boolean, limits integer[], prices bigint[]) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    version_id bigint;
BEGIN
    IF title IS NULL OR length(btrim(title)) NOT BETWEEN 1 AND 100
       OR days NOT BETWEEN 1 AND 3650 OR tickets < 0 OR enabled IS NULL
       OR limits IS NULL OR prices IS NULL OR cardinality(limits) NOT BETWEEN 1 AND 100
       OR cardinality(limits) <> cardinality(prices)
       OR EXISTS (SELECT FROM generate_subscripts(limits,1) i WHERE limits[i] IS NULL OR prices[i] IS NULL
                 OR limits[i] < 1 OR prices[i] < 1 OR limits[i] <= limits[i-1] OR prices[i] <= prices[i-1])
    THEN RAISE EXCEPTION 'Invalid tariff'; END IF;
    IF previous IS NOT NULL THEN
        UPDATE public.tariffs SET superseded=true, is_active=false
        WHERE id=previous AND NOT is_trial AND NOT superseded;
        IF NOT FOUND THEN RETURN NULL; END IF;
    END IF;
    INSERT INTO public.tariffs(name,description,duration_days,base_devices,is_active,base_tickets)
    VALUES (btrim(title),coalesce((SELECT description FROM public.tariffs WHERE id=previous),''),
            days,limits[1],enabled,tickets) RETURNING id INTO version_id;
    INSERT INTO public.tariff_tiers(tariff_id,device_limit,total_kopecks)
    SELECT version_id,unpack.n,unpack.price FROM unnest(limits,prices) AS unpack(n,price);
    RETURN version_id;
END;
$$;
REVOKE ALL ON FUNCTION public.publish_tariff(bigint,text,integer,integer,boolean,integer[],bigint[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.publish_tariff(bigint,text,integer,integer,boolean,integer[],bigint[]) TO imperia_app;

-- Only the HTTPS origin of the JSON service is stored. No userinfo, credentials or subscription IDs.
CREATE TABLE public.imperia_nodes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    revision integer NOT NULL DEFAULT 1,
    label text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    origin text NOT NULL UNIQUE CHECK (origin ~ '^https://[a-z0-9.-]+(:[0-9]+)?$'),
    enabled boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'unknown' CHECK (status IN
        ('unknown','isolated','disabled','simulated','ready','failed')),
    checked_at timestamptz
);
GRANT SELECT, INSERT (label,origin,enabled), UPDATE (revision,label,origin,enabled,status,checked_at)
    ON public.imperia_nodes TO imperia_app;
GRANT USAGE ON SEQUENCE public.imperia_nodes_id_seq TO imperia_app;
