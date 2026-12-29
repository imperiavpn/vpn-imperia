"""Защита от ботов для форм авторизации.

Два режима:
  • Cloudflare Turnstile — если TURNSTILE_SITE_KEY и TURNSTILE_SECRET_KEY
    заданы в .env. Реальная защита от ботов с поведенческим анализом.
  • Math-капча (fallback) — если Turnstile не настроен. Простой вопрос
    «3 + 8 = ?», достаточно для ручной защиты от низкого уровня ботов.
"""

import logging
import random

import httpx
from itsdangerous import BadSignature, SignatureExpired, TimedSerializer

from core import config


log = logging.getLogger(__name__)

_serializer = TimedSerializer(config.SESSION_SECRET, salt="siha-captcha")

_OPERATIONS = (
    ("+", lambda a, b: a + b),
    ("-", lambda a, b: a - b),
    ("×", lambda a, b: a * b),
)


def generate() -> dict:
    op_sym, op_fn = random.choice(_OPERATIONS)
    if op_sym == "-":
        a = random.randint(5, 20)
        b = random.randint(1, a)
    elif op_sym == "×":
        a, b = random.randint(2, 9), random.randint(2, 9)
    else:
        a, b = random.randint(1, 20), random.randint(1, 20)
    answer = op_fn(a, b)
    token = _serializer.dumps({"a": int(answer)})
    return {"question": f"{a} {op_sym} {b}", "token": token}


def verify(token: str, answer: str) -> bool:
    """Проверка math-капчи. Используется когда Turnstile не настроен."""
    if not token:
        return False
    try:
        data = _serializer.loads(token, max_age=300)  # 5 минут
    except (BadSignature, SignatureExpired):
        return False
    try:
        user_answer = int(str(answer).strip())
    except (TypeError, ValueError):
        return False
    return data.get("a") == user_answer


def turnstile_enabled() -> bool:
    return bool(config.TURNSTILE_SITE_KEY and config.TURNSTILE_SECRET_KEY)


async def verify_turnstile(token: str, remote_ip: str | None = None) -> bool:
    """Проверяет Turnstile-ответ через Cloudflare API.
    Возвращает True если токен валиден."""
    if not turnstile_enabled() or not token:
        return False
    payload = {"secret": config.TURNSTILE_SECRET_KEY, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip
    try:
        from core import http_client

        client = await http_client.get_external_client("captcha")
        r = await client.post(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify",
            data=payload, timeout=10.0,
        )
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("Turnstile verify network error: %s", e)
        return False
    ok = bool(data.get("success"))
    if not ok:
        log.info("Turnstile verify failed: %s", data.get("error-codes"))
    return ok


async def verify_any(*, turnstile_token: str = "", math_token: str = "",
                     math_answer: str = "", remote_ip: str | None = None) -> tuple[bool, str]:
    """Универсальная проверка: если Turnstile настроен — проверяет его;
    иначе — math-капчу. Возвращает (ok, error_msg)."""
    if turnstile_enabled():
        if not await verify_turnstile(turnstile_token, remote_ip):
            return False, "Не пройдена проверка от ботов. Обновите страницу и попробуйте ещё раз."
        return True, ""
    if not verify(math_token, math_answer):
        return False, "Неверный ответ на капчу. Обновите её и попробуйте ещё раз."
    return True, ""
