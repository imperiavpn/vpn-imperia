"""Общая инфраструктура admin-панели: импорты, module-state, helpers, HTML-шаблоны.

Автоматически сгенерирован scratchpad/split_admin_panel.py из старого
моно-файла api/admin_panel.py при рефакторинге стадии P3 в feature/tech-hygiene.

Sub-модули api/admin/{auth,users,servers,payments,dashboard,content}.py делают
`from api.admin._common import *` — импортируется весь публичный набор
через __all__ (в том числе `_`-приватные имена).
"""
# admin_panel.py — АДМИН-ПАНЕЛЬ (подключается к web.py одной строкой)
#
# Вкладки:
#   • Серверы       — добавить / изменить / вкл-выкл / удалить / тест
#   • Пользователи  — список+баланс, пагинация, сортировки/фильтры, CSV-экспорт,
#                     клик по строке = карточка (устройства + история), смена баланса
#   • Bypass        — список IP/доменов обхода (подставляются в BYPASS-ссылки)
#   • Файлы         — редактирование .env и routing.json (с бэкапом и проверкой)
#   • Журнал ошибок — читается из файла logs/errors.jsonl
#
# Подключение к web.py:
#   from admin_panel import router as admin_router
#   app.include_router(admin_router)
#
# Адрес: https://ТВОЙ_ДОМЕН/admin
# В .env:  ADMIN_PASSWORD=...   (ADMIN_SECRET=... — ключ подписи сессии, необязательно)

import csv
from pathlib import Path
import hashlib
import hmac
import io
import logging
import secrets
import time
from core.utils import msk_char
from decimal import Decimal

from fastapi import Request
from fastapi.responses import JSONResponse

from core import audit_log

from core import auth

from bot import bot_content

from stores import sub_settings

from workers import broadcast

from core import db

from stores import device_service

from stores import domain_store

from stores import inbound_overrides_store

from core import config

from stores import config_files

from core import error_log

from core import mail

from core import metrics

from core import ratelimit

from core import security_utils

from stores import server_store

from stores import sub_cache

from stores import telemetry_store

from scripts import system_control
from stores import users_store

from core import utils

from panel import xray_api

from panel import xray_retry


log = logging.getLogger("admin")


# Sprint 2.C.1: ADMIN_PASSWORD plaintext больше не дёргается напрямую —
# проверки через bcrypt-хеш _admin_pwd_hash ниже.
# ADMIN_SECRET валидируется на старте в config.py — здесь он гарантированно
# задан и достаточной длины. Никаких fallback'ов на BOT_TOKEN: компрометация
# одного секрета не должна валить аутентификацию админки.
_SECRET = config.ADMIN_SECRET.encode()
COOKIE_NAME = "siha_admin"
PENDING_COOKIE_NAME = "siha_admin_pending_2fa"

# Sprint 2.C.1: bcrypt-хеш ADMIN_PASSWORD. Приоритет:
#   1) ADMIN_PASSWORD_HASH в .env (рекомендуется — plaintext не хранится в .env)
#   2) ADMIN_PASSWORD в .env (legacy) → хешируем in-memory при загрузке модуля.
# При логине сравниваем через bcrypt.checkpw (constant-time).
if config.ADMIN_PASSWORD_HASH and security_utils.is_bcrypt_hash(config.ADMIN_PASSWORD_HASH):
    _admin_pwd_hash = config.ADMIN_PASSWORD_HASH.encode("utf-8")
elif config.ADMIN_PASSWORD:
    _admin_pwd_hash = security_utils.admin_password_to_hash(config.ADMIN_PASSWORD)
    log.warning(
        "ADMIN_PASSWORD задан в plaintext. Рекомендую сгенерировать "
        "ADMIN_PASSWORD_HASH в .env: "
        "python -c 'import bcrypt; print(bcrypt.hashpw(b\"YOUR_PWD\", bcrypt.gensalt(12)).decode())'"
    )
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


def _session_token(ip: str) -> str:
    """Токен сессии включает IP клиента — при его смене кука инвалидируется
    и нужен повторный логин. v2 в названии — чтобы старые куки v1
    автоматически перестали работать после обновления."""
    payload = f"siha-admin-session-v2:{ip}".encode()
    return hmac.new(_SECRET, payload, hashlib.sha256).hexdigest()


