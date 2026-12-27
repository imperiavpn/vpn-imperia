"""Тесты валидации Telegram Web App initData (Main Mini App «Open»).

Проверяем чистую функцию `core.auth.validate_tg_webapp_init_data`. Подпись
считаем НЕЗАВИСИМОЙ реализацией прямо в тесте (`_sign`), чтобы поймать
расхождение с web-app-схемой Telegram: `secret = HMAC("WebAppData", bot_token)`,
затем `hash = HMAC(secret, data_check_string)`. Если продовый код перейдёт на
login-widget-схему (`SHA256(token)`) — тест покраснеет.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, urlencode

from core import auth


_BOT_TOKEN = "123456:TESTTOKEN_abcDEF"


def _sign(fields: dict, bot_token: str = _BOT_TOKEN) -> str:
    """Собирает валидный initData (url-encoded) с корректным hash. Независимая
    реализация — НЕ зовёт продовый код."""
    data_check_string = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    h = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": h})


def _fresh_fields(**over) -> dict:
    base = {
        "auth_date": str(int(time.time())),
        "query_id": "AAEtest",
        "user": json.dumps(
            {"id": 63, "first_name": "Ю", "username": "u"},
            separators=(",", ":"), ensure_ascii=False),
    }
    base.update(over)
    return base


def test_valid_initdata_returns_user():
    init_data = _sign(_fresh_fields())
    out = auth.validate_tg_webapp_init_data(init_data, _BOT_TOKEN, 86400)
    assert out is not None
    assert out["_user"]["id"] == 63
    assert out["auth_date"]


def test_tampered_value_rejected():
    """Валидный hash от id=63, но user подменён на id=999 → подпись не сходится."""
    valid = _sign(_fresh_fields())
    d = dict(parse_qsl(valid, keep_blank_values=True))
    d["user"] = json.dumps({"id": 999, "first_name": "X"}, separators=(",", ":"))
    forged = urlencode(d)  # hash остался от id=63
    assert auth.validate_tg_webapp_init_data(forged, _BOT_TOKEN, 86400) is None


def test_wrong_bot_token_rejected():
    """initData подписан ДРУГИМ ботом → наш bot_token не подтверждает подпись."""
    init_data = _sign(_fresh_fields(), bot_token="999999:OTHERBOT")
    assert auth.validate_tg_webapp_init_data(init_data, _BOT_TOKEN, 86400) is None


def test_stale_auth_date_rejected():
    """Подпись валидна, но auth_date слишком старый → воспроизведение отбито."""
    stale = _fresh_fields(auth_date=str(int(time.time()) - 100_000))
    init_data = _sign(stale)
    assert auth.validate_tg_webapp_init_data(init_data, _BOT_TOKEN, 86400) is None


def test_max_age_zero_disables_freshness():
    """max_age_sec=0 → проверка свежести отключена (валидная подпись проходит)."""
    old = _fresh_fields(auth_date=str(int(time.time()) - 999_999))
    init_data = _sign(old)
    assert auth.validate_tg_webapp_init_data(init_data, _BOT_TOKEN, 0) is not None


def test_non_numeric_auth_date_rejected():
    """Битый auth_date (не число) → None, даже при валидной подписи."""
    init_data = _sign(_fresh_fields(auth_date="not-a-number"))
    assert auth.validate_tg_webapp_init_data(init_data, _BOT_TOKEN, 86400) is None


def test_missing_hash_rejected():
    no_hash = urlencode(_fresh_fields())  # hash не добавляли
    assert auth.validate_tg_webapp_init_data(no_hash, _BOT_TOKEN, 86400) is None


def test_garbage_and_empty_rejected():
    assert auth.validate_tg_webapp_init_data("", _BOT_TOKEN, 86400) is None
    assert auth.validate_tg_webapp_init_data("%%%garbage%%%", _BOT_TOKEN, 86400) is None


def test_empty_bot_token_rejected():
    init_data = _sign(_fresh_fields())
    assert auth.validate_tg_webapp_init_data(init_data, "", 86400) is None


def test_user_optional_when_signature_valid():
    """Без поля user подпись всё равно валидна → _user=None, dict возвращается
    (эндпоинт сам отвергнет 401 при отсутствии user.id)."""
    fields = {"auth_date": str(int(time.time())), "query_id": "AAEtest"}
    out = auth.validate_tg_webapp_init_data(_sign(fields), _BOT_TOKEN, 86400)
    assert out is not None
    assert out["_user"] is None
