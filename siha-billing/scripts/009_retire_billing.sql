-- Preserve baseline records for the owner, but retire the old billing model.
-- No data is rewritten. An unexpected nonzero wallet aborts the migration.
ALTER TABLE public.users ADD CONSTRAINT imperia_no_wallet
    CHECK (balance_main = 0 AND balance_bonus = 0);

REVOKE ALL PRIVILEGES ON TABLE
    public.plans, public.plan_servers, public.plan_pools, public.user_allowed_plans,
    public.tariff_access, public.cdn_front_plans, public.edge_domain_plans,
    public.devices, public.devices_history, public.device_hwids, public.device_hwid_blocks,
    public.device_ip_log, public.device_traffic_snapshots, public.hwid_blacklist,
    public.user_topup_stats, public.user_traffic_total, public.payments, public.transactions,
    public.transaction_items, public.partner_earnings, public.partner_withdrawals,
    public.chargeback_reviews, public.promo_codes, public.user_promo_activations,
    public.xray_pending_ops, public.sub_settings, public.subscription_telemetry
FROM imperia_app;