def _is_authed(request: Request) -> bool:
    # Sprint 2.C.1: проверяем _admin_pwd_hash (заполнен из либо ADMIN_PASSWORD_HASH,
    # либо ADMIN_PASSWORD plaintext). ADMIN_PASSWORD сам по себе может быть пуст
    # если юзер задал только HASH — это нормально.
    if not _admin_pwd_hash:
        return False
    token = request.cookies.get(COOKIE_NAME, "")
    expected = _session_token(_real_ip(request))
    return bool(token) and hmac.compare_digest(token, expected)


def verify_admin_password(plaintext: str) -> bool:
    """Constant-time проверка АДМИН-пароля (для чувствительных действий поверх сессии —
    напр. установка/снятие пароля на токен заведения ноды). Пустой/нет хеша → False."""
    if not _admin_pwd_hash or not plaintext:
        return False
    return security_utils.admin_password_check(plaintext, _admin_pwd_hash)


def _admin_tier(request: Request) -> int:
    """Sprint 1.D.4: tier для IP, выставляется nginx geo-блоком в заголовке X-Admin-Tier.
      2 = full trust (статичные IP из whitelist)  — без email-2FA
      1 = subnet (VAINAHTELECOM подсеть)            — нужен email-код при логине
      0 = deny                                      — не должны сюда долететь (nginx 444)

    Если nginx по какой-то причине не выставил header (прямое подключение к
    :8001 в обход reverse-proxy), считаем deny — fail-safe.
    """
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


# ──────────── ВХОД / ВЫХОД ────────────












# ──────────── СЕРВЕРЫ ────────────












# ──────────── ПОЛЬЗОВАТЕЛИ ────────────


















def _parse_server_ids_list(raw, field: str) -> set[int] | None:
    """8.3.1: JSON-body с force_add_servers / force_remove_servers.
    Правила:
      • None (ключ отсутствует или JSON = null) → None (не override с этой стороны).
      • [] (пустой список) → None (эквивалент: с этой стороны нет изменений;
        см. rebalance_device: override_mode = хотя бы один параметр != None
        и force = set(force or ()); пустой список внутри уже трактуется как ∅).
      • [1, 2, 3] или ['1','2','3'] → {1, 2, 3}.
      • Любой мусор → ValueError с указанием поля.
    Пустой список специально маппится в None, чтобы UI мог слать "force_add=[],
    force_remove=[5]" и это интерпретировалось как override только по remove."""
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"{field}: должен быть массивом server_id (получен {type(raw).__name__})")
    if not raw:
        return None
    out: set[int] = set()
    for x in raw:
        try:
            out.add(int(x))
        except (TypeError, ValueError) as e:
            raise ValueError(f"{field}: '{x}' — не число") from e
    return out






# ── Блок C.1: создание ЭК без email/TG + per-user доступ к тарифам ──

_LOGIN_RE = __import__("re").compile(r"^[A-Za-z0-9_.-]{3,64}$")








# ── Блок C.3: события админ-панели по периоду ──

_EVENT_TYPES = ("topup", "refund", "registration", "device_add", "device_del")
_DISPLAY_NAME_SQL = (
    # REG-040: приоритет email — если он есть, показываем email вместо
    # username. Раньше старое TG-имя «залипало» после смены email
    # (например юзер «Martanho92» переехал на новый email-аккаунт,
    # username не обновлялся, юзер видел чужое имя в админке).
    "COALESCE(NULLIF(u.email, ''), NULLIF(u.login, ''), "
    "NULLIF(u.username, ''), '#' || u.user_short) AS display_name"
)
_USER_LIKE_COND = (
    "(CAST(u.user_id AS TEXT) ILIKE {p} OR COALESCE(u.username, '') ILIKE {p} "
    "OR COALESCE(u.email, '') ILIKE {p} OR COALESCE(u.login, '') ILIKE {p})"
)




# ── Блок C.4: Dashboard с KPI ──







from stores import payments



# ──────────── ТРАФИК (эпик G) ────────────
from datetime import datetime as _datetime, timedelta as _timedelta


