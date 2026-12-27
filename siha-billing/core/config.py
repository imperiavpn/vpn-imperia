"""VPN Imperia. Only isolated local profiles can be loaded."""
import os
import secrets
from pathlib import Path

from core import imperia, offline

offline.install()
imperia.validate_local_files()
from core import business_settings as _bs

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
PROFILE = imperia.PROFILE
SERVICE_NAME = imperia.SERVICE
PROCESS = os.environ.get("IMPERIA_PROCESS", "web")
if PROCESS not in {"web", "worker", "admin", "simulate", "migrate", "check-pg", "check-redis"}:
    raise ValueError("Unknown VPN Imperia process")
_PROCESS_KEYS = {
    "web": {"DB_PASS", "SESSION_SECRET", "REDIS_PASSWORD"},
    "admin": {"DB_PASS", "ADMIN_SECRET", "ADMIN_PASSWORD", "REDIS_PASSWORD"},
    "worker": {"DB_PASS", "REDIS_PASSWORD"},
    "check-pg": {"DB_PASS"},
    "check-redis": {"REDIS_PASSWORD"},
    "migrate": set(),
    "simulate": set(),
}


# Unprefixed environment variables, systemd credentials and dotenv are
# deliberately ignored. No credentials from unrelated processes are imported.
def _env(name: str, default: str | None = None) -> str | None:
    if name in imperia.DISABLED:
        return "false"
    return imperia.ENDPOINTS.get(name, default)


def _secret(name: str, default: str | None = None) -> str | None:
    if name in {"DB_PASS", "SESSION_SECRET", "ADMIN_SECRET", "ADMIN_PASSWORD", "REDIS_PASSWORD"}:
        # Unused imports (e.g. serializers) receive disposable process-local values.
        if name in _PROCESS_KEYS[PROCESS] and not offline.is_unit_test():
            value = imperia.secret(name)
            if value is None and (imperia.HOME / "secrets").exists():
                raise RuntimeError(f"Missing VPN Imperia local secret {name}")
            return value or secrets.token_hex(32)
        return secrets.token_hex(32)
    return default


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as e:
        raise OSError(f"{name} должен быть числом, получено: {raw!r}") from e


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as e:
        raise OSError(f"{name} должен быть числом, получено: {raw!r}") from e


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "y")


# ──────────── Логирование ────────────
LOG_LEVEL = (_env("LOG_LEVEL", "INFO") or "INFO").upper()
import logging as _logging  # noqa: E402
_logging.getLogger("httpx").setLevel(_logging.WARNING)
_logging.getLogger("httpcore").setLevel(_logging.WARNING)

