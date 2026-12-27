"""SECURITY-регресс: Mini App должен ЧИСТИТЬ сессионную куку при загрузке
`/tgapp` и на любой неудаче initData в `/api/auth/tgwebapp`.

Баг из прода: `/api/auth/tgwebapp` на удалённом/неизвестном юзере возвращал
404, НЕ трогая существующую куку. На Telegram Web (общие куки браузера / iframe)
лоадер уходил на `/`, а `landing()` по уцелевшей чужой куке редиректил в
/cabinet → показывался ЧУЖОЙ ЛК. Фикс: чистим куку и на GET `/tgapp`, и на всех
провалах `/api/auth/tgwebapp` (с теми же SameSite=None/Secure — иначе браузер в
third-party контексте отвергает Set-Cookie удаления)."""
from __future__ import annotations

import asyncio

from starlette.responses import JSONResponse

from api import web
from core import config


def _has_session_deletion(resp) -> bool:
    """True, если в ответе есть Set-Cookie, удаляющий сессионную куку
    (пустое значение + Max-Age=0 / expires в прошлом)."""
    name = config.SESSION_COOKIE_NAME
    for k, v in resp.raw_headers:
        if k.lower() != b"set-cookie":
            continue
        s = v.decode()
        low = s.lower()
        if s.startswith(name + "=") and ("max-age=0" in low or "1970" in low):
            return True
    return False


def test_clear_session_cookie_emits_deletion():
    resp = JSONResponse({"x": 1})
    web._clear_session_cookie(resp)
    assert _has_session_deletion(resp)


def test_tgapp_loader_clears_session_on_load():
    resp = asyncio.run(web.tgapp_loader())
    assert _has_session_deletion(resp)


def test_auth_tgwebapp_invalid_initdata_clears_session():
    """Провал проверки initData (мусор) → 401 И удаление куки, без БД
    (ветка `if not data` срабатывает до обращения к базе)."""
    body = web.TgWebAppAuth(init_data="garbage-not-a-valid-initdata")
    resp = asyncio.run(web.auth_tgwebapp(body))
    assert resp.status_code == 401
    assert _has_session_deletion(resp)
