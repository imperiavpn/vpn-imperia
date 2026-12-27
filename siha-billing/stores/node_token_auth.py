"""Пароль на токен заведения ноды — ЧИСТАЯ логика (тест=бой).

Когда у токена задан пароль, поднятие ноды требует его:
  1. bootstrap ноды POST'ит `/api/node/token-auth {token, password}`;
  2. мастер bcrypt-проверяет пароль и выдаёт короткоживущий HMAC-**тикет**
     (`make_ticket`), подписанный `ADMIN_SECRET` — без БД/bcrypt на каждый вызов;
  3. нода шлёт тикет заголовком `X-Token-Ticket` в enroll-вызовах;
  4. enroll-эндпоинты проверяют тикет (`verify_ticket`), если у токена есть пароль.

Тикет = `"{token}.{exp}.{sig}"`, `sig = hmac_sha256(secret, "<domain>:{token}:{exp}")`.
Домен-сепарация (`_TICKET_DOMAIN`) — чтобы подпись нельзя было переиспользовать из
других HMAC на том же секрете (admin-сессия и т.п.).

Здесь НЕТ ни сети, ни БД, ни config — секрет передаётся аргументом (боевой код даёт
`config.ADMIN_SECRET`). Так всё покрывается чистыми тестами.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets

from core import security_utils

# Тикет живёт достаточно на одно поднятие ноды (provisioning — разовый), не дольше.
TICKET_TTL_SEC = 2 * 3600
# Email-ссылка подтверждения/сброса пароля.
CONFIRM_TTL_SEC = 24 * 3600

_TICKET_DOMAIN = "node-token-ticket-v1"
_TOKEN_RE = re.compile(r"^[0-9a-f]{16,64}$")


def gen_token() -> str:
    """Новый токен раздачи — 32 hex (попадает в `node_tokens.valid_token` 16..64)."""
    return secrets.token_hex(16)


def hash_password(plaintext: str) -> str:
    """bcrypt-хеш пароля токена (str для хранения в TEXT-колонке)."""
    return security_utils.admin_password_to_hash(plaintext).decode("utf-8")


def check_password(plaintext: str, hash_str: str | None) -> bool:
    """Constant-time проверка пароля против bcrypt-хеша. Пустой хеш → False."""
    if not hash_str:
        return False
    try:
        return security_utils.admin_password_check(plaintext, hash_str.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def gen_confirm_id() -> str:
    """Секрет email-ссылки подтверждения (капабилити; не угадывается)."""
    return secrets.token_urlsafe(32)


def _sig(secret: str, token: str, exp: int) -> str:
    msg = f"{_TICKET_DOMAIN}:{token}:{exp}".encode()
    return hmac.new((secret or "").encode(), msg, hashlib.sha256).hexdigest()


def make_ticket(secret: str, token: str, *, now: int, ttl: int = TICKET_TTL_SEC) -> str:
    """Подписать тикет для токена. now — unix-время выдачи (int). exp = now+ttl."""
    tok = (token or "").strip().lower()
    if not _TOKEN_RE.match(tok):
        raise ValueError(f"bad token: {token!r}")
    exp = int(now) + int(ttl)
    return f"{tok}.{exp}.{_sig(secret, tok, exp)}"


def verify_ticket(secret: str, token: str, ticket: str, *, now: int) -> bool:
    """Тикет валиден: формат ок, токен совпадает, не истёк, подпись верна (constant-time)."""
    tok = (token or "").strip().lower()
    parts = (ticket or "").split(".")
    if len(parts) != 3:
        return False
    t_tok, t_exp, t_sig = parts
    if t_tok != tok:
        return False
    try:
        exp = int(t_exp)
    except (TypeError, ValueError):
        return False
    if exp <= int(now):
        return False
    return hmac.compare_digest(t_sig, _sig(secret, tok, exp))


# ───────────────────────── email-подтверждение (чистое) ─────────────────────────
_KINDS = ("set", "reset", "remove")


def valid_kind(kind) -> bool:
    return kind in _KINDS


def confirm_usable(row, *, now_epoch: float) -> tuple[bool, str]:
    """Можно ли активировать по email-ссылке. row — dict/None (used_at, expires_epoch).
    Возвращает (ok, причина-если-нет). Чисто — время и срок считает вызывающий."""
    if not row:
        return False, "not_found"
    if row.get("used_at") is not None:
        return False, "used"
    exp = row.get("expires_epoch")
    if exp is None or float(exp) <= float(now_epoch):
        return False, "expired"
    if not valid_kind(row.get("kind")):
        return False, "bad_kind"
    return True, ""
