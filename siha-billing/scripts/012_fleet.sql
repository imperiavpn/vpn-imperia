-- VPN Imperia inventory. Never reuse 001 servers, plan associations or legacy credentials.
CREATE TABLE public.imperia_pools (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 80),
    revision integer NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX imperia_pool_label ON public.imperia_pools (lower(label));
CREATE TABLE public.imperia_pool_members (
    pool_id bigint REFERENCES public.imperia_pools ON DELETE CASCADE,
    node_id bigint REFERENCES public.imperia_nodes ON DELETE CASCADE,
    PRIMARY KEY (pool_id, node_id)
);
CREATE INDEX imperia_members_node ON public.imperia_pool_members(node_id);
CREATE TABLE public.imperia_tariff_pools (
    tariff_id bigint REFERENCES public.tariffs ON DELETE CASCADE,
    pool_id bigint REFERENCES public.imperia_pools,
    position integer NOT NULL,
    PRIMARY KEY (tariff_id, pool_id),
    UNIQUE (tariff_id, position)
);

-- Device 0 is a purchase reservation, never a 3x-ui client.
CREATE TABLE public.imperia_allocations (
    period_id bigint REFERENCES public.subscription_periods ON DELETE CASCADE,
    device_num integer NOT NULL CHECK (device_num >= 0),
    generation bigint NOT NULL CHECK (generation >= 0),
    pool_id bigint NOT NULL,
    node_id bigint NOT NULL,
    PRIMARY KEY (period_id, device_num, pool_id),
    UNIQUE (period_id, device_num, node_id),
    FOREIGN KEY (pool_id, node_id) REFERENCES public.imperia_pool_members ON DELETE CASCADE
);
CREATE INDEX imperia_allocated_node ON public.imperia_allocations(node_id);
ALTER TABLE public.simulated_device_clients DROP CONSTRAINT simulated_device_clients_node_check;
ALTER TABLE public.simulated_device_clients ADD CONSTRAINT simulated_device_clients_node_check
    CHECK (node IN ('alpha','beta') OR node ~ '^n[1-9][0-9]*$');

CREATE TABLE public.imperia_traffic (
    node_id bigint REFERENCES public.imperia_nodes ON DELETE CASCADE,
    observed_at timestamptz NOT NULL,
    bytes bigint NOT NULL CHECK (bytes >= 0),
    PRIMARY KEY (node_id, observed_at)
);
CREATE INDEX imperia_load_window ON public.imperia_traffic(observed_at);
CREATE TABLE public.imperia_agent_runs (
    id uuid PRIMARY KEY,
    actor bigint,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz
);
CREATE TABLE public.imperia_agent_results (
    run_id uuid REFERENCES public.imperia_agent_runs ON DELETE CASCADE,
    node_id bigint NOT NULL,
    label text NOT NULL,
    revision integer NOT NULL,
    outcome text NOT NULL CHECK (outcome IN
      ('pending','disabled','isolated','updated','simulated','failed','timeout','changed','interrupted')),
    PRIMARY KEY (run_id,node_id)
);
GRANT DELETE ON public.imperia_nodes TO imperia_app;
GRANT USAGE ON SEQUENCE public.imperia_pools_id_seq TO imperia_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.imperia_pools TO imperia_app;
GRANT SELECT, INSERT, DELETE ON public.imperia_pool_members, public.imperia_tariff_pools,
    public.imperia_allocations, public.imperia_traffic TO imperia_app;
GRANT SELECT, INSERT, UPDATE(finished_at) ON public.imperia_agent_runs TO imperia_app;
GRANT SELECT, INSERT, UPDATE(outcome) ON public.imperia_agent_results TO imperia_app;

-- A subscription may explicitly override the inherited tariff list. Empty restores inheritance.
CREATE TABLE public.imperia_subscription_pools (
    subscription_id bigint REFERENCES public.subscriptions ON DELETE CASCADE,
    pool_id bigint REFERENCES public.imperia_pools,
    position integer NOT NULL,
    PRIMARY KEY (subscription_id,pool_id),
    UNIQUE (subscription_id,position)
);
GRANT SELECT, INSERT, DELETE ON public.imperia_subscription_pools TO imperia_app;
