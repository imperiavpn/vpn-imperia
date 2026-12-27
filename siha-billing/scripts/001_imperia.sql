-- VPN Imperia | PostgreSQL 17 | empty application schema
CREATE FUNCTION public.fn_devices_history_log() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
        INSERT INTO devices_history (
            device_id, user_id, device_short, short_id, os, name, plan_id,
            created_at, deleted_at, deleted_by
        ) VALUES (
            OLD.id, OLD.user_id, OLD.device_short, OLD.short_id,
            OLD.os, OLD.name, OLD.plan_id,
            OLD.created_at, NOW(), 'auto'
        );
        RETURN OLD;
    END;
    $$;

CREATE TABLE public.audit_log (
    id bigint NOT NULL,
    ts timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    who character varying(255) NOT NULL,
    action character varying(100) NOT NULL,
    target character varying(255),
    details jsonb
);

CREATE SEQUENCE public.audit_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.audit_log_id_seq OWNED BY public.audit_log.id;

CREATE TABLE public.blacklisted_domains (
    domain text NOT NULL,
    added_at timestamp without time zone DEFAULT now() NOT NULL,
    reason text
);

CREATE TABLE public.bot_buttons (
    id integer NOT NULL,
    menu character varying(30) NOT NULL,
    action character varying(50) NOT NULL,
    text character varying(255) NOT NULL,
    kind character varying(20) DEFAULT 'action'::character varying NOT NULL,
    msg_key character varying(50),
    "row" integer DEFAULT 0 NOT NULL,
    "position" integer DEFAULT 0 NOT NULL,
    enabled boolean DEFAULT true NOT NULL
);

CREATE SEQUENCE public.bot_buttons_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.bot_buttons_id_seq OWNED BY public.bot_buttons.id;

CREATE TABLE public.bot_messages (
    key character varying(50) NOT NULL,
    title character varying(255),
    text text,
    placeholders character varying(255)
);

CREATE TABLE public.bypass_ips (
    id integer NOT NULL,
    value character varying(255) NOT NULL,
    label character varying(255),
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP
);

CREATE SEQUENCE public.bypass_ips_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.bypass_ips_id_seq OWNED BY public.bypass_ips.id;

CREATE TABLE public.cdn_front_plans (
    front_id integer NOT NULL,
    plan_id integer NOT NULL
);

CREATE TABLE public.cdn_fronts (
    id integer NOT NULL,
    domain character varying(255) NOT NULL,
    provider character varying(32) DEFAULT ''::character varying NOT NULL,
    uplink_method character varying(8) DEFAULT 'OPTIONS'::character varying NOT NULL,
    origin_server_id integer,
    enabled boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    params jsonb,
    testing boolean DEFAULT false NOT NULL,
    template character varying(64) DEFAULT ''::character varying NOT NULL,
    test_path character varying(255) DEFAULT ''::character varying NOT NULL,
    test_uuid character varying(36) DEFAULT ''::character varying NOT NULL,
    role_bypass boolean DEFAULT true NOT NULL,
    role_sub boolean DEFAULT false NOT NULL
);

CREATE SEQUENCE public.cdn_fronts_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.cdn_fronts_id_seq OWNED BY public.cdn_fronts.id;

CREATE TABLE public.chargeback_reviews (
    id bigint NOT NULL,
    user_id bigint NOT NULL,
    payment_id bigint,
    provider_payment_id character varying(80),
    amount numeric(10,2) DEFAULT 0 NOT NULL,
    balance_after numeric(10,2),
    fraud_suspected boolean DEFAULT false NOT NULL,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    decided_at timestamp with time zone,
    decided_by character varying(64)
);

CREATE SEQUENCE public.chargeback_reviews_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.chargeback_reviews_id_seq OWNED BY public.chargeback_reviews.id;

CREATE TABLE public.connection_templates (
    id integer NOT NULL,
    name character varying(128) DEFAULT ''::character varying NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    is_fallback boolean DEFAULT false NOT NULL,
    inbound_json text DEFAULT ''::text NOT NULL,
    fp_rules_json text DEFAULT ''::text NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    client_stream_json text
);

CREATE SEQUENCE public.connection_templates_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.connection_templates_id_seq OWNED BY public.connection_templates.id;

CREATE TABLE public.device_hwid_blocks (
    device_id character varying(36) NOT NULL,
    hwid character varying(64) NOT NULL,
    blocked_until timestamp with time zone,
    permanent boolean DEFAULT false NOT NULL,
    reason character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    app_name character varying(50),
    device_os character varying(50),
    device_model character varying(128),
    app_version character varying(32),
    os_version character varying(32)
);

CREATE TABLE public.device_hwids (
    device_id character varying(36) NOT NULL,
    hwid character varying(64) NOT NULL,
    first_seen timestamp with time zone DEFAULT now() NOT NULL,
    app_name character varying(50),
    device_os character varying(50),
    device_model character varying(128),
    app_version character varying(32),
    os_version character varying(32),
    last_seen timestamp with time zone
);

CREATE TABLE public.device_ip_log (
    device_id character varying(36) NOT NULL,
    ip character varying(45) NOT NULL,
    first_seen_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    last_seen_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);

CREATE TABLE public.device_traffic_snapshots (
    id bigint NOT NULL,
    device_id character varying(36) NOT NULL,
    server_id integer NOT NULL,
    user_id bigint,
    captured_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    up_bytes bigint DEFAULT 0 NOT NULL,
    down_bytes bigint DEFAULT 0 NOT NULL,
    delta_up_bytes bigint DEFAULT 0 NOT NULL,
    delta_down_bytes bigint DEFAULT 0 NOT NULL
);

CREATE SEQUENCE public.device_traffic_snapshots_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.device_traffic_snapshots_id_seq OWNED BY public.device_traffic_snapshots.id;

CREATE TABLE public.devices (
    id character varying(36) NOT NULL,
    short_id character varying(10) DEFAULT ''::character varying NOT NULL,
    device_short character(4),
    user_id bigint,
    plan_id integer,
    plan_changed_at timestamp without time zone,
    name character varying(255),
    os character varying(50),
    key_string text,
    links_updated_at timestamp without time zone,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    hwid character varying(64),
    app_name character varying(50),
    device_os character varying(50),
    device_model character varying(128),
    hwid_bound_at timestamp with time zone,
    last_online_at timestamp with time zone,
    hwid_mismatch_count integer DEFAULT 0 NOT NULL,
    hwid_last_mismatch_at timestamp with time zone,
    lifetime_traffic_up_bytes bigint DEFAULT 0 NOT NULL,
    lifetime_traffic_down_bytes bigint DEFAULT 0 NOT NULL,
    is_paused boolean DEFAULT false NOT NULL,
    paused_at timestamp without time zone,
    expires_at timestamp with time zone,
    is_bonus boolean DEFAULT false NOT NULL,
    bonus_convert_plan_id integer,
    auto_renew boolean DEFAULT true NOT NULL,
    delete_on_expiry boolean DEFAULT false NOT NULL,
    data_quota_gb_bonus double precision DEFAULT 0 NOT NULL,
    user_count integer DEFAULT 1 NOT NULL,
    cdn_front_id integer,
    sub_front_id integer,
    is_debug boolean DEFAULT false NOT NULL,
    debug_config jsonb,
    client_uuid character varying(36),
    activated_at timestamp with time zone DEFAULT now(),
    app_version character varying(32),
    os_version character varying(32),
    hwid_last_seen timestamp with time zone,
    assigned_server_ids integer[],
    last_rebalanced_at timestamp without time zone,
    synced_server_ids integer[],
    sub_edge_domain_id integer
);

