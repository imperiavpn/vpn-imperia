"""Регресс боевого бага (ноя-2026): «войти в ЛК» из админки → в модалке вместо ЛК
браузерная заглушка «Сайт sihavpn.site заблокирован / не позволяет установить соединение».

Админка (`https://www.sihavpn.site`) и ЛК (`https://sihavpn.site`) — РАЗНЫЕ origin, а CSP ЛК
`frame-ancestors 'self' … ADMIN_IMPERSONATE_FRAME_ORIGIN` при пустом .env-ключе пускает только
сам ЛК. Плюс iframe успевал ПОТРЕБИТЬ одноразовый токен, и кнопка «Открыть в новой вкладке»
(тот же токен) вела на «ссылка устарела».

Фикс: чистая `security_headers.origin_can_frame_cabinet` (те же правила, что CSP) → эндпоинт
отдаёт `frameable`; frameable → ДВА токена (iframe + новая вкладка), иначе один (iframe не
создаётся, админка показывает, что вписать в .env). Сеть/БД/Redis не нужны — всё мокается.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core import security_headers as sh

CAB = "https://sihavpn.site"
ADM = "https://www.sihavpn.site"


# ────────────── чистые хелперы ──────────────
@pytest.mark.parametrize("raw,want", [
    ("https://WWW.Sihavpn.site:443/admin/x", "https://www.sihavpn.site"),
    ("www.sihavpn.site", "https://www.sihavpn.site"),          # без схемы → https (как CSP)
    ("http://a.b:8080/", "http://a.b:8080"),
    ("https://*.sihavpn.site", "https://*.sihavpn.site"),      # wildcard сохраняется
    ("", ""), ("ftp://x.y", ""), ("https://", ""), ("https://x.y:99999", ""),
])
def test_normalize_origin(raw, want):
    assert sh.normalize_origin(raw) == want


def test_screenshot_case_www_admin_blocked_without_env():
    """Боевой кейс: .env-ключ пуст → ЛК НЕ пустит iframe с www-админки."""
    assert sh.origin_can_frame_cabinet(ADM, cabinet_base_url=CAB, admin_frame_origin="") is False


@pytest.mark.parametrize("env", [
    "https://www.sihavpn.site", "https://www.sihavpn.site/", "www.sihavpn.site",
    "https://admin.other.one https://www.sihavpn.site", "https://*.sihavpn.site",
])
def test_frameable_when_env_allows(env):
    assert sh.origin_can_frame_cabinet(ADM, cabinet_base_url=CAB, admin_frame_origin=env) is True


@pytest.mark.parametrize("origin", [
    "https://evil.com", "http://www.sihavpn.site",                # чужой / другая схема
    "https://sihavpn.site.evil.com", "https://xsihavpn.site", "",  # обход wildcard / пусто
])
def test_not_frameable_for_foreign_origins(origin):
    assert sh.origin_can_frame_cabinet(origin, cabinet_base_url=CAB,
                                       admin_frame_origin="https://*.sihavpn.site") is False


def test_same_origin_as_cabinet_is_self():
    assert sh.origin_can_frame_cabinet(CAB + "/", cabinet_base_url=CAB, admin_frame_origin="") is True


# ────────────── эндпоинт: frameable + отдельный токен для «новой вкладки» ──────────────
class _Conn:
    async def fetchval(self, *a, **kw):
        return 1


class _Acq:
    async def __aenter__(self):
        return _Conn()

    async def __aexit__(self, *a):
        return False


def _request(headers: dict):
    async def _json():
        return {"password": "pw"}
    db = SimpleNamespace(acquire=lambda: _Acq())
    return SimpleNamespace(headers=headers, json=_json, url=SimpleNamespace(scheme="http"),
                           app=SimpleNamespace(state=SimpleNamespace(db=db)))


@pytest.fixture
def users_mod(monkeypatch):
    from api.admin import users
    setex_calls: list[tuple] = []

    async def fake_setex(key, val, ttl):
        setex_calls.append((key, val, ttl))

    async def ok_pwd(pw, h):
        return True

    async def no_audit(*a, **kw):
        return None

    monkeypatch.setattr(users, "_is_authed", lambda r: True)
    monkeypatch.setattr(users.config, "ADMIN_IMPERSONATE_ENABLED", True, raising=False)
    monkeypatch.setattr(users.config, "CABINET_BASE_URL", CAB, raising=False)
    monkeypatch.setattr(users.security_utils, "admin_password_check_async", ok_pwd)
    monkeypatch.setattr(users.audit_log, "log_action", no_audit)
    monkeypatch.setattr(users.redis_store, "setex", fake_setex)
    monkeypatch.setattr(users, "_setex_calls", setex_calls, raising=False)
    return users


@pytest.mark.asyncio
async def test_endpoint_not_frameable_one_token_no_url_tab(users_mod, monkeypatch):
    monkeypatch.setattr(users_mod.config, "ADMIN_IMPERSONATE_FRAME_ORIGIN", "", raising=False)
    r = await users_mod.api_user_impersonate(306, _request({"origin": ADM}))
    assert r["status"] == "ok" and r["frameable"] is False
    assert r["admin_origin"] == ADM and "url_tab" not in r
    assert r["url"].startswith(CAB + "/impersonate/")
    assert len(users_mod._setex_calls) == 1                      # iframe не будет → один токен


@pytest.mark.asyncio
async def test_endpoint_frameable_two_distinct_tokens(users_mod, monkeypatch):
    monkeypatch.setattr(users_mod.config, "ADMIN_IMPERSONATE_FRAME_ORIGIN", ADM, raising=False)
    r = await users_mod.api_user_impersonate(306, _request({"origin": ADM}))
    assert r["frameable"] is True and r["url"] != r["url_tab"]
    assert r["url_tab"].startswith(CAB + "/impersonate/")
    keys = [k for k, _, _ in users_mod._setex_calls]
    assert len(keys) == 2 and len(set(keys)) == 2               # iframe и вкладка — разные
    assert all(v == "306" and ttl == 300 for _, v, ttl in users_mod._setex_calls)


def test_request_origin_fallback_forwarded_headers(users_mod):
    req = _request({"x-forwarded-proto": "https", "host": "www.sihavpn.site"})
    assert users_mod._request_origin(req) == ADM
    assert users_mod._request_origin(_request({"origin": "null", "host": "a.b"})) == "http://a.b"
