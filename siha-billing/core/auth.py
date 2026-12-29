"""Аутентификация для email-юзеров: bcrypt-пароли, cookie-сессии + CSRF.

Используется для пути входа по email. TG-юзеры по-прежнему ходят через
magic_token до Sprint 3.B (entry_token migration).

Sprint 3.A:
  • Cookie v2 (отдельная salt от v1; old v1 fallback при чтении на 30 дней)
  • CSRF double-submit cookie pattern (issue/verify токен)
"""

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from urllib.parse import parse_qsl

import bcrypt
from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, TimedSerializer

from core import config


log = logging.getLogger(__name__)

# Sprint 3.A.1: два сериалайзера. Новые сессии всегда подписаны v2 (новая salt).
# Старые v1-куки продолжают читаться через fallback ниже — даём 30 дней
# натуральной ротации, потом удалим v1.
_serializer_v1 = TimedSerializer(config.SESSION_SECRET, salt="siha-email-session")
_serializer_v2 = TimedSerializer(config.SESSION_SECRET, salt="siha-email-session-v2")

# CSRF-токен. Отдельная salt — компрометация одного не помогает с другим.
# Не TimedSerializer (CSRF короткоживущий и проверяется через double-submit).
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


def generate_verification_code() -> str:
    """6 цифр. secrets.choice — устойчивый к таймингу."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


async def _get_user_epoch(user_id: int) -> int:
    """Текущий session-epoch юзера в Redis. Используется для revocation
    через «Выйти со всех устройств» — INCR этого ключа делает все cookie
    с меньшим epoch невалидными."""
    from core import redis_store

    try:
        v = await redis_store.get(f"sess:epoch:{user_id}")
        return int(v) if v else 0
    except Exception as e:
        log.warning("_get_user_epoch: redis fail (%s) — return 0", e)
        return 0


async def account_generation(uid: int, pool=None) -> int | None:
    """Durable, transactional revocation, including during Redis outages."""
    from core import db
    async with asyncio.timeout(4):
        if pool is None:
            pool = await db.get_pool()
        return await pool.fetchval("""SELECT auth_generation FROM users WHERE user_id=$1
            AND NOT is_deleted AND merged_into_user_id IS NULL""", int(uid))


def current_entry(token, generation):
    if generation is None or not token:
        return False
    return token.startswith(str(generation)+".") or (generation == 0 and "." not in token)


async def create_session_cookie(user_id: int, entry_token: str | None = None) -> str:
    """Sprint 3.B.fix3: в payload пишем CURRENT user-epoch (из Redis) +
    опционально entry_token. На read проверяем оба:
      - cookie.ep < current_epoch → revoked (кто-то нажал «Выйти везде»)
      - cookie.et и entry:tg:{et} нет в Redis → revoked (бот выдал новый)
    Любой fail → сессия невалидна."""
    uid = int(user_id)
    generation = await account_generation(uid)
    if generation is None or (entry_token and not current_entry(entry_token,generation)):
        raise ValueError("Учётные данные изменились. Войдите заново.")
    payload: dict = {"uid":uid,"v":2,"ep":await _get_user_epoch(uid),"generation":generation}
    if entry_token:
        payload["et"] = entry_token
    return _serializer_v2.dumps(payload)


async def read_session_token(token: str, *, pool=None) -> int | None:
    """Возвращает user_id, если кука валидна и не revoked. Иначе None.
    Sprint 3.A.1: v2 primary, v1 fallback.
    Sprint 3.B.fix3: проверяем оба revocation-механизма:
      • entry_token (et): TG-сессии — инвалидируются ботом
      • epoch (ep): и TG и email — инвалидируется «Выйти везде»
    """
    if not token:
        return None
    max_age = config.SESSION_TTL_DAYS * 86400
    data: dict | None = None
    for ser in (_serializer_v2, _serializer_v1):
        try:
            d = ser.loads(token, max_age=max_age)
        except (BadSignature, SignatureExpired):
            continue
        if isinstance(d, dict) and "uid" in d:
            data = d
            break
    if data is None:
        return None
    try:
        uid = int(data["uid"])
    except (TypeError, ValueError):
        return None

    # 1. Epoch check — «Выйти со всех устройств» bumps epoch для юзера.
    #    Старые cookie (ep < current) → revoked. Backward-compat: cookie без 'ep'
    #    считается ep=0, current_epoch=0 пока никто не нажимал logout_all.
    try:
        version = await account_generation(uid,pool)
    except Exception as exc:
        log.error("session check unavailable: %s",type(exc).__name__)
        return None
    if version is None or data.get("generation",0)!=version:
        return None
    cookie_ep = int(data.get("ep", 0))
    current_ep = await _get_user_epoch(uid)
    cookie_et = data.get("et")
    log.info("read_session check: uid=%s cookie_ep=%d current_ep=%d cookie_has_et=%s",
             uid, cookie_ep, current_ep, "yes" if cookie_et else "no")
    if cookie_ep < current_ep:
        log.info("read_session: revoked by epoch (uid=%s, %d < %d)",
                 uid, cookie_ep, current_ep)
        return None

    # 2. entry_token check — бот выдал новый → старый удалён → старые TG-сессии revoked
    if cookie_et:
        from core import redis_store  # лениво, избегаем circular dep
        try:
            redis_uid = await redis_store.get(f"entry:tg:{cookie_et}")
        except Exception as e:
            log.warning("read_session: redis fail on et check (%s) — assume revoked", e)
            return None
        if redis_uid != str(uid):
            log.info("read_session: revoked by entry_token (uid=%s, redis=%s)",
                     uid, redis_uid)
            return None
    return uid


async def read_session(request: Request) -> int | None:
    """Достаёт user_id из cookie-сессии. None если нет / просрочена / revoked."""
    return await read_session_token(request.cookies.get(config.SESSION_COOKIE_NAME, ""),
                                    pool=getattr(request.app.state, "db", None))


async def peek_session_data(request: Request) -> dict | None:
    """Декодирует подписанную cookie БЕЗ revocation-чека (epoch/et).
    Возвращает payload (dict с uid, ep, et?) или None если подпись битая.
    Используется logout_all чтобы извлечь et и перевыдать cookie с новым epoch
    для текущего юзера (он не выкидывается со своего устройства)."""
    token = request.cookies.get(config.SESSION_COOKIE_NAME, "")
    if not token:
        return None
    max_age = config.SESSION_TTL_DAYS * 86400
    for ser in (_serializer_v2, _serializer_v1):
        try:
            d = ser.loads(token, max_age=max_age)
            if isinstance(d, dict) and "uid" in d:
                return d
        except (BadSignature, SignatureExpired):
            continue
    return None


# ──────────── CSRF (Sprint 3.A.2-4) ────────────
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


# ──────────── Telegram Web App initData (Main Mini App «Open») ────────────
def validate_tg_webapp_init_data(
    init_data: str, bot_token: str, max_age_sec: int,
) -> dict | None:
    """Проверка подписи Telegram Web App `initData` (Main Mini App «Open»).

    Telegram кладёт подписанные данные в URL-фрагмент webview
    (`#tgWebAppData=…`). Подпись — HMAC-SHA256, где секрет выведен из
    bot-токена по **web-app**-схеме: `secret = HMAC(key="WebAppData",
    msg=bot_token)`, а затем `hash = HMAC(key=secret, msg=data_check_string)`.
    Это НЕ `SHA256(token)` как у Login Widget — перепутать нельзя, подпись
    не сойдётся.

    Возвращает распарсенный dict (ключ `_user` — разобранный JSON поля
    `user`, плюс исходные строковые поля вроде `auth_date`) при валидной и
    свежей подписи, иначе None. Никогда не бросает (fail-soft, как
    `core.app_links.build_app_link`) — вызывающий трактует None как
    «не авторизован».
    """
    try:
        if not init_data or not bot_token:
            return None
        # parse_qsl url-декодирует значения; keep_blank_values — чтобы пустые
        # поля не выпали из пересборки data_check_string (Telegram их считает).
        data = dict(parse_qsl(init_data, keep_blank_values=True,
                              strict_parsing=False))
        received_hash = data.pop("hash", None)
        if not received_hash:
            return None

        # Свежесть auth_date — защита от воспроизведения старого initData.
        try:
            auth_date = int(data.get("auth_date", ""))
        except (TypeError, ValueError):
            return None
        if max_age_sec > 0 and (time.time() - auth_date) > max_age_sec:
            return None

        # data_check_string = отсортированные по ключу "k=v" через '\n' (без hash).
        data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        secret_key = hmac.new(
            b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        computed_hash = hmac.new(
            secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed_hash, received_hash):
            return None

        # Подпись валидна — распарсим вложенный JSON поля `user` (если есть).
        user_raw = data.get("user")
        if user_raw:
            try:
                data["_user"] = json.loads(user_raw)
            except (ValueError, TypeError):
                data["_user"] = None
        else:
            data["_user"] = None
        return data
    except Exception as e:  # fail-soft
        log.warning("validate_tg_webapp_init_data: %s", e)
        return None
