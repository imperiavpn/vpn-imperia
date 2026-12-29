"""Entry-token (вход в ЛК по ссылке) — ЕДИНЫЙ механизм бота и сайта.

Ссылка `/auth/from_bot/{token}` логинит юзера в ЛК (multi-use, TTL
`ENTRY_TOKEN_TTL_DAYS`). В Redis два ключа:
  • `entry:tg:{token}`  → user_id (резолв на /auth/from_bot)
  • `entry:user:{uid}`  → активный токен юзера (reuse + ротация старого)

Писали эти ключи раньше ТОЛЬКО бот (`bot._entry_token_url`, кнопка «Личный
кабинет» / вынос пополнения), а сайт их только читал (`/auth/from_bot`). Теперь
сайту тоже нужно выдать такую ссылку — чтобы из Telegram Mini App открыть ЛК в
СИСТЕМНОМ браузере (Google блокирует OAuth внутри webview мини-аппа). Чтобы
конвенция ключей не разъехалась между двумя писателями, она вынесена СЮДА —
единственный источник имён ключей и семантики mint/reuse.

Чистые функции (`normalize_then`/`cabinet_dest`/`build_entry_url`) тестируются
без Redis; `mint_or_reuse` принимает redis-клиент параметром (агностично к
тому, чей это модуль — бот и сайт импортируют один `core.redis_store`).
"""
from __future__ import annotations

import secrets
from urllib.parse import urlencode

# Намерения, которые ссылка может пронести В ЛК через query `then`. Строгий
# allowlist: `then` прокидывается в редирект `/auth/from_bot → /cabinet`, поэтому
# произвольную строку туда пускать нельзя (open-redirect / инъекция query).
_ALLOWED_THEN = {"linkgoogle"}


def tg_key(token: str) -> str:
    """Redis-ключ резолва токена → user_id."""
    return f"entry:tg:{token}"


def user_key(uid: int) -> str:
    """Redis-ключ активного токена юзера (для reuse/ротации)."""
    return f"entry:user:{uid}"


def normalize_then(then: str | None) -> str:
    """Намерение входа → само значение, если оно в allowlist, иначе '' (дефолт
    = обычный вход в ЛК). Безопасно для подстановки в URL/редирект."""
    t = (then or "").strip()
    return t if t in _ALLOWED_THEN else ""


def cabinet_dest(then: str | None) -> str:
    """Куда редиректить ПОСЛЕ логина на /auth/from_bot. Пустое/неизвестное
    намерение → '/cabinet'; 'linkgoogle' → '/cabinet?linkgoogle=1' (ЛК в браузере
    сам откроет привязку Google — One-Tap). Возвращает ТОЛЬКО фиксированные
    строки из allowlist → безопасно инлайнить в HTML-редирект."""
    if normalize_then(then) == "linkgoogle":
        return "/cabinet?linkgoogle=1"
    return "/cabinet"


def build_entry_url(base: str, token: str, then: str | None = "") -> str:
    """Полная ссылка входа в ЛК: `{base}/auth/from_bot/{token}[?then=…]`.
    `then` из allowlist едет QUERY-параметром (а НЕ #-якорем: резолвер
    /auth/from_bot делает location.replace('/cabinet') и теряет фрагмент)."""
    url = f"{base.rstrip('/')}/auth/from_bot/{token}"
    t = normalize_then(then)
    if t:
        url += "?" + urlencode({"then": t})
    return url


async def mint_or_reuse(redis, uid: int, ttl_days: int, *, reuse: bool = True) -> str:
    """Активный токен юзера (при reuse=True) либо новый с ротацией старого. Та же
    семантика, что `bot._entry_token_url` (act_cabinet): reuse не убивает ссылку
    «Личный кабинет». Fail-soft на reuse-чтении → минтим новый."""
    from core import auth
    version = await auth.account_generation(uid)
    if version is None:
        raise ValueError("Аккаунт недоступен.")
    token = None
    if reuse:
        try:
            token = await redis.get(user_key(uid))
        except Exception as exc:
            raise RuntimeError("Не удалось проверить ссылку входа.") from exc
    if not auth.current_entry(token, version):
        token = f"{version}." + secrets.token_urlsafe(32)
        ttl = int(ttl_days) * 86400
        try:
            old = await redis.getdel(user_key(uid))
            if old:
                await redis.delete(tg_key(old))
        except Exception as exc:
            raise RuntimeError("Не удалось отозвать ссылку входа.") from exc
        await redis.setex(tg_key(token), str(uid), ttl)
        await redis.setex(user_key(uid), token, ttl)
    return token
