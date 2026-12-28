"""Shared admin authentication and HTML templates."""
import hashlib
import hmac
import logging
from pathlib import Path
import secrets
import time

from fastapi import Request
from fastapi.responses import JSONResponse

from core import config, mail, security_utils, utils
from core.admin_access import Principal


log = logging.getLogger("admin")


# Sprint 2.C.1: ADMIN_PASSWORD plaintext больше не дёргается напрямую —
# проверки через bcrypt-хеш _admin_pwd_hash ниже.
# ADMIN_SECRET валидируется на старте в config.py — здесь он гарантированно
# задан и достаточной длины. Никаких fallback'ов на BOT_TOKEN: компрометация
# одного секрета не должна валить аутентификацию админки.
_SECRET = config.ADMIN_SECRET.encode()
# The restricted admin runs a single worker. Revoke on logout and on service restart.
OWNER_TTL = 8 * 3600
_owner_sessions: dict[bytes, tuple[str, float]] = {}
COOKIE_NAME = "imperia_admin"
PENDING_COOKIE_NAME = "siha_admin_pending_2fa"

# Sprint 2.C.1: bcrypt-хеш ADMIN_PASSWORD. Приоритет:
#   1) ADMIN_PASSWORD_HASH в .env (рекомендуется — plaintext не хранится в .env)
#   2) ADMIN_PASSWORD в .env (legacy) → хешируем in-memory при загрузке модуля.
# При логине сравниваем через bcrypt.checkpw (constant-time).
if config.ADMIN_PASSWORD_HASH and security_utils.is_bcrypt_hash(config.ADMIN_PASSWORD_HASH):
    _admin_pwd_hash = config.ADMIN_PASSWORD_HASH.encode("utf-8")
elif config.ADMIN_PASSWORD:
    _admin_pwd_hash = security_utils.admin_password_to_hash(config.ADMIN_PASSWORD)
    log.info("Using local VPN Imperia administrator credentials")
else:
    _admin_pwd_hash = b""

# Sprint 2.C.3: Origin-check для state-changing POST'ов реализован
# middleware'ом в admin_app.py (admin_csrf_middleware) — покрывает все
# /admin/api/* endpoints без правки каждого handler'а.

# Sprint 1.D.4: in-memory store для email-2FA кодов. sihaadmin = single
# worker, поэтому модульный dict безопасен. При рестарте процесса коды
# теряются — для 5-мин TTL это норма (юзер запросит новый).
#
# nonce → {code_hash, ip, expires_at, attempts}
_pending_codes: dict[str, dict] = {}

# Максимум попыток ввода кода. После — код инвалидируется, нужен новый login.
ADMIN_2FA_MAX_ATTEMPTS = 5
ADMIN_2FA_TTL_SECONDS = 300   # 5 минут


# Sprint 2.B: _real_ip → utils.real_ip (общий хелпер).
_real_ip = utils.real_ip


