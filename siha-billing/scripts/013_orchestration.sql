-- Technical parameters and simulated state are separate from customer-facing allocations.
CREATE TABLE public.imperia_node_profiles (
    node_id bigint PRIMARY KEY REFERENCES public.imperia_nodes ON DELETE CASCADE,
    settings jsonb NOT NULL DEFAULT '{}',
    credentials bytea,
    state jsonb NOT NULL DEFAULT '{}',
    bek_up_at timestamptz,
    panel_proxy bytea,
    CHECK (jsonb_typeof(settings)='object' AND NOT settings ?| ARRAY['password','api_token'])
);
CREATE TABLE public.imperia_exits (
    origin_id bigint REFERENCES public.imperia_nodes ON DELETE CASCADE,
    exit_id bigint REFERENCES public.imperia_nodes ON DELETE CASCADE,
    PRIMARY KEY (origin_id,exit_id),
    CHECK (origin_id<>exit_id)
);
CREATE INDEX imperia_exits_target ON public.imperia_exits(exit_id);
ALTER TABLE public.imperia_pools ADD COLUMN settings jsonb NOT NULL DEFAULT '{}';
CREATE TABLE public.imperia_operations (
    id uuid PRIMARY KEY,
    actor bigint,
    node_id bigint,
    verb text NOT NULL,
    preview boolean NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    outcome text NOT NULL DEFAULT 'running' CHECK (outcome IN
       ('running','planned','applied','simulated','failed','isolated','interrupted'))
);
CREATE INDEX imperia_ops_recent ON public.imperia_operations(started_at DESC);
CREATE UNIQUE INDEX imperia_ops_active ON public.imperia_operations((true)) WHERE finished_at IS NULL;
CREATE TABLE public.imperia_node_catalog (
    kind text NOT NULL,
    name text NOT NULL,
    settings jsonb NOT NULL,
    revision integer NOT NULL DEFAULT 1,
    PRIMARY KEY(kind,name)
);
GRANT SELECT, INSERT, UPDATE, DELETE ON public.imperia_node_profiles, public.imperia_exits,
    public.imperia_node_catalog TO imperia_app;
GRANT SELECT, INSERT, UPDATE(finished_at,outcome) ON public.imperia_operations TO imperia_app;