CREATE TABLE public.devices_history (
    id bigint NOT NULL,
    device_id character varying(36) NOT NULL,
    user_id bigint,
    device_short character(4),
    short_id character varying(10),
    os character varying(50),
    name character varying(255),
    plan_id integer,
    created_at timestamp without time zone,
    deleted_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    deleted_by character varying(16) DEFAULT 'auto'::character varying NOT NULL
);

CREATE SEQUENCE public.devices_history_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.devices_history_id_seq OWNED BY public.devices_history.id;

CREATE TABLE public.domain_pool (
    id integer NOT NULL,
    host character varying(255) NOT NULL,
    port integer,
    label character varying(255),
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    server_id integer
);

CREATE SEQUENCE public.domain_pool_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.domain_pool_id_seq OWNED BY public.domain_pool.id;

CREATE TABLE public.edge_domain_plans (
    domain_id integer NOT NULL,
    plan_id integer NOT NULL
);

CREATE TABLE public.edge_domain_targets (
    id integer NOT NULL,
    domain_id integer NOT NULL,
    server_id integer,
    ip character varying(45) NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.edge_domain_targets_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.edge_domain_targets_id_seq OWNED BY public.edge_domain_targets.id;

CREATE TABLE public.edge_domains (
    id integer NOT NULL,
    name character varying(255) NOT NULL,
    purpose character varying(16) DEFAULT 'sub'::character varying NOT NULL,
    dns_provider character varying(16) DEFAULT 'manual'::character varying NOT NULL,
    proxied boolean DEFAULT false NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    notes character varying(255),
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    master_cert_dir character varying(255),
    cname_target character varying(255),
    serve_lk boolean DEFAULT false,
    CONSTRAINT edge_domains_dns_provider_check CHECK (((dns_provider)::text = ANY ((ARRAY['selectel'::character varying, 'cloudflare'::character varying, 'manual'::character varying])::text[]))),
    CONSTRAINT edge_domains_purpose_check CHECK (((purpose)::text = ANY ((ARRAY['site'::character varying, 'tg_app'::character varying, 'sub'::character varying, 'cdn'::character varying])::text[])))
);

CREATE SEQUENCE public.edge_domains_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.edge_domains_id_seq OWNED BY public.edge_domains.id;

CREATE TABLE public.hwid_blacklist (
    hwid character varying(64) NOT NULL,
    user_id bigint,
    reason character varying(32) DEFAULT 'chargeback'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.identity_history (
    id bigint NOT NULL,
    user_id bigint,
    identity_type character varying(8) NOT NULL,
    identity_value character varying(255) NOT NULL,
    received_bonus boolean DEFAULT false NOT NULL,
    linked_at timestamp without time zone DEFAULT now() NOT NULL,
    bonus_at timestamp without time zone
);

CREATE SEQUENCE public.identity_history_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.identity_history_id_seq OWNED BY public.identity_history.id;

CREATE TABLE public.inbound_host_overrides (
    server_id integer NOT NULL,
    inbound_id integer NOT NULL,
    inbound_remark character varying(255),
    inbound_port integer,
    domain_id integer,
    url_params_json text,
    port_hop_range character varying(32),
    hop_interval integer,
    updated_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    client_template character varying(64),
    client_stream_json text,
    client_stream_mode character varying(16)
);

CREATE TABLE public.master_ips (
    ip character varying(45) NOT NULL,
    inbound boolean DEFAULT true NOT NULL,
    outbound boolean DEFAULT true NOT NULL,
    routing jsonb DEFAULT '{}'::jsonb NOT NULL,
    note character varying(200) DEFAULT ''::character varying NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.node_token_pw_confirms (
    id text NOT NULL,
    token character varying(64) NOT NULL,
    kind character varying(16) NOT NULL,
    new_hash text,
    expires_at timestamp with time zone NOT NULL,
    used_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.node_tokens (
    token character varying(64) NOT NULL,
    label character varying(100),
    enroll_ssh boolean DEFAULT true NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    password_hash text,
    password_set_at timestamp with time zone,
    base_url text
);

CREATE TABLE public.notification_log (
    id bigint NOT NULL,
    user_id bigint NOT NULL,
    kind character varying(32) NOT NULL,
    ref_key character varying(64) DEFAULT ''::character varying NOT NULL,
    channel character varying(32) NOT NULL,
    sent_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    ok boolean DEFAULT true NOT NULL,
    error text
);

CREATE SEQUENCE public.notification_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.notification_log_id_seq OWNED BY public.notification_log.id;

CREATE TABLE public.notification_views (
    notification_id bigint NOT NULL,
    user_id bigint NOT NULL,
    viewed_at timestamp without time zone DEFAULT now() NOT NULL,
    dismissed_at timestamp without time zone
);

CREATE TABLE public.notifications (
    id bigint NOT NULL,
    kind character varying(16) NOT NULL,
    title character varying(200) NOT NULL,
    body text DEFAULT ''::text NOT NULL,
    target_user_id bigint,
    max_views integer,
    max_unique_users integer,
    expires_at timestamp without time zone,
    is_active boolean DEFAULT true NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    created_by character varying(64) DEFAULT 'admin'::character varying NOT NULL,
    CONSTRAINT notifications_check CHECK ((((kind)::text <> 'personal'::text) OR (target_user_id IS NOT NULL))),
    CONSTRAINT notifications_kind_check CHECK (((kind)::text = ANY ((ARRAY['ad'::character varying, 'info'::character varying, 'personal'::character varying])::text[])))
);

CREATE SEQUENCE public.notifications_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.notifications_id_seq OWNED BY public.notifications.id;

CREATE TABLE public.partner_earnings (
    id bigint NOT NULL,
    partner_id bigint NOT NULL,
    referral_id bigint,
    source_payment_ref character varying(255),
    amount_rub numeric(12,2) NOT NULL,
    state character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    rate_rub_usdt numeric(18,6),
    amount_usdt numeric(18,6),
    accrued_at timestamp with time zone DEFAULT now() NOT NULL,
    converted_at timestamp with time zone,
    clawback_debited boolean DEFAULT false NOT NULL,
    debt_offset_rub numeric(12,2) DEFAULT 0 NOT NULL,
    CONSTRAINT partner_earnings_amount_rub_check CHECK (((amount_rub >= (0)::numeric) OR ((state)::text = ANY ((ARRAY['refund'::character varying, 'debt'::character varying])::text[]))))
);

CREATE SEQUENCE public.partner_earnings_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.partner_earnings_id_seq OWNED BY public.partner_earnings.id;

CREATE TABLE public.partner_withdrawals (
    id bigint NOT NULL,
    partner_id bigint NOT NULL,
    amount_usdt numeric(18,6) NOT NULL,
    commission_usdt numeric(18,6) DEFAULT 0 NOT NULL,
    network character varying(16) NOT NULL,
    address character varying(255) NOT NULL,
    memo character varying(255),
    state character varying(16) DEFAULT 'requested'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    paid_at timestamp with time zone,
    admin_note character varying(255),
    CONSTRAINT partner_withdrawals_amount_usdt_check CHECK ((amount_usdt > (0)::numeric))
);

CREATE SEQUENCE public.partner_withdrawals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.partner_withdrawals_id_seq OWNED BY public.partner_withdrawals.id;

CREATE TABLE public.payments (
    id bigint NOT NULL,
    user_id bigint,
    provider character varying(50) DEFAULT 'platega'::character varying NOT NULL,
    provider_payment_id character varying(255),
    amount numeric(12,2) NOT NULL,
    currency character varying(10) DEFAULT 'RUB'::character varying NOT NULL,
    status character varying(30) DEFAULT 'pending'::character varying NOT NULL,
    payment_url text,
    meta jsonb,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    completed_at timestamp without time zone,
    disputed_at timestamp without time zone
);

CREATE SEQUENCE public.payments_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.payments_id_seq OWNED BY public.payments.id;

CREATE TABLE public.plan_pools (
    plan_id integer NOT NULL,
    pool_id integer NOT NULL
);

CREATE TABLE public.plan_servers (
    plan_id integer NOT NULL,
    server_id integer NOT NULL
);

CREATE TABLE public.plans (
    id integer NOT NULL,
    name character varying(100) NOT NULL,
    price_per_day numeric(10,2) NOT NULL,
    description text,
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    is_private boolean DEFAULT false NOT NULL,
    sub_format character varying(16) DEFAULT 'plain'::character varying NOT NULL,
    billing_period character varying(8) DEFAULT 'day'::character varying NOT NULL,
    is_bypass boolean DEFAULT false NOT NULL,
    built_in_reserve boolean DEFAULT false NOT NULL,
    cdn_standalone boolean DEFAULT false NOT NULL,
    cdn_testing boolean DEFAULT false NOT NULL,
    data_quota_gb double precision,
    price_tiers jsonb,
    quota_tiers jsonb,
    bonus_role character varying(16),
    bonus_days integer,
    bonus_convert_to_plan_id integer,
    announce text,
    device_slots smallint
);

CREATE SEQUENCE public.plans_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.plans_id_seq OWNED BY public.plans.id;

CREATE TABLE public.pool_connections (
    id integer NOT NULL,
    pool_id integer NOT NULL,
    server_id integer NOT NULL,
    conn_type character varying(32) DEFAULT ''::character varying NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    conn_type2 character varying(32)
);

CREATE SEQUENCE public.pool_connections_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.pool_connections_id_seq OWNED BY public.pool_connections.id;

CREATE TABLE public.pool_servers (
    pool_id integer NOT NULL,
    server_id integer NOT NULL
);

CREATE TABLE public.promo_codes (
    code character varying(20) NOT NULL,
    bonus_amount numeric(10,2),
    max_uses integer,
    current_uses integer DEFAULT 0 NOT NULL,
    expires_at timestamp without time zone,
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    created_by character varying(64) DEFAULT 'admin'::character varying NOT NULL,
    kind character varying(16) DEFAULT 'balance'::character varying NOT NULL,
    owner_user_id bigint,
    grant_plan_id integer,
    CONSTRAINT promo_codes_bonus_amount_check CHECK ((bonus_amount > (0)::numeric)),
    CONSTRAINT promo_codes_current_uses_check CHECK ((current_uses >= 0)),
    CONSTRAINT promo_codes_max_uses_check CHECK (((max_uses IS NULL) OR (max_uses > 0)))
);

CREATE TABLE public.routing_rules (
    id integer NOT NULL,
    kind character varying(10) DEFAULT 'direct'::character varying NOT NULL,
    target character varying(10) DEFAULT 'domain'::character varying NOT NULL,
    value character varying(255) NOT NULL,
    note character varying(255),
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP
);

CREATE SEQUENCE public.routing_rules_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.routing_rules_id_seq OWNED BY public.routing_rules.id;

CREATE TABLE public.server_flags (
    id integer NOT NULL,
    label character varying(128) NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.server_flags_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.server_flags_id_seq OWNED BY public.server_flags.id;

CREATE TABLE public.server_pools (
    id integer NOT NULL,
    name character varying(64) NOT NULL,
    description character varying(255),
    created_at timestamp without time zone DEFAULT now() NOT NULL,
    pool_kind character varying(16) DEFAULT 'server'::character varying NOT NULL,
    routing_ref character varying(64),
    balancer_strategy character varying(24),
    observatory_interval character varying(16),
    observatory_interval_happ character varying(16),
    observatory_timeout character varying(16),
    policy_uplink_only integer,
    policy_downlink_only integer,
    sort_order integer DEFAULT 0 NOT NULL,
    inbound_protocol character varying(16),
    container_json text,
    split_primary character varying(32)
);

CREATE SEQUENCE public.server_pools_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.server_pools_id_seq OWNED BY public.server_pools.id;

CREATE TABLE public.servers (
    id integer NOT NULL,
    name character varying(255) NOT NULL,
    scheme character varying(10) DEFAULT 'https'::character varying NOT NULL,
    host character varying(255) NOT NULL,
    port integer DEFAULT 2053 NOT NULL,
    base_path character varying(255) DEFAULT ''::character varying NOT NULL,
    login character varying(255) DEFAULT 'admin'::character varying NOT NULL,
    password text DEFAULT 'admin'::character varying NOT NULL,
    api_token text DEFAULT ''::character varying NOT NULL,
    client_host character varying(255) DEFAULT ''::character varying NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    sort_order integer DEFAULT 0 NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    display_name character varying(255) DEFAULT ''::character varying NOT NULL,
    is_origin boolean DEFAULT false NOT NULL,
    auto_suffix character varying(64),
    ssh_port integer,
    panel_proxy_path character varying(128),
    bek_host character varying(255) DEFAULT ''::character varying NOT NULL,
    bek_ssh_port integer,
    bek_up_at timestamp with time zone,
    bek_name character varying(128)
);

CREATE SEQUENCE public.servers_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.servers_id_seq OWNED BY public.servers.id;

CREATE TABLE public.site_content (
    key character varying(128) NOT NULL,
    lang character varying(8) DEFAULT 'ru'::character varying NOT NULL,
    value text DEFAULT ''::text NOT NULL,
    title character varying(255) DEFAULT ''::character varying NOT NULL,
    placeholders character varying(255) DEFAULT ''::character varying NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL,
    updated_by character varying(64) DEFAULT 'system'::character varying NOT NULL,
    CONSTRAINT site_content_lang_check CHECK (((lang)::text = ANY ((ARRAY['ru'::character varying, 'en'::character varying])::text[])))
);

CREATE TABLE public.sub_settings (
    key character varying(64) NOT NULL,
    value text DEFAULT ''::text NOT NULL,
    updated_at timestamp without time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.subscription_telemetry (
    id bigint NOT NULL,
    sub_id character varying(64) NOT NULL,
    user_agent text,
    ip character varying(45),
    url text,
    raw_headers jsonb,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.subscription_telemetry_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.subscription_telemetry_id_seq OWNED BY public.subscription_telemetry.id;

CREATE TABLE public.support_messages (
    id bigint NOT NULL,
    thread_id bigint NOT NULL,
    session_id bigint,
    direction character varying(8) NOT NULL,
    sender_role character varying(16) DEFAULT 'client'::character varying NOT NULL,
    channel character varying(8) DEFAULT 'web'::character varying NOT NULL,
    text text DEFAULT ''::text NOT NULL,
    file_id character varying(256),
    file_type character varying(12),
    file_name character varying(256),
    file_size bigint,
    tg_message_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE SEQUENCE public.support_messages_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.support_messages_id_seq OWNED BY public.support_messages.id;

CREATE TABLE public.support_operators (
    tg_user_id bigint NOT NULL,
    name character varying(128),
    role character varying(16) DEFAULT 'operator'::character varying NOT NULL,
    group_chat_id bigint,
    max_slots integer DEFAULT 5 NOT NULL,
    active boolean DEFAULT true NOT NULL,
    last_active_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.support_sessions (
    id bigint NOT NULL,
    thread_id bigint NOT NULL,
    operator_id bigint,
    operator_topic_id bigint,
    status character varying(16) DEFAULT 'unassigned'::character varying NOT NULL,
    opened_at timestamp with time zone DEFAULT now() NOT NULL,
    assigned_at timestamp with time zone,
    operator_last_reply_at timestamp with time zone,
    client_last_msg_at timestamp with time zone,
    last_dispatch_at timestamp with time zone,
    closed_at timestamp with time zone,
    close_reason character varying(24)
);

CREATE SEQUENCE public.support_sessions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.support_sessions_id_seq OWNED BY public.support_sessions.id;

CREATE TABLE public.support_threads (
    id bigint NOT NULL,
    person_kind character varying(16) DEFAULT 'tg'::character varying NOT NULL,
    tg_user_id bigint,
    user_id bigint,
    web_session character varying(64),
    forum_chat_id bigint NOT NULL,
    forum_thread_id bigint,
    title character varying(160),
    status character varying(16) DEFAULT 'open'::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    last_msg_at timestamp with time zone DEFAULT now() NOT NULL,
    client_last_read_at timestamp with time zone,
    tg_nudge_at timestamp with time zone,
    web_nudge_at timestamp with time zone,
    web_notif_id bigint
);

CREATE SEQUENCE public.support_threads_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.support_threads_id_seq OWNED BY public.support_threads.id;

CREATE TABLE public.tariff_access (
    user_id bigint NOT NULL,
    plan_id integer NOT NULL,
    kind character varying(8) NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT tariff_access_kind_check CHECK (((kind)::text = ANY ((ARRAY['allow'::character varying, 'deny'::character varying])::text[])))
);

CREATE TABLE public.transaction_items (
    id integer NOT NULL,
    transaction_id integer NOT NULL,
    device_id character varying(36),
    device_short character(4),
    device_name character varying(255),
    plan_id integer,
    plan_name character varying(100),
    price_per_day numeric(10,2) NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    hours integer,
    amount_num numeric(10,2)
);

CREATE SEQUENCE public.transaction_items_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.transaction_items_id_seq OWNED BY public.transaction_items.id;

CREATE TABLE public.transactions (
    id integer NOT NULL,
    user_id bigint,
    type character varying(50),
    title character varying(255),
    description text,
    amount character varying(50),
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    amount_num numeric(12,2),
    spent_from_main numeric(12,2),
    spent_from_bonus numeric(12,2)
);

CREATE SEQUENCE public.transactions_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.transactions_id_seq OWNED BY public.transactions.id;

CREATE TABLE public.user_allowed_plans (
    user_id bigint NOT NULL,
    plan_id integer NOT NULL,
    granted_at timestamp without time zone DEFAULT now() NOT NULL,
    granted_by character varying(64) DEFAULT 'admin'::character varying NOT NULL
);

CREATE TABLE public.user_promo_activations (
    user_id bigint NOT NULL,
    code character varying(20) NOT NULL,
    activated_at timestamp without time zone DEFAULT now() NOT NULL,
    bonus_credited numeric(10,2) NOT NULL
);

CREATE SEQUENCE public.users_user_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

CREATE TABLE public.users (
    user_id bigint DEFAULT nextval('public.users_user_id_seq'::regclass) NOT NULL,
    tg_id bigint,
    google_id character varying(255),
    user_short character(7),
    username character varying(255),
    balance_main numeric(10,2) DEFAULT 0.00 NOT NULL,
    balance_bonus numeric(10,2) DEFAULT 0.00 NOT NULL,
    days_left integer DEFAULT 0,
    invited_by bigint,
    magic_token character varying(100),
    phone character varying(50),
    bonus_given boolean DEFAULT false,
    phone_bonus_given boolean DEFAULT false,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP,
    is_frozen boolean DEFAULT false NOT NULL,
    frozen_at timestamp without time zone,
    google_email character varying(255),
    full_name character varying(255),
    is_deleted boolean DEFAULT false NOT NULL,
    is_inactive boolean DEFAULT false NOT NULL,
    inactive_since timestamp without time zone,
    broadcast_failures integer DEFAULT 0 NOT NULL,
    subscription_stopped boolean DEFAULT false NOT NULL,
    subscription_stopped_at timestamp without time zone,
    subscription_expires_at timestamp with time zone,
    is_partner boolean DEFAULT false NOT NULL,
    trial_granted boolean DEFAULT false NOT NULL,
    excluded_from_analytics boolean DEFAULT false NOT NULL,
    channel_bonus_checked_at timestamp without time zone,
    is_chargeback_banned boolean DEFAULT false NOT NULL,
    chargeback_banned_at timestamp with time zone,
    email character varying(255),
    password_hash character varying(255),
    email_verified_at timestamp without time zone,
    email_verification_code character varying(10),
    email_verification_expires_at timestamp without time zone,
    email_code_requested_at timestamp without time zone,
    email_code_requests_count integer DEFAULT 0 NOT NULL,
    email_verify_attempts integer DEFAULT 0 NOT NULL,
    magic_token_expires_at timestamp without time zone,
    email_bonus_given boolean DEFAULT false NOT NULL,
    referral_first_topup_bonus_given boolean DEFAULT false NOT NULL,
    referral_first_device_bonus_given boolean DEFAULT false NOT NULL,
    referral_activated_notified boolean DEFAULT false NOT NULL,
    referral_revshare_total numeric(12,2) DEFAULT 0 NOT NULL,
    tg_link_token character varying(64),
    tg_link_token_expires_at timestamp without time zone,
    resurrected_at timestamp without time zone,
    resurrected_via character varying(8),
    login character varying(64),
    canonical_email character varying(255),
    partner_debt_rub numeric(12,2) DEFAULT 0 NOT NULL
);

CREATE MATERIALIZED VIEW public.user_topup_stats AS
 WITH inc AS (
         SELECT transactions.user_id,
            count(*) AS topup_count,
            COALESCE(sum((NULLIF(regexp_replace((transactions.amount)::text, '[^0-9.]'::text, ''::text, 'g'::text), ''::text))::numeric), (0)::numeric) AS topup_total
           FROM public.transactions
          WHERE ((transactions.type)::text = 'income'::text)
          GROUP BY transactions.user_id
        ), days AS (
         SELECT DISTINCT transactions.user_id,
            (transactions.created_at)::date AS d
           FROM public.transactions
          WHERE ((transactions.type)::text = 'income'::text)
        ), islands AS (
         SELECT days.user_id,
            (days.d - (row_number() OVER (PARTITION BY days.user_id ORDER BY days.d))::integer) AS grp
           FROM days
        ), streak AS (
         SELECT s.user_id,
            max(s.c) AS topup_streak
           FROM ( SELECT islands.user_id,
                    islands.grp,
                    count(*) AS c
                   FROM islands
                  GROUP BY islands.user_id, islands.grp) s
          GROUP BY s.user_id
        ), dev AS (
         SELECT d.user_id,
            count(*) AS device_count,
            COALESCE(sum(p.price_per_day), (0)::numeric) AS daily_cost
           FROM (public.devices d
             LEFT JOIN public.plans p ON ((p.id = d.plan_id)))
          GROUP BY d.user_id
        )
 SELECT u.user_id,
    COALESCE(inc.topup_count, (0)::bigint) AS topup_count,
    (COALESCE(inc.topup_total, (0)::numeric))::double precision AS topup_total,
    COALESCE(streak.topup_streak, (0)::bigint) AS topup_streak,
    COALESCE(dev.device_count, (0)::bigint) AS device_count,
    (COALESCE(dev.daily_cost, (0)::numeric))::double precision AS daily_cost
   FROM (((public.users u
     LEFT JOIN inc ON ((inc.user_id = u.user_id)))
     LEFT JOIN streak ON ((streak.user_id = u.user_id)))
     LEFT JOIN dev ON ((dev.user_id = u.user_id)))
  WITH DATA;

CREATE MATERIALIZED VIEW public.user_traffic_total AS
 WITH recent AS (
         SELECT device_traffic_snapshots.user_id,
            (COALESCE(sum(device_traffic_snapshots.delta_up_bytes), (0)::numeric))::bigint AS up,
            (COALESCE(sum(device_traffic_snapshots.delta_down_bytes), (0)::numeric))::bigint AS down,
            max(device_traffic_snapshots.captured_at) AS last_captured_at
           FROM public.device_traffic_snapshots
          WHERE (device_traffic_snapshots.user_id IS NOT NULL)
          GROUP BY device_traffic_snapshots.user_id
        ), archived AS (
         SELECT devices.user_id,
            (COALESCE(sum(devices.lifetime_traffic_up_bytes), (0)::numeric))::bigint AS up,
            (COALESCE(sum(devices.lifetime_traffic_down_bytes), (0)::numeric))::bigint AS down
           FROM public.devices
          WHERE (devices.user_id IS NOT NULL)
          GROUP BY devices.user_id
        ), merged AS (
         SELECT recent.user_id,
            recent.up,
            recent.down,
            recent.last_captured_at
           FROM recent
        UNION ALL
         SELECT archived.user_id,
            archived.up,
            archived.down,
            NULL::timestamp without time zone AS "timestamp"
           FROM archived
        )
 SELECT user_id,
    (COALESCE(sum(up), (0)::numeric))::bigint AS up_bytes,
    (COALESCE(sum(down), (0)::numeric))::bigint AS down_bytes,
    (COALESCE(sum((up + down)), (0)::numeric))::bigint AS total_bytes,
    max(last_captured_at) AS last_captured_at
   FROM merged
  GROUP BY user_id
  WITH DATA;

CREATE TABLE public.xray_pending_ops (
    id bigint NOT NULL,
    op_type character varying(50) NOT NULL,
    server_id integer,
    email character varying(255) NOT NULL,
    client_uuid character varying(64),
    old_uuid character varying(64),
    tariff character varying(50),
    attempts integer DEFAULT 0 NOT NULL,
    last_error text,
    scheduled_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    created_at timestamp without time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    dead boolean DEFAULT false NOT NULL
);

CREATE SEQUENCE public.xray_pending_ops_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.xray_pending_ops_id_seq OWNED BY public.xray_pending_ops.id;

ALTER TABLE ONLY public.audit_log ALTER COLUMN id SET DEFAULT nextval('public.audit_log_id_seq'::regclass);

ALTER TABLE ONLY public.bot_buttons ALTER COLUMN id SET DEFAULT nextval('public.bot_buttons_id_seq'::regclass);

ALTER TABLE ONLY public.bypass_ips ALTER COLUMN id SET DEFAULT nextval('public.bypass_ips_id_seq'::regclass);

ALTER TABLE ONLY public.cdn_fronts ALTER COLUMN id SET DEFAULT nextval('public.cdn_fronts_id_seq'::regclass);

ALTER TABLE ONLY public.chargeback_reviews ALTER COLUMN id SET DEFAULT nextval('public.chargeback_reviews_id_seq'::regclass);

ALTER TABLE ONLY public.connection_templates ALTER COLUMN id SET DEFAULT nextval('public.connection_templates_id_seq'::regclass);

ALTER TABLE ONLY public.device_traffic_snapshots ALTER COLUMN id SET DEFAULT nextval('public.device_traffic_snapshots_id_seq'::regclass);

ALTER TABLE ONLY public.devices_history ALTER COLUMN id SET DEFAULT nextval('public.devices_history_id_seq'::regclass);

ALTER TABLE ONLY public.domain_pool ALTER COLUMN id SET DEFAULT nextval('public.domain_pool_id_seq'::regclass);

ALTER TABLE ONLY public.edge_domain_targets ALTER COLUMN id SET DEFAULT nextval('public.edge_domain_targets_id_seq'::regclass);

ALTER TABLE ONLY public.edge_domains ALTER COLUMN id SET DEFAULT nextval('public.edge_domains_id_seq'::regclass);

ALTER TABLE ONLY public.identity_history ALTER COLUMN id SET DEFAULT nextval('public.identity_history_id_seq'::regclass);

ALTER TABLE ONLY public.notification_log ALTER COLUMN id SET DEFAULT nextval('public.notification_log_id_seq'::regclass);

ALTER TABLE ONLY public.notifications ALTER COLUMN id SET DEFAULT nextval('public.notifications_id_seq'::regclass);

ALTER TABLE ONLY public.partner_earnings ALTER COLUMN id SET DEFAULT nextval('public.partner_earnings_id_seq'::regclass);

ALTER TABLE ONLY public.partner_withdrawals ALTER COLUMN id SET DEFAULT nextval('public.partner_withdrawals_id_seq'::regclass);

ALTER TABLE ONLY public.payments ALTER COLUMN id SET DEFAULT nextval('public.payments_id_seq'::regclass);

ALTER TABLE ONLY public.plans ALTER COLUMN id SET DEFAULT nextval('public.plans_id_seq'::regclass);

ALTER TABLE ONLY public.pool_connections ALTER COLUMN id SET DEFAULT nextval('public.pool_connections_id_seq'::regclass);

ALTER TABLE ONLY public.routing_rules ALTER COLUMN id SET DEFAULT nextval('public.routing_rules_id_seq'::regclass);

ALTER TABLE ONLY public.server_flags ALTER COLUMN id SET DEFAULT nextval('public.server_flags_id_seq'::regclass);

ALTER TABLE ONLY public.server_pools ALTER COLUMN id SET DEFAULT nextval('public.server_pools_id_seq'::regclass);

ALTER TABLE ONLY public.servers ALTER COLUMN id SET DEFAULT nextval('public.servers_id_seq'::regclass);

ALTER TABLE ONLY public.subscription_telemetry ALTER COLUMN id SET DEFAULT nextval('public.subscription_telemetry_id_seq'::regclass);

ALTER TABLE ONLY public.support_messages ALTER COLUMN id SET DEFAULT nextval('public.support_messages_id_seq'::regclass);

ALTER TABLE ONLY public.support_sessions ALTER COLUMN id SET DEFAULT nextval('public.support_sessions_id_seq'::regclass);

ALTER TABLE ONLY public.support_threads ALTER COLUMN id SET DEFAULT nextval('public.support_threads_id_seq'::regclass);

ALTER TABLE ONLY public.transaction_items ALTER COLUMN id SET DEFAULT nextval('public.transaction_items_id_seq'::regclass);

ALTER TABLE ONLY public.transactions ALTER COLUMN id SET DEFAULT nextval('public.transactions_id_seq'::regclass);

ALTER TABLE ONLY public.xray_pending_ops ALTER COLUMN id SET DEFAULT nextval('public.xray_pending_ops_id_seq'::regclass);

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.blacklisted_domains
    ADD CONSTRAINT blacklisted_domains_pkey PRIMARY KEY (domain);

ALTER TABLE ONLY public.bot_buttons
    ADD CONSTRAINT bot_buttons_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.bot_messages
    ADD CONSTRAINT bot_messages_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.bypass_ips
    ADD CONSTRAINT bypass_ips_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.cdn_front_plans
    ADD CONSTRAINT cdn_front_plans_pkey PRIMARY KEY (front_id, plan_id);

ALTER TABLE ONLY public.cdn_fronts
    ADD CONSTRAINT cdn_fronts_domain_key UNIQUE (domain);

ALTER TABLE ONLY public.cdn_fronts
    ADD CONSTRAINT cdn_fronts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.chargeback_reviews
    ADD CONSTRAINT chargeback_reviews_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.connection_templates
    ADD CONSTRAINT connection_templates_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.device_hwid_blocks
    ADD CONSTRAINT device_hwid_blocks_pkey PRIMARY KEY (device_id, hwid);

ALTER TABLE ONLY public.device_hwids
    ADD CONSTRAINT device_hwids_pkey PRIMARY KEY (device_id, hwid);

ALTER TABLE ONLY public.device_ip_log
    ADD CONSTRAINT device_ip_log_pkey PRIMARY KEY (device_id, ip);

ALTER TABLE ONLY public.device_traffic_snapshots
    ADD CONSTRAINT device_traffic_snapshots_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.devices_history
    ADD CONSTRAINT devices_history_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_user_devshort_key UNIQUE (user_id, device_short);

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_user_id_device_short_key UNIQUE (user_id, device_short);

ALTER TABLE ONLY public.domain_pool
    ADD CONSTRAINT domain_pool_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.edge_domain_plans
    ADD CONSTRAINT edge_domain_plans_pkey PRIMARY KEY (domain_id, plan_id);

ALTER TABLE ONLY public.edge_domain_targets
    ADD CONSTRAINT edge_domain_targets_domain_id_ip_key UNIQUE (domain_id, ip);

ALTER TABLE ONLY public.edge_domain_targets
    ADD CONSTRAINT edge_domain_targets_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.edge_domains
    ADD CONSTRAINT edge_domains_name_key UNIQUE (name);

ALTER TABLE ONLY public.edge_domains
    ADD CONSTRAINT edge_domains_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.hwid_blacklist
    ADD CONSTRAINT hwid_blacklist_pkey PRIMARY KEY (hwid);

ALTER TABLE ONLY public.identity_history
    ADD CONSTRAINT identity_history_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.inbound_host_overrides
    ADD CONSTRAINT inbound_host_overrides_pkey PRIMARY KEY (server_id, inbound_id);

ALTER TABLE ONLY public.master_ips
    ADD CONSTRAINT master_ips_pkey PRIMARY KEY (ip);

ALTER TABLE ONLY public.node_token_pw_confirms
    ADD CONSTRAINT node_token_pw_confirms_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.node_tokens
    ADD CONSTRAINT node_tokens_pkey PRIMARY KEY (token);

ALTER TABLE ONLY public.notification_log
    ADD CONSTRAINT notification_log_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.notification_log
    ADD CONSTRAINT notification_log_user_id_kind_ref_key_key UNIQUE (user_id, kind, ref_key);

ALTER TABLE ONLY public.notification_views
    ADD CONSTRAINT notification_views_pkey PRIMARY KEY (notification_id, user_id);

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT notifications_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.partner_earnings
    ADD CONSTRAINT partner_earnings_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.partner_withdrawals
    ADD CONSTRAINT partner_withdrawals_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.payments
    ADD CONSTRAINT payments_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.payments
    ADD CONSTRAINT payments_provider_payment_id_key UNIQUE (provider_payment_id);

ALTER TABLE ONLY public.plan_pools
    ADD CONSTRAINT plan_pools_pkey PRIMARY KEY (plan_id, pool_id);

ALTER TABLE ONLY public.plan_servers
    ADD CONSTRAINT plan_servers_pkey PRIMARY KEY (plan_id, server_id);

ALTER TABLE ONLY public.plans
    ADD CONSTRAINT plans_name_key UNIQUE (name);

ALTER TABLE ONLY public.plans
    ADD CONSTRAINT plans_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.pool_connections
    ADD CONSTRAINT pool_connections_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.pool_servers
    ADD CONSTRAINT pool_servers_pkey PRIMARY KEY (pool_id, server_id);

ALTER TABLE ONLY public.promo_codes
    ADD CONSTRAINT promo_codes_pkey PRIMARY KEY (code);

ALTER TABLE ONLY public.routing_rules
    ADD CONSTRAINT routing_rules_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.server_flags
    ADD CONSTRAINT server_flags_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.server_pools
    ADD CONSTRAINT server_pools_name_key UNIQUE (name);

ALTER TABLE ONLY public.server_pools
    ADD CONSTRAINT server_pools_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.servers
    ADD CONSTRAINT servers_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.site_content
    ADD CONSTRAINT site_content_pkey PRIMARY KEY (key, lang);

ALTER TABLE ONLY public.sub_settings
    ADD CONSTRAINT sub_settings_pkey PRIMARY KEY (key);

ALTER TABLE ONLY public.subscription_telemetry
    ADD CONSTRAINT subscription_telemetry_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.support_messages
    ADD CONSTRAINT support_messages_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.support_operators
    ADD CONSTRAINT support_operators_pkey PRIMARY KEY (tg_user_id);

ALTER TABLE ONLY public.support_sessions
    ADD CONSTRAINT support_sessions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.support_threads
    ADD CONSTRAINT support_threads_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.tariff_access
    ADD CONSTRAINT tariff_access_pkey PRIMARY KEY (user_id, plan_id);

ALTER TABLE ONLY public.transaction_items
    ADD CONSTRAINT transaction_items_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.transactions
    ADD CONSTRAINT transactions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.user_allowed_plans
    ADD CONSTRAINT user_allowed_plans_pkey PRIMARY KEY (user_id, plan_id);

ALTER TABLE ONLY public.user_promo_activations
    ADD CONSTRAINT user_promo_activations_pkey PRIMARY KEY (user_id, code);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_email_key UNIQUE (email);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_google_id_key UNIQUE (google_id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_login_key UNIQUE (login);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_magic_token_key UNIQUE (magic_token);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (user_id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_tg_id_key UNIQUE (tg_id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_user_short_key UNIQUE (user_short);

ALTER TABLE ONLY public.xray_pending_ops
    ADD CONSTRAINT xray_pending_ops_pkey PRIMARY KEY (id);

CREATE INDEX idx_audit_log_action ON public.audit_log USING btree (action, ts DESC);

CREATE INDEX idx_audit_log_ts ON public.audit_log USING btree (ts DESC);

CREATE INDEX idx_bot_buttons_menu ON public.bot_buttons USING btree (menu, "row", "position");

CREATE INDEX idx_cdn_front_plans_plan ON public.cdn_front_plans USING btree (plan_id);

CREATE INDEX idx_chargeback_reviews_pending ON public.chargeback_reviews USING btree (created_at DESC) WHERE ((status)::text = 'pending'::text);

CREATE UNIQUE INDEX idx_conn_templates_fallback ON public.connection_templates USING btree (is_fallback) WHERE is_fallback;

CREATE INDEX idx_device_hwid_blocks_dev ON public.device_hwid_blocks USING btree (device_id);

CREATE INDEX idx_device_ip_log_device ON public.device_ip_log USING btree (device_id);

CREATE INDEX idx_devices_bonus_expiry ON public.devices USING btree (expires_at) WHERE (is_bonus = true);

CREATE INDEX idx_devices_delete_on_expiry ON public.devices USING btree (id) WHERE delete_on_expiry;

CREATE INDEX idx_devices_history_deleted_at ON public.devices_history USING btree (deleted_at DESC);

CREATE INDEX idx_devices_history_user ON public.devices_history USING btree (user_id);

CREATE INDEX idx_devices_pending ON public.devices USING btree (id) WHERE (activated_at IS NULL);

CREATE INDEX idx_devices_user_id ON public.devices USING btree (user_id);

CREATE INDEX idx_domain_pool_sort ON public.domain_pool USING btree (sort_order, id);

CREATE INDEX idx_edge_domain_plans_plan ON public.edge_domain_plans USING btree (plan_id);

CREATE INDEX idx_edge_domain_targets_domain ON public.edge_domain_targets USING btree (domain_id);

CREATE INDEX idx_hwid_blacklist_user ON public.hwid_blacklist USING btree (user_id);

CREATE INDEX idx_identity_history_lookup ON public.identity_history USING btree (identity_type, lower((identity_value)::text));

CREATE INDEX idx_identity_history_user ON public.identity_history USING btree (user_id);

CREATE INDEX idx_notif_views_user ON public.notification_views USING btree (user_id);

CREATE INDEX idx_notifications_active_created ON public.notifications USING btree (created_at DESC) WHERE (is_active = true);

CREATE INDEX idx_notifications_target_user ON public.notifications USING btree (target_user_id) WHERE (target_user_id IS NOT NULL);

CREATE INDEX idx_nt_pw_confirms_expires ON public.node_token_pw_confirms USING btree (expires_at);

CREATE INDEX idx_overrides_server ON public.inbound_host_overrides USING btree (server_id);

CREATE INDEX idx_partner_earnings_partner ON public.partner_earnings USING btree (partner_id);

CREATE INDEX idx_partner_earnings_payref ON public.partner_earnings USING btree (source_payment_ref) WHERE ((state)::text = 'pending'::text);

CREATE INDEX idx_partner_earnings_pending ON public.partner_earnings USING btree (accrued_at) WHERE ((state)::text = 'pending'::text);

CREATE INDEX idx_partner_withdrawals_partner ON public.partner_withdrawals USING btree (partner_id);

CREATE INDEX idx_partner_withdrawals_pending ON public.partner_withdrawals USING btree (created_at DESC) WHERE ((state)::text = 'requested'::text);

CREATE INDEX idx_payments_created ON public.payments USING btree (created_at DESC);

CREATE INDEX idx_payments_status ON public.payments USING btree (status);

CREATE INDEX idx_payments_user ON public.payments USING btree (user_id);

CREATE INDEX idx_pool_connections_pool ON public.pool_connections USING btree (pool_id);

CREATE INDEX idx_promo_activations_user_time ON public.user_promo_activations USING btree (user_id, activated_at DESC);

CREATE INDEX idx_promo_expires ON public.promo_codes USING btree (expires_at) WHERE (expires_at IS NOT NULL);

CREATE INDEX idx_routing_rules_active ON public.routing_rules USING btree (kind, is_active);

CREATE INDEX idx_servers_sort ON public.servers USING btree (sort_order, id);

CREATE INDEX idx_sub_telemetry_created ON public.subscription_telemetry USING btree (created_at DESC);

CREATE INDEX idx_sub_telemetry_sub_id ON public.subscription_telemetry USING btree (sub_id, created_at DESC);

CREATE INDEX idx_support_messages_thread ON public.support_messages USING btree (thread_id, id);

CREATE INDEX idx_support_operators_active ON public.support_operators USING btree (active) WHERE (active = true);

CREATE INDEX idx_support_sessions_operator ON public.support_sessions USING btree (operator_id) WHERE ((status)::text = 'assigned'::text);

CREATE INDEX idx_support_sessions_optopic ON public.support_sessions USING btree (operator_topic_id) WHERE (operator_topic_id IS NOT NULL);

CREATE INDEX idx_support_sessions_status ON public.support_sessions USING btree (status);

CREATE INDEX idx_support_sessions_thread ON public.support_sessions USING btree (thread_id, id);

CREATE INDEX idx_support_threads_forum ON public.support_threads USING btree (forum_chat_id, forum_thread_id);

CREATE INDEX idx_tariff_access_plan ON public.tariff_access USING btree (plan_id);

CREATE INDEX idx_tariff_access_user ON public.tariff_access USING btree (user_id);

CREATE INDEX idx_traffic_device_time ON public.device_traffic_snapshots USING btree (device_id, captured_at DESC);

CREATE INDEX idx_traffic_server_time ON public.device_traffic_snapshots USING btree (server_id, captured_at DESC);

CREATE INDEX idx_traffic_user_time ON public.device_traffic_snapshots USING btree (user_id, captured_at DESC);

CREATE INDEX idx_transaction_items_txn ON public.transaction_items USING btree (transaction_id);

CREATE INDEX idx_transactions_income_user_date ON public.transactions USING btree (user_id, ((created_at)::date)) WHERE ((type)::text = 'income'::text);

CREATE INDEX idx_transactions_type_created ON public.transactions USING btree (type, created_at);

CREATE INDEX idx_transactions_user_amount ON public.transactions USING btree (user_id, amount_num) WHERE (amount_num IS NOT NULL);

CREATE INDEX idx_transactions_user_created ON public.transactions USING btree (user_id, created_at DESC);

CREATE INDEX idx_transactions_user_id ON public.transactions USING btree (user_id);

CREATE INDEX idx_transactions_user_type_created ON public.transactions USING btree (user_id, type, created_at DESC);

CREATE UNIQUE INDEX idx_user_topup_stats_user_id ON public.user_topup_stats USING btree (user_id);

CREATE UNIQUE INDEX idx_user_traffic_total_user_id ON public.user_traffic_total USING btree (user_id);

CREATE INDEX idx_users_canonical_email ON public.users USING btree (canonical_email);

CREATE INDEX idx_users_is_deleted ON public.users USING btree (is_deleted) WHERE (is_deleted = false);

CREATE INDEX idx_users_is_inactive ON public.users USING btree (is_inactive) WHERE (is_inactive = true);

CREATE INDEX idx_users_login ON public.users USING btree (login) WHERE (login IS NOT NULL);

CREATE INDEX idx_users_magic_token ON public.users USING btree (magic_token);

CREATE INDEX idx_xray_pending_ready ON public.xray_pending_ops USING btree (scheduled_at) WHERE (dead = false);

CREATE UNIQUE INDEX uq_support_threads_open_tg ON public.support_threads USING btree (tg_user_id) WHERE (((status)::text = 'open'::text) AND (tg_user_id IS NOT NULL));

CREATE UNIQUE INDEX uq_support_threads_open_user ON public.support_threads USING btree (user_id) WHERE (((status)::text = 'open'::text) AND (user_id IS NOT NULL));

CREATE UNIQUE INDEX uq_support_threads_open_web ON public.support_threads USING btree (web_session) WHERE (((status)::text = 'open'::text) AND (web_session IS NOT NULL));

CREATE TRIGGER devices_after_delete_history AFTER DELETE ON public.devices FOR EACH ROW EXECUTE FUNCTION public.fn_devices_history_log();

ALTER TABLE ONLY public.cdn_front_plans
    ADD CONSTRAINT cdn_front_plans_front_id_fkey FOREIGN KEY (front_id) REFERENCES public.cdn_fronts(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.cdn_front_plans
    ADD CONSTRAINT cdn_front_plans_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.cdn_fronts
    ADD CONSTRAINT cdn_fronts_origin_server_id_fkey FOREIGN KEY (origin_server_id) REFERENCES public.servers(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.device_hwid_blocks
    ADD CONSTRAINT device_hwid_blocks_device_id_fkey FOREIGN KEY (device_id) REFERENCES public.devices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.device_hwids
    ADD CONSTRAINT device_hwids_device_id_fkey FOREIGN KEY (device_id) REFERENCES public.devices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.device_traffic_snapshots
    ADD CONSTRAINT device_traffic_snapshots_device_id_fkey FOREIGN KEY (device_id) REFERENCES public.devices(id) ON UPDATE CASCADE ON DELETE CASCADE;

ALTER TABLE ONLY public.device_traffic_snapshots
    ADD CONSTRAINT device_traffic_snapshots_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.device_traffic_snapshots
    ADD CONSTRAINT device_traffic_snapshots_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_bonus_convert_plan_id_fkey FOREIGN KEY (bonus_convert_plan_id) REFERENCES public.plans(id);

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_cdn_front_id_fkey FOREIGN KEY (cdn_front_id) REFERENCES public.cdn_fronts(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id);

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_sub_edge_domain_id_fkey FOREIGN KEY (sub_edge_domain_id) REFERENCES public.edge_domains(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_sub_front_id_fkey FOREIGN KEY (sub_front_id) REFERENCES public.cdn_fronts(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.devices
    ADD CONSTRAINT devices_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.domain_pool
    ADD CONSTRAINT domain_pool_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.edge_domain_plans
    ADD CONSTRAINT edge_domain_plans_domain_id_fkey FOREIGN KEY (domain_id) REFERENCES public.edge_domains(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.edge_domain_plans
    ADD CONSTRAINT edge_domain_plans_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.edge_domain_targets
    ADD CONSTRAINT edge_domain_targets_domain_id_fkey FOREIGN KEY (domain_id) REFERENCES public.edge_domains(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.edge_domain_targets
    ADD CONSTRAINT edge_domain_targets_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.identity_history
    ADD CONSTRAINT identity_history_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.inbound_host_overrides
    ADD CONSTRAINT inbound_host_overrides_domain_id_fkey FOREIGN KEY (domain_id) REFERENCES public.domain_pool(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.inbound_host_overrides
    ADD CONSTRAINT inbound_host_overrides_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notification_log
    ADD CONSTRAINT notification_log_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notification_views
    ADD CONSTRAINT notification_views_notification_id_fkey FOREIGN KEY (notification_id) REFERENCES public.notifications(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notification_views
    ADD CONSTRAINT notification_views_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.notifications
    ADD CONSTRAINT notifications_target_user_id_fkey FOREIGN KEY (target_user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.partner_earnings
    ADD CONSTRAINT partner_earnings_partner_id_fkey FOREIGN KEY (partner_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.partner_earnings
    ADD CONSTRAINT partner_earnings_referral_id_fkey FOREIGN KEY (referral_id) REFERENCES public.users(user_id) ON DELETE SET NULL;

ALTER TABLE ONLY public.partner_withdrawals
    ADD CONSTRAINT partner_withdrawals_partner_id_fkey FOREIGN KEY (partner_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.payments
    ADD CONSTRAINT payments_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_pools
    ADD CONSTRAINT plan_pools_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_pools
    ADD CONSTRAINT plan_pools_pool_id_fkey FOREIGN KEY (pool_id) REFERENCES public.server_pools(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_servers
    ADD CONSTRAINT plan_servers_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plan_servers
    ADD CONSTRAINT plan_servers_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.plans
    ADD CONSTRAINT plans_bonus_convert_to_plan_id_fkey FOREIGN KEY (bonus_convert_to_plan_id) REFERENCES public.plans(id);

ALTER TABLE ONLY public.pool_connections
    ADD CONSTRAINT pool_connections_pool_id_fkey FOREIGN KEY (pool_id) REFERENCES public.server_pools(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pool_connections
    ADD CONSTRAINT pool_connections_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pool_servers
    ADD CONSTRAINT pool_servers_pool_id_fkey FOREIGN KEY (pool_id) REFERENCES public.server_pools(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pool_servers
    ADD CONSTRAINT pool_servers_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.promo_codes
    ADD CONSTRAINT promo_codes_grant_plan_id_fkey FOREIGN KEY (grant_plan_id) REFERENCES public.plans(id);

ALTER TABLE ONLY public.tariff_access
    ADD CONSTRAINT tariff_access_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.tariff_access
    ADD CONSTRAINT tariff_access_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.transaction_items
    ADD CONSTRAINT transaction_items_transaction_id_fkey FOREIGN KEY (transaction_id) REFERENCES public.transactions(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.transactions
    ADD CONSTRAINT transactions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.user_allowed_plans
    ADD CONSTRAINT user_allowed_plans_plan_id_fkey FOREIGN KEY (plan_id) REFERENCES public.plans(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.user_allowed_plans
    ADD CONSTRAINT user_allowed_plans_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.user_promo_activations
    ADD CONSTRAINT user_promo_activations_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(user_id) ON DELETE CASCADE;

ALTER TABLE ONLY public.xray_pending_ops
    ADD CONSTRAINT xray_pending_ops_server_id_fkey FOREIGN KEY (server_id) REFERENCES public.servers(id) ON DELETE CASCADE;