MAIN_DOMAIN = _env("MAIN_DOMAIN", "")
ADMIN_PASSWORD = _secret("ADMIN_PASSWORD")
ADMIN_PASSWORD_HASH = _secret("ADMIN_PASSWORD_HASH")
ADMIN_SECRET = _secret("ADMIN_SECRET")
ADMIN_EMAIL = _env("ADMIN_EMAIL")
ADMIN_UNLOCK_ENABLED = _env_bool("ADMIN_UNLOCK_ENABLED", False)
ADMIN_ROLLBACK_ENABLED = _env_bool("ADMIN_ROLLBACK_ENABLED", False)
PANEL_PROXY_ENABLED = _env_bool("PANEL_PROXY_ENABLED", False)
SUB_BG_REBUILD_ENABLED = _env_bool("SUB_BG_REBUILD_ENABLED", True)
PARTNER_CONVERT_ENABLED = _env_bool("PARTNER_CONVERT_ENABLED", False)
RAPIRA_RATE_URL = _env("RAPIRA_RATE_URL", "")
BOT_TOKEN = _secret("BOT_TOKEN")
BOT_USERNAME = _env("BOT_USERNAME", "test_my_vpnbot")
PROXY_URL = _env("PROXY_URL") or None
PROXY_TELEGRAM_API = _env_bool("PROXY_TELEGRAM_API", True)
SUPPORT_BOT_TOKEN = _secret("SUPPORT_BOT_TOKEN")
SUPPORT_BOT_USERNAME = _env("SUPPORT_BOT_USERNAME", "test_my_supportbot")
SUPPORT_FORUM_CHAT_ID = _env_int("SUPPORT_FORUM_CHAT_ID", 0)
SUPPORT_TG_ENABLED = _env_bool("SUPPORT_TG_ENABLED", False)
SUPPORT_MSG_MAX_LEN = _env_int("SUPPORT_MSG_MAX_LEN", 4000)
SUPPORT_WEB_ENABLED = _env_bool("SUPPORT_WEB_ENABLED", False)
SUPPORT_SSE_MAX_PER_IP = _env_int("SUPPORT_SSE_MAX_PER_IP", 3)
SUPPORT_SSE_IDLE_SEC = _env_int("SUPPORT_SSE_IDLE_SEC", 300)
SUPPORT_SSE_HEARTBEAT_SEC = _env_int("SUPPORT_SSE_HEARTBEAT_SEC", 20)
SUPPORT_WEB_HISTORY_LIMIT = _env_int("SUPPORT_WEB_HISTORY_LIMIT", 50)
DB_USER = imperia.APP_ROLE
DB_PASS = _secret("DB_PASS")
DB_NAME = imperia.DATABASE
DB_HOST = imperia.HOST
DB_PORT = imperia.PG_PORT
DB_POOL_MIN = _env_int("DB_POOL_MIN", 2)
DB_POOL_MAX = _env_int("DB_POOL_MAX", 10)
REDIS_HOST = imperia.HOST
REDIS_PORT = imperia.REDIS_PORT
REDIS_PASSWORD = _secret("REDIS_PASSWORD")
REDIS_DB_ARQ = _env_int("REDIS_DB_ARQ", 0)
REDIS_DB_RATELIMIT = _env_int("REDIS_DB_RATELIMIT", 1)
REDIS_DB_SESSIONS = _env_int("REDIS_DB_SESSIONS", 2)
REDIS_DB_SUB_CACHE = _env_int("REDIS_DB_SUB_CACHE", 3)
REDIS_DB_BOT_FSM = _env_int("REDIS_DB_BOT_FSM", 4)
WEB_HOST = imperia.HOST
WEB_PORT = imperia.WEB_PORT
GEO_MIRROR_BASE = _env(
    "GEO_MIRROR_BASE",
    "",
)
GEO_FETCH_PROXY = _env("GEO_FETCH_PROXY") or PROXY_URL
NOTIFY_TG_RETRY_ATTEMPTS = _env_int("NOTIFY_TG_RETRY_ATTEMPTS", 3)
NOTIFY_TG_RETRY_BACKOFF_MS = _env_int("NOTIFY_TG_RETRY_BACKOFF_MS", 800)
NOTIFY_INAPP_TTL_DAYS = _env_int("NOTIFY_INAPP_TTL_DAYS", 14)
ADMIN_IMPERSONATE_FRAME_ORIGIN = _env("ADMIN_IMPERSONATE_FRAME_ORIGIN", "")
PAYMENT_RECONCILE_ENABLED = _env_bool("PAYMENT_RECONCILE_ENABLED", False)
ALERTS_CHAT_ID = _env_int("ALERTS_CHAT_ID", 0)
SUB_JSON_DECOY_URI = ""
SMTP_HOST = _env("SMTP_HOST")
SMTP_PORT = _env_int("SMTP_PORT", 465)
SMTP_USER = _env("SMTP_USER")
SMTP_PASS = _secret("SMTP_PASS")
SMTP_FROM = _env("SMTP_FROM") or SMTP_USER  # «От кого» — обычно совпадает с SMTP_USER
SMTP_USE_TLS = (_env("SMTP_USE_TLS", "true") or "true").lower() not in ("0", "false", "no")
SMTP_USE_STARTTLS = (_env("SMTP_USE_STARTTLS", "false") or "false").lower() not in ("0", "false", "no")
RESEND_API_KEY = _secret("RESEND_API_KEY")
UNISENDER_API_KEY = _secret("UNISENDER_API_KEY")
UNISENDER_FROM_NAME = _env("UNISENDER_FROM_NAME") or SERVICE_NAME
SMTP_FROM_NAME = _env("SMTP_FROM_NAME", SERVICE_NAME)
SESSION_SECRET = _secret("SESSION_SECRET")
SESSION_COOKIE_NAME = _env("SESSION_COOKIE_NAME", "imperia_session")
TURNSTILE_SITE_KEY = _env("TURNSTILE_SITE_KEY")
TURNSTILE_SECRET_KEY = _secret("TURNSTILE_SECRET_KEY")
CF_API_TOKEN = _secret("CF_API_TOKEN")
SERVERS: list[dict] = []  # Only the local DB can supply server records.
REAL_IP_TRUSTED_HOPS = _env_int("REAL_IP_TRUSTED_HOPS", 1)
PUBSUB_SOCKET_TIMEOUT_SEC = _env_int("PUBSUB_SOCKET_TIMEOUT_SEC", 15)
PUBSUB_CONNECT_TIMEOUT_SEC = _env_int("PUBSUB_CONNECT_TIMEOUT_SEC", 5)
PUBSUB_POLL_TIMEOUT_SEC = _env_int("PUBSUB_POLL_TIMEOUT_SEC", 1)
PUBSUB_MAX_CONN_AGE_SEC = _env_int("PUBSUB_MAX_CONN_AGE_SEC", 300)
METRICS_CACHE_TTL_SEC = _env_int("METRICS_CACHE_TTL_SEC", 5)
METRICS_ALLOW_IPS = [
    ip.strip() for ip in (_env("METRICS_ALLOW_IPS", "") or "").split(",") if ip.strip()
]