def _owner_key(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def _session_token(ip: str) -> str:
    now = time.monotonic()
    for key, (_, deadline) in list(_owner_sessions.items()):
        if deadline <= now:
            del _owner_sessions[key]
    if len(_owner_sessions) >= 64:
        del _owner_sessions[next(iter(_owner_sessions))]
    token = secrets.token_urlsafe(32)
    _owner_sessions[_owner_key(token)] = (ip, now + OWNER_TTL)
    return token


def revoke_owner_session(token: str) -> None:
    _owner_sessions.pop(_owner_key(token), None)


def password_session(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token or not _admin_pwd_hash:
        return False
    entry = _owner_sessions.get(_owner_key(token))
    if not entry:
        return False
    ip, deadline = entry
    if deadline <= time.monotonic():
        revoke_owner_session(token)
        return False
    return bool(ip) and ip == _real_ip(request)


def _is_authed(request: Request) -> bool:
    return isinstance(getattr(request.state, "admin", None), Principal)


def verify_admin_password(plaintext: str) -> bool:
    """Constant-time проверка АДМИН-пароля (для чувствительных действий поверх сессии —
    напр. установка/снятие пароля на токен заведения ноды). Пустой/нет хеша → False."""
    if not _admin_pwd_hash or not plaintext:
        return False
    return security_utils.admin_password_check(plaintext, _admin_pwd_hash)


def _admin_tier(request: Request) -> int:
    """Nginx assigns the tier after checking the peer address."""
    raw = (request.headers.get("X-Admin-Tier") or "").strip()
    try:
        return int(raw)
    except ValueError:
        return 0




def _purge_expired_codes() -> None:
    """Чистим истёкшие коды чтобы dict не рос бесконечно. Вызывается
    при каждой попытке логина — амортизированно O(1)."""
    now = time.time()
    expired = [n for n, c in _pending_codes.items() if c["expires_at"] < now]
    for n in expired:
        del _pending_codes[n]


def _hash_code(code: str) -> str:
    """HMAC-SHA256 кода с админ-секретом. Сторим в памяти hash, не plaintext
    (на случай core-dump'а или другого утечки памяти процесса)."""
    return hmac.new(_SECRET, code.encode(), hashlib.sha256).hexdigest()


def _generate_2fa_code() -> str:
    """6-значный код. randbelow + zero-pad — равномерное распределение,
    в отличие от str(randint(100000, 999999)) который теряет ведущие нули."""
    return f"{secrets.randbelow(10 ** 6):06d}"


async def _issue_2fa_challenge(ip: str) -> str:
    """Генерирует код, шлёт email, возвращает nonce для pending-cookie."""
    _purge_expired_codes()
    nonce = secrets.token_urlsafe(32)
    code = _generate_2fa_code()
    _pending_codes[nonce] = {
        "code_hash": _hash_code(code),
        "ip": ip,
        "expires_at": time.time() + ADMIN_2FA_TTL_SECONDS,
        "attempts": 0,
    }
    if not config.ADMIN_EMAIL:
        raise RuntimeError("ADMIN_EMAIL не задан в .env — email-2FA невозможна")
    await mail.send_admin_login_code(config.ADMIN_EMAIL, code, ip)
    return nonce


def _verify_2fa_code(nonce: str, code: str, ip: str) -> tuple[bool, str]:
    """Возвращает (ok, error_message). При неуспешной проверке инкрементит
    attempts; при >=ADMIN_2FA_MAX_ATTEMPTS инвалидирует код (DROP)."""
    _purge_expired_codes()
    entry = _pending_codes.get(nonce)
    if not entry:
        return False, "Код истёк или не найден. Войдите заново."
    # IP должен совпадать с тем что был при генерации (защита от relay-атаки)
    if entry["ip"] != ip:
        return False, "IP изменился. Войдите заново."
    if entry["attempts"] >= ADMIN_2FA_MAX_ATTEMPTS:
        del _pending_codes[nonce]
        return False, "Превышено число попыток. Войдите заново."
    entry["attempts"] += 1
    if not hmac.compare_digest(entry["code_hash"], _hash_code(code)):
        return False, f"Неверный код. Осталось попыток: {ADMIN_2FA_MAX_ATTEMPTS - entry['attempts']}"
    # Успех — одноразовый, удаляем
    del _pending_codes[nonce]
    return True, ""


def _need_login_json():
    return JSONResponse({"status": "error", "msg": "Не авторизован"}, status_code=401)
_FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"

def _load(name: str) -> str:
    return (_FRONTEND_DIR / name).read_text(encoding="utf-8")


def _static_version() -> str:
    """Версия для cache-busting статики дашборда = max(mtime) по js/css.
    Подключения admin_dashboard.{js,css} идут без ?v=, поэтому браузер кеширует
    их надолго и после деплоя показывает старый JS (симптом: клик по новой
    вкладке → пустой экран, т.к. старый switchTab её не знает). Добавляем
    ?v=<mtime> — при любом изменении файла версия меняется и браузер
    перезагружает свежую статику сам, без ручной чистки кеша."""
    static_dir = _FRONTEND_DIR / "static"
    try:
        mtimes = [
            (static_dir / "admin_inventory.js").stat().st_mtime,
            (static_dir / "admin_studio.js").stat().st_mtime,
            (static_dir / "admin_nodes.js").stat().st_mtime,
            (static_dir / "admin_dashboard.js").stat().st_mtime,
            (static_dir / "admin_dashboard.css").stat().st_mtime,
        ]
        return str(int(max(mtimes)))
    except OSError:
        return "1"


def _load_dashboard() -> str:
    """DASHBOARD_HTML с проставленным ?v=<version> на статике (cache-busting)."""
    html = _load("admin_dashboard.html")
    ver = _static_version()
    return (
        html
        .replace('href="/admin/static/admin_dashboard.css"',
                 f'href="/admin/static/admin_dashboard.css?v={ver}"')
        .replace('src="/admin/static/admin_inventory.js"',
                 f'src="/admin/static/admin_inventory.js?v={ver}"')
        .replace('src="/admin/static/admin_studio.js"', f'src="/admin/static/admin_studio.js?v={ver}"')
        .replace('src="/admin/static/admin_nodes.js"',
                 f'src="/admin/static/admin_nodes.js?v={ver}"')
        .replace('src="/admin/static/admin_dashboard.js"',
                 f'src="/admin/static/admin_dashboard.js?v={ver}"')
    )

NO_PASSWORD_HTML = _load("admin_no_password.html")
LOGIN_HTML = _load("admin_login.html")
VERIFY_CODE_HTML = _load("admin_verify_code.html")
DASHBOARD_HTML = _load_dashboard()