def _parse_period(period: str, custom_from: str = "", custom_to: str = "") -> tuple:
    """day|week|month|year|custom → (since, until). Naive UTC."""
    now = _datetime.utcnow()
    if period == "day":
        since = now - _timedelta(days=1)
    elif period == "week":
        since = now - _timedelta(days=7)
    elif period == "month":
        since = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "year":
        since = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == "custom":
        try:
            since = _datetime.fromisoformat(custom_from)
        except (TypeError, ValueError):
            since = now - _timedelta(days=7)
        try:
            until = _datetime.fromisoformat(custom_to)
            return since, until
        except (TypeError, ValueError):
            pass
    else:
        since = now - _timedelta(days=7)
    return since, now




# ──────────── ПЛАТЕЖИ (эпик E) ────────────
async def _classify_refund_risk(conn, user_id: int, amount: float,
                                 balance_main: float) -> tuple[str, str]:
    """П.9 (roadmap): классификация risk-уровня refund-запроса.

      red    — amount >= balance_main (полный или близкий к полному вывод,
               риск chargeback / вывода вместе с бонусами).
      green  — amount точно совпадает с суммой одного из последних 10
               confirmed платежей (exact) или c cumulative-суммой первых N
               (greedy) — нормальный сценарий «верните последнее пополнение».
      yellow — иначе: balance хватает, но сумма не матчится с пополнениями.
               Требует внимания админа (может быть частичный возврат).

    Возвращает (color, reason_short) — reason показывается в UI как подсказка.
    """
    EPS = 0.01
    if amount >= balance_main - EPS:
        return ("red",
                f"Полный вывод ({amount:.2f}₽ ≥ баланс {balance_main:.2f}₽)")
    # Последние 10 confirmed платежей юзера, свежие первыми.
    payments_rows = await conn.fetch(
        f"""SELECT amount::float8 AS amt,
                  {msk_char('completed_at', 'DD.MM.YYYY')} AS day
             FROM payments
            WHERE user_id = $1 AND status = 'confirmed'
            ORDER BY completed_at DESC NULLS LAST
            LIMIT 10""",
        int(user_id),
    )
    # Exact match с одним из последних платежей.
    for p in payments_rows:
        if abs(float(p["amt"]) - amount) < EPS:
            return ("green",
                    f"Совпадает с пополнением {float(p['amt']):.2f}₽ от {p['day']}")
    # Greedy: суммируем последние N платежей (в порядке DESC), ищем точное
    # совпадение. Покрывает «вернуть последние два пополнения».
    cumulative = 0.0
    for i, p in enumerate(payments_rows, 1):
        cumulative += float(p["amt"])
        if abs(cumulative - amount) < EPS:
            return ("green",
                    f"Совпадает с суммой {i} последних пополнений")
        if cumulative > amount + EPS:
            break
    return ("yellow",
            f"Сумма ({amount:.2f}₽) не совпадает с пополнениями; "
            f"баланс достаточен ({balance_main:.2f}₽)")












# ──────────── ТАРИФЫ (эпик C) ────────────










# ──────────── ДОМЕНЫ (пул для override'ов inbound'ов) ────────────








# ──────────── INBOUNDS со всех серверов + per-inbound override ────────────






def _parse_port_hop(range_raw, interval_raw) -> tuple[str | None, int | None]:
    """8.2: валидирует «диапазон портов» START-END + hop interval.
    Пустой диапазон → (None, None) (фича выключена). Иначе бросает ValueError
    с понятным текстом. Возвращает нормализованный ('START-END', interval|None)."""
    range_raw = (str(range_raw) if range_raw is not None else "").strip()
    if not range_raw:
        return None, None
    parts = range_raw.split("-")
    if len(parts) != 2:
        raise ValueError("Диапазон портов — формат START-END (напр. 20000-30000)")
    try:
        start, end = int(parts[0].strip()), int(parts[1].strip())
    except ValueError as e:
        raise ValueError("Порты должны быть числами") from e
    if not (1 <= start <= 65535 and 1 <= end <= 65535):
        raise ValueError("Порты должны быть в диапазоне 1-65535")
    if start >= end:
        raise ValueError("Начало диапазона должно быть меньше конца (start < end)")
    interval_raw = (str(interval_raw) if interval_raw is not None else "").strip()
    interval = None
    if interval_raw:
        try:
            interval = int(interval_raw)
        except ValueError as e:
            raise ValueError("Hop interval должен быть числом") from e
        if interval <= 0:
            raise ValueError("Hop interval должен быть > 0")
    return f"{start}-{end}", interval








