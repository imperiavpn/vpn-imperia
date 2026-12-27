"""Local-only VPN Imperia configuration. No ambient service credentials."""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PROFILE = os.environ.get("IMPERIA_PROFILE", "local")
if PROFILE not in {"local", "test"}:
    raise ValueError("IMPERIA_PROFILE must be local or test")

HOME = ROOT / ".imperia" / PROFILE
HOST = "127.0.0.1"
PG_PORT = 55432 if PROFILE == "local" else 55433
REDIS_PORT = 56379 if PROFILE == "local" else 56380
WEB_PORT = 18000 if PROFILE == "local" else 18010
SITE = f"http://{HOST}:{WEB_PORT}"
DATABASE = "vpn_imperia_" + PROFILE
APP_ROLE = "imperia_app"
OWNER = "imperia_owner"
SERVICE = "VPN Imperia"
# Only the explicitly selected profile changes destinations. No networked profile yet.
ENDPOINTS = {
    "MAIN_DOMAIN": HOST, "CABINET_BASE_URL": SITE,
    "SUB_WEB_PAGE_URL": SITE, "FALLBACK_CABINET_URL": SITE + "/cabinet",
    "SUPPORT_URL": "", "BOT_URL": "", "CHANNEL_URL": "", "SUPPORT_EMAIL": "",
    "SUB_EXEMPT_IPS": "", "LIFELINE_ALLOW_DOMAINS": "",
    "APPAZ_PUBLISH_BASE_URL": "", "NODE_DEPLOY_BASE_URL": "",
    "NODE_BEK_DEPLOY_BASE_URL": "", "EDGE_MASTER_ADDR": "",
    "SUB_JSON_DECOY_URI": "", "PROXY_URL": "", "GEO_MIRROR_BASE": "",
    "GEO_FETCH_PROXY": "", "RAPIRA_RATE_URL": "", "PROXY_POOL_PROBE_URL": "",
    "PLATEGA_BASE_URL": "", "LAVA_BASE_URL": "", "PAYMENT_WEBHOOK_BASE_URL": "",
    "SUB_JSON_PING_URL": "", "HAPP_CRYPTO_API_URL": "",
}
DISABLED = {
    "NODE_SSH_ENABLED", "NODE_NIGHTLY_RESTART_ENABLED", "PANEL_PROXY_ENABLED",
    "APPAZ_NOTIFY_RELAY_ENABLED", "SUB_HOST_CDN_ENABLED", "PROXY_POOL_ENABLED",
    "PROXY_TELEGRAM_API", "PAYMENT_RECONCILE_ENABLED", "PAYMENT_PROXY_FALLBACK_ENABLED",
    "SUB_BG_REBUILD_ENABLED", "UNIT_FAIL_ALERT_ENABLED", "PANEL_DEGRADED_ALERT_ENABLED",
    "ADMIN_ROLLBACK_ENABLED", "ADMIN_UNLOCK_ENABLED", "SUPPORT_TG_ENABLED",
    "SUPPORT_WEB_ENABLED", "PARTNER_CONVERT_ENABLED", "RECONCILE_ENABLE_SYNC",
    "ENABLE_PROMO_EMAILS", "SUB_JSON_DECOY_REALITY", "SUB_LIFELINE_ENABLED",
}
# This is intentionally a small list. Extend it only for non-network product options.
BUSINESS = {
    "PRICE_PER_DEVICE", "MIN_TOPUP_AMOUNT", "BONUS_SUBSCRIBE", "BONUS_SUBSCRIBE_PROMO",
    "PROMO_MODE", "WITHDRAW_COMMISSION_TON", "BONUS_MODE", "SUB_PROFILE_UPDATE_INTERVAL",
    "DEFAULT_DEVICE_IP_LIMIT", "SESSION_TTL_DAYS", "ENTRY_TOKEN_TTL_DAYS",
    "EMAIL_CODE_RATE_LIMIT", "SUB_MAX_UNIQUE_IPS", "SUB_IP_WINDOW_DAYS",
    "SUB_IP_GROUP_PREFIX_V4", "SUB_IP_GROUP_PREFIX_V6", "sub_cache_ttl_sec",
}
# Only local, generated files are eligible sources. A missing credential never
# falls back to inherited env, .env.audit or /run/credentials.
def secret(name: str) -> str | None:
    path = HOME / "secrets" / name
    if not path.exists():
        return None
    if path.resolve() != path:
        raise ValueError("Invalid local credentials path")
    value = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError(f"Invalid generated secret {name}")
    return value


def validate_business(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    for key, value in data.items():
        if key in ENDPOINTS and value == ENDPOINTS[key]:
            continue
        if key in DISABLED and value is False:
            continue
        if key in BUSINESS and not isinstance(value, (dict, list)):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Non-finite number")
            if not isinstance(value, str) or re.fullmatch(r"[\w ,+-]*|\d+\.\d+", value):
                continue
        raise ValueError(f"Setting not allowed in VPN Imperia {PROFILE}: {key}")


def validate_file(name, data):
    if name == "business_settings.json":
        validate_business(data)
        return
    # In the offline profile do not accept arbitrary client routing, callbacks,
    # links, payment methods or node templates through the raw editor.
    if name in {"routing.json", "routing_bypass.json", "container.json",
                "cdn_templates.json", "ru_direct.json", "apps.json",
                "payment_methods.json", "howto.json"}:
        if data != {} and not (name == "payment_methods.json" and data == {"methods": []}):
            raise ValueError(f"{name} is disabled in the offline profile")
    if name == "landing.json" and not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    if name == "landing.json" and re.search(
            r"(?i)://|//|mailto:|t\.me|www\.|[\w-]+\.[a-z]{2,}\b",
            json.dumps(data, ensure_ascii=False)):
        raise ValueError("External links disabled in local landing")

def validate_local_files():
    """Reject inherited networks even when a file bypasses the admin editor."""
    root = ROOT / "siha-billing"
    files = [root / "landing.json"]
    files.extend(root.glob("core/routing*.json"))
    for name in ("apps", "ru_direct", "container", "howto", "cdn_templates", "payment_methods"):
        files.append(root / "core" / (name + ".json"))
    for path in files:
        if path.is_file():
            if path.resolve() != path:
                raise ValueError("External settings path")
            name = "routing.json" if path.name.startswith("routing") else path.name
            validate_file(name, json.loads(path.read_text(encoding="utf-8")))
