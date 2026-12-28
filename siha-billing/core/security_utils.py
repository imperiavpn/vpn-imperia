"""Sprint 2.C: общие security-утилиты.

Маленькие чистые функции, переиспользуются из admin_panel.py, server_store.py
и других мест. Никаких side-effect'ов на module-load.
"""

import asyncio
from collections.abc import Callable
import ipaddress
import logging
import socket
from collections.abc import Iterable
from urllib.parse import urlparse

import bcrypt

log = logging.getLogger(__name__)


# ──────────── Admin password hashing (2.C.1) ────────────
def is_bcrypt_hash(s: str | None) -> bool:
    """Похоже ли строка на bcrypt-хеш (формат $2a/$2b/$2y$cost$salthash)."""
    if not s:
        return False
    return s.startswith("$2a$") or s.startswith("$2b$") or s.startswith("$2y$")


def admin_password_to_hash(plaintext: str) -> bytes:
    """Сгенерировать bcrypt-хеш из plaintext. Cost=12 (~250ms, баланс
    скорости и устойчивости к brute-force)."""
    return bcrypt.hashpw(plaintext.encode("utf-8"), bcrypt.gensalt(rounds=12))


def admin_password_check(plaintext: str, hash_bytes: bytes | Callable[[], bytes | None]) -> bool:
    """Constant-time проверка plaintext против bcrypt-хеша. bcrypt.checkpw
    делает constant-time сравнение внутри + timing атаки гасит сам алгоритм."""
    if callable(hash_bytes):
        hash_bytes = hash_bytes()
    if not isinstance(plaintext, str) or not plaintext or len(plaintext.encode()) > 72 or not hash_bytes:
        return False
    try:
        return bcrypt.checkpw(plaintext.encode("utf-8"), hash_bytes)
    except (ValueError, TypeError):
        return False


async def admin_password_check_async(plaintext: str, hash_bytes: bytes | Callable[[], bytes | None]) -> bool:
    """bcrypt-проверка admin-пароля ВНЕ event loop.

    Тот же мотив, что и в `core.auth.verify_password_async`: cost=12 — это
    ~250 мс чистого CPU, и прямой вызов из async-хендлера логина блокировал
    однопоточный воркер `sihaadmin` целиком.
    """
    return await asyncio.to_thread(admin_password_check, plaintext, hash_bytes)


# ──────────── Origin check для CSRF (2.C.3) ────────────
def origin_matches(origin_header: str | None, allowed_domains: Iterable[str]) -> bool:
    """Проверить что Origin (или Referer) хедер указывает на наш домен.

    Возвращает True если:
      - Origin отсутствует (curl / некоторые legitimate-tools);
      - Origin — https://<allowed_domain> (точное совпадение хоста).

    False — Origin указывает на чужой домен (CSRF-attempt).
    """
    if not origin_header:
        return True   # Браузер не выставил → не GET/POST с form, скорее всего легитим curl
    try:
        parsed = urlparse(origin_header)
        host = (parsed.hostname or "").lower()
        return host in {d.lower() for d in allowed_domains if d}
    except (ValueError, AttributeError):
        return False


def with_www_siblings(domains: Iterable[str]) -> set[str]:
    """Дополнить набор доменов www/apex-сиблингами: `sihavpn.site` ↔ `www.sihavpn.site`.

    www и голый apex — ОДИН сайт (один владелец, один серт, один server-блок мастера),
    поэтому для CSRF-origin это ОДИН доверенный источник. Нужно, когда админку/ЛК
    открывают на `www.<MAIN_DOMAIN>` (напр. www в DirectSites под VPN), а в MAIN_DOMAIN
    записан голый домен (или наоборот) → иначе наш же Origin-щит режет POST как
    cross-origin. Нормализует (trim/lower), пустые отбрасывает. Чистая (тест=бой)."""
    out: set[str] = set()
    for d in domains:
        d = (d or "").strip().lower()
        if not d:
            continue
        out.add(d)
        out.add(d[4:] if d.startswith("www.") else f"www.{d}")
    return out


# ──────────── SSRF guard для add_server (2.C.4) ────────────
def is_safe_external_host(host: str) -> tuple[bool, str]:
    """Проверка что host:
      - валидный (resolves через DNS);
      - НЕ loopback (127.x);
      - НЕ private (10.x, 172.16-31.x, 192.168.x);
      - НЕ link-local (169.254.x);
      - НЕ multicast/reserved;
      - НЕ unspecified (0.0.0.0).

    Защищает админку от добавления внутренних IP под видом «VPN-ноды»
    (через панель xray_api ходил бы на 127.0.0.1 / Hetzner-internal / etc).

    Возвращает (allowed, reason). reason пустой если allowed=True.
    """
    if not host or not host.strip():
        return False, "host пустой"
    host = host.strip().lower()

    # Резолвим. socket.getaddrinfo блокирующий — это OK потому что вызывается
    # только из admin-форм добавления сервера (не из горячего пути).
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        return False, f"не удалось разрешить адрес: {e}"

    for _family, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if ip.is_loopback:
            return False, f"loopback IP ({ip_str}) запрещён"
        if ip.is_private:
            return False, f"private IP ({ip_str}) запрещён"
        if ip.is_link_local:
            return False, f"link-local IP ({ip_str}) запрещён"
        if ip.is_multicast:
            return False, f"multicast IP ({ip_str}) запрещён"
        if ip.is_reserved:
            return False, f"reserved IP ({ip_str}) запрещён"
        if ip.is_unspecified:
            return False, "0.0.0.0 запрещён"
    return True, ""


def mask_secret(value: str | None) -> str:
    """ЧИСТАЯ (тест=бой): отпечаток секрета для диагностики — БЕЗ раскрытия значения.

    Показывает первые/последние 4 символа, длину и «мусор по краям» (пробел или
    перевод строки — частая причина, почему перешифрованный ключ не принимается
    провайдером). ⚠️ Короткий секрет (<16 символов) НЕ показываем даже частично:
    4+4 от 12-символьного ключа — это уже две трети. Вывод попадает в journald,
    поэтому отпечаток, а не значение.
    """
    if value is None:
        return "НЕ ЗАДАН"
    raw = str(value)
    if not raw:
        return "пусто"
    core = raw.strip()
    edge = ""
    if core != raw:
        edge = " ⚠️ ПРОБЕЛ/ПЕРЕВОД СТРОКИ по краям — скорее всего из-за этого ключ не принимается"
    n = len(raw)
    if len(core) < 16:
        return f"скрыт (короткий), длина {n}{edge}"
    return f"{core[:4]}…{core[-4:]} · длина {n}{edge}"