def _hot_cabinet_base_url() -> str:
    return (
        _bs.get_str("CABINET_BASE_URL")
        or _env("CABINET_BASE_URL")
        or f"http://127.0.0.1:{WEB_PORT}"
    ).rstrip("/")


def _hot_sub_exempt_ips() -> set[str]:
    return set()


_HOT_KEYS = {
    "SUB_LIFELINE_ENABLED": lambda: _bs.get_bool("SUB_LIFELINE_ENABLED", _env_bool("SUB_LIFELINE_ENABLED", False)),
    "NODE_DEPLOY_BASE_URL": lambda: _bs.get_str("NODE_DEPLOY_BASE_URL", _env("NODE_DEPLOY_BASE_URL", "")),
    "NODE_BEK_DEPLOY_BASE_URL": lambda: _bs.get_str("NODE_BEK_DEPLOY_BASE_URL", _env("NODE_BEK_DEPLOY_BASE_URL", "")),
    "APPAZ_NOTIFY_RELAY_ENABLED": lambda: _bs.get_bool("APPAZ_NOTIFY_RELAY_ENABLED", _env_bool("APPAZ_NOTIFY_RELAY_ENABLED", False)),
    "NODE_SSH_ENABLED": lambda: _bs.get_bool("NODE_SSH_ENABLED", _env_bool("NODE_SSH_ENABLED", False)),
    "EGRESS_VIA_EXIT_ENABLED": lambda: _bs.get_bool("EGRESS_VIA_EXIT_ENABLED", _env_bool("EGRESS_VIA_EXIT_ENABLED", False)),
    "DEVICE_OS_PICKER_ENABLED": lambda: _bs.get_bool("DEVICE_OS_PICKER_ENABLED", _env_bool("DEVICE_OS_PICKER_ENABLED", True)),
    "SUB_HOST_CDN_ENABLED": lambda: _bs.get_bool("SUB_HOST_CDN_ENABLED", _env_bool("SUB_HOST_CDN_ENABLED", False)),
    "CABINET_BASE_URL": _hot_cabinet_base_url,
    "FALLBACK_CABINET_URL": lambda: imperia.ENDPOINTS["FALLBACK_CABINET_URL"],
    "CHANNEL_URL": lambda: imperia.ENDPOINTS["CHANNEL_URL"],
    "SUPPORT_URL": lambda: imperia.ENDPOINTS["SUPPORT_URL"],
    "SUPPORT_EMAIL": lambda: imperia.ENDPOINTS["SUPPORT_EMAIL"],
    "SUPPORT_WEB_NUDGE_TEXT": lambda: _bs.get_str("SUPPORT_WEB_NUDGE_TEXT", _env("SUPPORT_WEB_NUDGE_TEXT", "Есть вопрос? Напишите нам 👋")),
    "SUPPORT_TG_WEB_REPLY_PREFIX": lambda: _bs.get_str("SUPPORT_TG_WEB_REPLY_PREFIX", _env("SUPPORT_TG_WEB_REPLY_PREFIX", "💬 Ответ на ваше сообщение с сайта:")),
    "SUPPORT_ARCHIVE_TTL_DAYS": lambda: _bs.get_int("SUPPORT_ARCHIVE_TTL_DAYS", _env_int("SUPPORT_ARCHIVE_TTL_DAYS", 0)),
    "SUPPORT_OPERATORS_ENABLED": lambda: _bs.get_bool("SUPPORT_OPERATORS_ENABLED", _env_bool("SUPPORT_OPERATORS_ENABLED", False)),
    "SUPPORT_OPERATOR_MAX_SLOTS": lambda: _bs.get_int("SUPPORT_OPERATOR_MAX_SLOTS", _env_int("SUPPORT_OPERATOR_MAX_SLOTS", 5)),
    "SUPPORT_SESSION_IDLE_HOURS": lambda: _bs.get_int("SUPPORT_SESSION_IDLE_HOURS", _env_int("SUPPORT_SESSION_IDLE_HOURS", 12)),
    "SUPPORT_SESSION_GAP_HOURS": lambda: _bs.get_int("SUPPORT_SESSION_GAP_HOURS", _env_int("SUPPORT_SESSION_GAP_HOURS", 12)),
    "SUPPORT_DISPATCH_FIRST_K": lambda: _bs.get_int("SUPPORT_DISPATCH_FIRST_K", _env_int("SUPPORT_DISPATCH_FIRST_K", 1)),
    "SUPPORT_DISPATCH_ESCALATE_MIN": lambda: _bs.get_int("SUPPORT_DISPATCH_ESCALATE_MIN", _env_int("SUPPORT_DISPATCH_ESCALATE_MIN", 3)),
    "SUPPORT_SWEEP_INTERVAL_SEC": lambda: _bs.get_int("SUPPORT_SWEEP_INTERVAL_SEC", _env_int("SUPPORT_SWEEP_INTERVAL_SEC", 480)),
    "SUPPORT_REPLY_NUDGE_ENABLED": lambda: _bs.get_bool("SUPPORT_REPLY_NUDGE_ENABLED", _env_bool("SUPPORT_REPLY_NUDGE_ENABLED", True)),
    "SUPPORT_WEB_UPLOAD_ENABLED": lambda: _bs.get_bool("SUPPORT_WEB_UPLOAD_ENABLED", _env_bool("SUPPORT_WEB_UPLOAD_ENABLED", True)),
    "SUPPORT_UPLOAD_MAX_IMAGE_MB": lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_IMAGE_MB", _env_int("SUPPORT_UPLOAD_MAX_IMAGE_MB", 5)),
    "SUPPORT_UPLOAD_MAX_FILE_MB": lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_FILE_MB", _env_int("SUPPORT_UPLOAD_MAX_FILE_MB", 5)),
    "SUPPORT_UPLOAD_MAX_VIDEO_MB": lambda: _bs.get_int("SUPPORT_UPLOAD_MAX_VIDEO_MB", _env_int("SUPPORT_UPLOAD_MAX_VIDEO_MB", 20)),
    "BOT_URL": lambda: imperia.ENDPOINTS["BOT_URL"],
    "SUB_WEB_PAGE_URL": lambda: imperia.ENDPOINTS["SUB_WEB_PAGE_URL"],
    "PLATEGA_BASE_URL": lambda: imperia.ENDPOINTS["PLATEGA_BASE_URL"],
    "LAVA_BASE_URL": lambda: imperia.ENDPOINTS["LAVA_BASE_URL"],
    "PAYMENT_WEBHOOK_BASE_URL": lambda: (_bs.get_str("PAYMENT_WEBHOOK_BASE_URL", _env("PAYMENT_WEBHOOK_BASE_URL", "")) or "").rstrip("/"),
    "PAYMENT_PROXY_FALLBACK_ENABLED": lambda: _bs.get_bool("PAYMENT_PROXY_FALLBACK_ENABLED", _env_bool("PAYMENT_PROXY_FALLBACK_ENABLED", True)),
    "PROXY_POOL_ENABLED": lambda: _bs.get_bool("PROXY_POOL_ENABLED", _env_bool("PROXY_POOL_ENABLED", False)),
    "PROXY_POOL_PROBE_URL": lambda: imperia.ENDPOINTS["PROXY_POOL_PROBE_URL"],
    "PANEL_DEGRADED_ALERT_ENABLED": lambda: _bs.get_bool("PANEL_DEGRADED_ALERT_ENABLED", _env_bool("PANEL_DEGRADED_ALERT_ENABLED", True)),
    "RECONCILE_ENABLE_SYNC": lambda: _bs.get_bool("RECONCILE_ENABLE_SYNC", _env_bool("RECONCILE_ENABLE_SYNC", True)),
    "NODE_NIGHTLY_RESTART_ENABLED": lambda: _bs.get_bool("NODE_NIGHTLY_RESTART_ENABLED", _env_bool("NODE_NIGHTLY_RESTART_ENABLED", False)),
    "BYPASS_ROUTING_REF": lambda: (_bs.get_str("BYPASS_ROUTING_REF", _env("BYPASS_ROUTING_REF", "")) or "").strip(),
    "SUB_JSON_DECOY_REALITY": lambda: _bs.get_bool("SUB_JSON_DECOY_REALITY", _env_bool("SUB_JSON_DECOY_REALITY", False)),
    "SUB_CONTAINER_OVERRIDE_ENABLED": lambda: _bs.get_bool("SUB_CONTAINER_OVERRIDE_ENABLED", _env_bool("SUB_CONTAINER_OVERRIDE_ENABLED", False)),
    "APPAZ_PUBLISH_BASE_URL": lambda: imperia.ENDPOINTS["APPAZ_PUBLISH_BASE_URL"],
    "EDGE_MASTER_ADDR": lambda: _bs.get_str("EDGE_MASTER_ADDR", _env("EDGE_MASTER_ADDR", "")),
    "SUB_DESKTOP_RU_DIRECT": lambda: _bs.get_bool("SUB_DESKTOP_RU_DIRECT", _env_bool("SUB_DESKTOP_RU_DIRECT", True)),
    "UNIT_FAIL_ALERT_ENABLED": lambda: _bs.get_bool("UNIT_FAIL_ALERT_ENABLED", _env_bool("UNIT_FAIL_ALERT_ENABLED", True)),
    "SUB_JSON_PING_URL": lambda: imperia.ENDPOINTS["SUB_JSON_PING_URL"],
    "SESSION_TTL_DAYS": lambda: _bs.get_int("SESSION_TTL_DAYS", _env_int("SESSION_TTL_DAYS", 30)),
    "EMAIL_CODE_RATE_LIMIT": lambda: _bs.get_int("EMAIL_CODE_RATE_LIMIT", _env_int("EMAIL_CODE_RATE_LIMIT", 5)),
    "ENABLE_PROMO_EMAILS": lambda: _bs.get_bool("ENABLE_PROMO_EMAILS", _env_bool("ENABLE_PROMO_EMAILS", False)),
    "SUB_EXEMPT_IPS": _hot_sub_exempt_ips,
}


def __getattr__(name: str):
    """PEP 562: динамический lookup для бизнес-переменных.
    Вызывается только если имя не найдено в module dict."""
    if name in imperia.DISABLED:
        return False
    getter = _HOT_KEYS.get(name)
    if getter is None:
        raise AttributeError(f"module 'core.config' has no attribute {name!r}")
    return getter()
