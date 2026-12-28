"""Password verification, revocable API sessions and double-submit CSRF."""
import asyncio
import hashlib
import hmac
import secrets

import bcrypt
from fastapi import Request
from itsdangerous import BadData, TimedSerializer

from core import config, redis_store

_serializer = TimedSerializer(config.SESSION_SECRET, salt="imperia-customer-v1",
                              signer_kwargs={"digest_method": hashlib.sha256})
_CSRF_SECRET = config.SESSION_SECRET.encode()


def hash_password(plain: str) -> str:
    """СИНХРОННАЯ версия. В async-хендлерах использовать `hash_password_async`."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """СИНХРОННАЯ версия. В async-хендлерах использовать `verify_password_async`."""
    if not hashed:
        return False
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# ──────────── bcrypt вне event loop ────────────
# bcrypt (cost=12) — это ~250 мс ЧИСТОГО CPU. Вызов напрямую из async-хендлера
# блокировал весь uvicorn-воркер (он однопоточный): конкурентные логины
# сериализовались, а вместе с ними ждали и все прочие запросы воркера — включая
# `/sub` и health-пробы. Поток неверных паролей превращался в мини-DoS.
# C-реализация bcrypt ОСВОБОЖДАЕТ GIL, поэтому `to_thread` даёт реальную
# параллельность по ядрам, а не просто перекладывает работу.
async def hash_password_async(plain: str) -> str:
    """Хеширование в отдельном потоке — event loop остаётся свободным."""
    return await asyncio.to_thread(hash_password, plain)


async def verify_password_async(plain: str, hashed: str) -> bool:
    """Проверка пароля в отдельном потоке — event loop остаётся свободным."""
    return await asyncio.to_thread(verify_password, plain, hashed)


def session_ttl() -> int:
    return min(config.SESSION_TTL_DAYS * 86400, 86400)


async def create_session_cookie(user_id: int) -> str:
    nonce = secrets.token_hex(32)
    epoch = await redis_store.get(f"sess:epoch:{user_id}") or "0"
    await redis_store.setex("imperia:session:" + nonce, f"{user_id}:{epoch}", session_ttl())
    return _serializer.dumps(nonce)


def _nonce(token: str) -> str | None:
    try:
        value = _serializer.loads(token, max_age=session_ttl())
    except BadData:
        return None
    return value if isinstance(value, str) and len(value) == 64 else None


def recent_session(token: str) -> bool:
    try:
        _serializer.loads(token, max_age=900)
    except BadData:
        return False
    return True


async def read_session_token(token: str) -> int | None:
    nonce = _nonce(token)
    if not nonce:
        return None
    value = await redis_store.get("imperia:session:" + nonce)
    if not value:
        return None
    uid, _, epoch = value.partition(":")
    if not uid.removeprefix("-").isdigit() or not epoch.isdigit():
        return None
    current = await redis_store.get(f"sess:epoch:{uid}") or "0"
    return int(uid) if epoch == current else None


async def read_session(request: Request) -> int | None:
    return await read_session_token(request.cookies.get(config.SESSION_COOKIE_NAME, ""))


async def revoke_session(token: str) -> None:
    nonce = _nonce(token)
    if nonce:
        await redis_store.delete("imperia:session:" + nonce)


def issue_csrf_token() -> str:
    """Возвращает свежий CSRF-токен. Кладётся в siha_csrf cookie + рендерится
    в HTML meta-теге для чтения JS. На state-changing POST юзер шлёт его в
    X-CSRF-Token; сервер проверяет совпадение header == cookie + signature."""
    nonce = secrets.token_urlsafe(24)
    sig = hmac.new(_CSRF_SECRET, nonce.encode(), "sha256").hexdigest()[:16]
    return f"{nonce}.{sig}"


def verify_csrf_token(token: str) -> bool:
    """Проверка подписи токена. Используется в csrf_middleware вместе с
    double-submit (header == cookie)."""
    if not token or "." not in token:
        return False
    nonce, sig = token.rsplit(".", 1)
    expected = hmac.new(_CSRF_SECRET, nonce.encode(), "sha256").hexdigest()[:16]
    return hmac.compare_digest(sig, expected)