# ──────────── КОНФИГ-ФАЙЛЫ ────────────






# ──────────── ЖУРНАЛ ОШИБОК (файл) ────────────














# ──────────── БОТ: СООБЩЕНИЯ ────────────




# ──────────── ПОДПИСКА: НАСТРОЙКИ /sub ────────────




# ──────────── БОТ: КНОПКИ ────────────








# ──────────── РАССЫЛКА ────────────




# ──────────── СИСТЕМА (перезапуск) ────────────




# П.10 (roadmap): системные метрики хоста для Dashboard.
# net_io_counters даёт cumulative bytes — скорость считаем как delta от
# предыдущего запроса. Держим state на уровне модуля: sihaadmin — single
# uvicorn worker, поэтому один state работает корректно. После рестарта
# первое поколение метрик покажет скорость 0 (нет baseline'а).
import time as _time_mod
_sys_net_last: dict | None = None




# ──────────── REG-049: АНТИФРОД email (blacklist + аналитика) ────────────








# ─────────── П.4: Контент сайта (i18n) ───────────








# ─────────── П.13: Промокоды ───────────






# ─────────── Smart Routing: пулы серверов ───────────








# ─────────── Приватные тарифы: grant/revoke ───────────






# ─────────── П.6: In-app уведомления в ЛК ───────────










# ════════════ HTML ════════════

# ────────────────────────────────────────────────────────────────
# HTML-шаблоны админки вынесены в /frontend (см. frontend/README.md).
# _load читает файл один раз при импорте модуля — семантически
# идентично старым строковым константам.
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
        .replace('src="/admin/static/admin_dashboard.js"',
                 f'src="/admin/static/admin_dashboard.js?v={ver}"')
    )

NO_PASSWORD_HTML = _load("admin_no_password.html")
LOGIN_HTML = _load("admin_login.html")
VERIFY_CODE_HTML = _load("admin_verify_code.html")
DASHBOARD_HTML = _load_dashboard()


__all__ = [
    # stdlib / typing (используются в теле роутов)
    'csv', 'hashlib', 'hmac', 'io', 'logging', 'secrets', 'time',
    'Path', 'Decimal',
    '_datetime', '_timedelta', '_time_mod',

    # module-level state
    'log',
    '_SECRET',
    'COOKIE_NAME',
    'PENDING_COOKIE_NAME',
    '_admin_pwd_hash',
    '_pending_codes',
    'ADMIN_2FA_MAX_ATTEMPTS',
    'ADMIN_2FA_TTL_SECONDS',

    # helpers
    '_real_ip',
    '_session_token',
    '_is_authed',
    '_admin_tier',
    '_purge_expired_codes',
    '_hash_code',
    '_generate_2fa_code',
    '_issue_2fa_challenge',
    '_verify_2fa_code',
    '_need_login_json',
    '_parse_server_ids_list',
    '_parse_period',
    '_classify_refund_risk',
    '_parse_port_hop',

    # constants / caches / SQL fragments
    '_LOGIN_RE',
    '_EVENT_TYPES',
    '_DISPLAY_NAME_SQL',
    '_USER_LIKE_COND',
    '_sys_net_last',

    # HTML
    '_FRONTEND_DIR',
    '_load',
    'NO_PASSWORD_HTML',
    'LOGIN_HTML',
    'VERIFY_CODE_HTML',
    'DASHBOARD_HTML',

    # проектные модули — роуты вызывают их по имени (ratelimit.check,
    # users_store.list_users, xray_api.foo, config.X и т.д.). Всё это
    # ДОЛЖНО быть в __all__ — иначе `from ._common import *` в sub-модулях
    # НЕ подтянет их (import-имена в __all__ по умолчанию не попадают,
    # у нас руками) и в рантайме будет NameError: 'ratelimit' is not defined.
    'audit_log', 'auth', 'db', 'config', 'error_log', 'mail', 'metrics',
    'ratelimit', 'security_utils', 'utils',
    'bot_content', 'broadcast',
    'sub_settings', 'device_service', 'domain_store',
    'inbound_overrides_store', 'config_files', 'server_store', 'sub_cache',
    'system_control', 'users_store', 'payments', 'telemetry_store',
    'xray_api', 'xray_retry',
]
