"""Регресс боевого бага (сен-2026): при включении сервера в тариф в журнале ошибок

    flow sync: HTTP 200 'Something went wrong (json: cannot unmarshal string into Go struct
    field .allowedIPs of type []string)'

`clients/get` отдаёт `allowedIPs` СТРОКОЙ, а `clients/update` ждёт []string. `_v32_update_flow`
(flow sync после attach) и `toggle_client_enable` копировали ответ GET целиком
(`dict(client_obj)`) → любой update падал, сервер считался «failed» и не отдавал ссылки.

Фикс — общий `_client_update_payload`: payload по КАНОНИЧЕСКОМУ набору полей UI, без лишних
полей GET. Сеть/БД не нужны — `_v32_get`/`_fetch_inbounds`/httpx мокаем.
"""
from __future__ import annotations

import json

import pytest

from panel import xray_api

UUID = "aac45b7a-9253-413f-99dc-e0b1fa0616cc"
VISION = "xtls-rprx-vision"
GB20 = 20 * 1024 ** 3

# Ответ clients/get как на боевой панели: allowedIPs — строка, плюс поля, которых в UPDATE нет.
GET_OBJ = {
    "email": "e", "id": 777, "allowedIPs": "", "up": 123, "down": 456, "createdAt": 1,
    "updatedAt": 2, "subId": "keepsub", "password": "pw", "auth": "au", "comment": "c",
    "enable": True, "expiryTime": 0, "flow": "", "group": "", "limitIp": 2, "reset": 0,
    "security": "auto", "tgId": 0, "totalGB": GB20,
}


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"success": True}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class _FakeClient:
    def __init__(self):
        self.posted: list[dict] = []

    async def post(self, url, json=None, **kw):
        self.posted.append({"url": url, "json": json})
        return _Resp()


def _reality_inbound(inbound_id: int = 1, email: str = "e", uuid: str = UUID) -> dict:
    """VLESS+TCP+Reality inbound с уже привязанным клиентом в settings.clients[]."""
    return {
        "id": inbound_id, "protocol": "vless",
        "streamSettings": json.dumps({"network": "tcp", "security": "reality"}),
        "settings": json.dumps({"clients": [{"email": email, "id": uuid}]}),
    }


# ────────────── чистый хелпер ──────────────
def test_payload_has_no_allowedips_and_other_get_only_fields():
    p = xray_api._client_update_payload("e", dict(GET_OBJ), client_id=UUID)
    for bad in ("allowedIPs", "up", "down", "createdAt", "updatedAt"):
        assert bad not in p                       # источник ошибки и лишние поля GET исключены


def test_payload_keeps_persistent_fields_and_sets_uuid():
    """Квота/лимиты/секреты НЕ обнуляются (update не должен их сбрасывать), id — UUID-строка."""
    p = xray_api._client_update_payload("e", dict(GET_OBJ), client_id=UUID)
    assert p["id"] == UUID                        # row-id (777) → UUID-string
    assert p["totalGB"] == GB20 and p["limitIp"] == 2
    assert p["subId"] == "keepsub" and p["password"] == "pw" and p["auth"] == "au"
    assert p["comment"] == "c" and p["enable"] is True and p["email"] == "e"


def test_payload_overrides_win():
    p = xray_api._client_update_payload("e", dict(GET_OBJ), client_id=UUID,
                                        flow=VISION, enable=False)
    assert p["flow"] == VISION and p["enable"] is False


def test_payload_omits_numeric_get_id():
    """ОПАСНЫЙ кейс: clients/get отдаёт id ЧИСЛОМ (row-id 777), а UPDATE трактует тело.id
    как ЗНАЧЕНИЕ → числом перезаписался бы UUID клиента (порча ключа). Без явного client_id
    числовой id в payload НЕ попадает (fail-closed) — ключ не ломаем."""
    p = xray_api._client_update_payload("e", dict(GET_OBJ))   # id=777 (int)
    assert "id" not in p


def test_payload_uses_string_get_id_when_no_client_id():
    """Если панель отдала id СТРОКОЙ (UUID) — используем его (не теряем ключ)."""
    p = xray_api._client_update_payload("e", {"email": "e", "id": UUID})
    assert p["id"] == UUID


def test_payload_fills_missing_secrets_not_blank():
    """GET без password/auth/subId → генерим (как UI), а не шлём пустые: на 3.2.5+ панель
    пустые не регенерит, подключение ломается."""
    p = xray_api._client_update_payload("e", {"email": "e", "id": 1}, client_id=UUID)
    assert p["password"] and p["auth"] and p["subId"]
    assert p["totalGB"] == 0 and p["limitIp"] == 0 and p["security"] == "auto"


# ────────────── _v32_update_flow (боевой путь flow sync) ──────────────
@pytest.mark.asyncio
async def test_update_flow_payload_survives_allowedips_string(monkeypatch):
    async def fake_get(client, base_url, auth, email):
        return dict(GET_OBJ), [1], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, err = await xray_api._v32_update_flow(fc, "http://x", {}, "e", VISION,
                                              inbounds=[_reality_inbound()])
    assert ok is True and err == ""
    p = fc.posted[0]["json"]
    assert "allowedIPs" not in p                  # именно из-за него панель отвечала success=false
    assert p["flow"] == VISION and p["id"] == UUID
    assert p["totalGB"] == GB20 and p["limitIp"] == 2 and p["subId"] == "keepsub"


@pytest.mark.asyncio
async def test_update_flow_noop_when_flow_already_set(monkeypatch):
    """flow уже нужный → ни одного POST (сервера, где всё в порядке, update не трогает)."""
    async def fake_get(client, base_url, auth, email):
        return {**GET_OBJ, "flow": VISION}, [1], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, _ = await xray_api._v32_update_flow(fc, "http://x", {}, "e", VISION,
                                            inbounds=[_reality_inbound()])
    assert ok is True and fc.posted == []


# ────────────── _v32_sync_attachments: сценарий «включил сервер в тариф» ──────────────
@pytest.mark.asyncio
async def test_sync_attachments_flow_sync_no_longer_fails(monkeypatch):
    """Клиент на ноде есть без flow, inbound VLESS+TCP+Reality → нужен xtls-rprx-vision →
    flow sync. Раньше возвращало (False, "flow sync: HTTP 200 … allowedIPs …")."""
    async def fake_get(client, base_url, auth, email):
        return dict(GET_OBJ), [1], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, err = await xray_api._v32_sync_attachments(
        fc, "http://x", {}, "e", [1], client_uuid=UUID,
        eligible_inbounds=[_reality_inbound()], version=(3, 2, 5))
    assert ok is True, err
    assert len(fc.posted) == 1
    p = fc.posted[0]["json"]
    assert "allowedIPs" not in p and p["flow"] == VISION


# ────────────── toggle_client_enable (enable/disable-фолбэк) ──────────────
@pytest.mark.asyncio
async def test_toggle_enable_payload_survives_allowedips_string(monkeypatch):
    fc = _FakeClient()

    async def fake_client():
        return fc

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_get(client, base_url, auth, email):
        return dict(GET_OBJ), [1], ""

    async def fake_fetch(client, base_url, auth, name):
        return [_reality_inbound()]

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    monkeypatch.setattr(xray_api, "_fetch_inbounds", fake_fetch)

    ok, err = await xray_api.toggle_client_enable({"name": "nl"}, "e", False)
    assert ok is True, err
    p = fc.posted[0]["json"]
    assert "allowedIPs" not in p
    assert p["enable"] is False and p["id"] == UUID
    assert p["totalGB"] == GB20 and p["subId"] == "keepsub"


# ────────────── set_client_limits (докупка ГБ / смена тира — БЕЗ сброса трафика) ──
@pytest.mark.asyncio
async def test_set_client_limits_inplace_update_preserves_counter(monkeypatch):
    """Боевой баг: докупка ГБ / смена числа пользователей делали remove+add
    (delete+recreate) ради нового totalGB → счётчик used обнулялся. Фикс —
    set_client_limits: ОДИН clients/update с новым totalGB, прочие поля (subId/
    enable/password) сохранены → трафик НЕ сбрасывается (как in-place ротация)."""
    fc = _FakeClient()

    async def fake_client():
        return fc

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_get(client, base_url, auth, email):
        return dict(GET_OBJ), [1], ""

    async def fake_fetch(client, base_url, auth, name):
        return [_reality_inbound()]

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    monkeypatch.setattr(xray_api, "_fetch_inbounds", fake_fetch)

    new_total = 50 * 1024 ** 3
    ok, err = await xray_api.set_client_limits(
        {"name": "nl"}, "e", {"totalGB": new_total, "limitIp": 0})
    assert ok is True, err
    assert len(fc.posted) == 1                     # ровно ОДИН POST (update), не delete+add
    assert "update" in fc.posted[0]["url"]
    p = fc.posted[0]["json"]
    assert p["totalGB"] == new_total and p["limitIp"] == 0
    assert p["subId"] == "keepsub" and p["enable"] is True   # клиент не пересоздан
    assert p["id"] == UUID and "allowedIPs" not in p


@pytest.mark.asyncio
async def test_set_client_limits_noop_when_empty(monkeypatch):
    """Пустые limits → никаких HTTP (нечего менять)."""
    fc = _FakeClient()

    async def fake_client():
        return fc

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    ok, _ = await xray_api.set_client_limits({"name": "nl"}, "e", None)
    assert ok is True and fc.posted == []


@pytest.mark.asyncio
async def test_set_client_limits_absent_client_noop(monkeypatch):
    """Клиента нет на сервере → не создаём (True, 'client absent'), без POST."""
    fc = _FakeClient()

    async def fake_client():
        return fc

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_get(client, base_url, auth, email):
        return None, [], ""

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    ok, msg = await xray_api.set_client_limits({"name": "nl"}, "e", {"totalGB": 1})
    assert ok is True and fc.posted == []


# ────────── «record not found» на clients/get = клиента на ноде нет ──────────
# Боевой ноя-2026: три `disable` висели DEAD в админке с ошибкой
# «get: HTTP 200 'Obtain (record not found)'». Клиента на тех нодах и не было
# (подписка туда не назначена), а код считал ответ панели ошибкой → 20 попыток
# → dead-letter навсегда. Выключать нечего ⇒ операция выполнена.
@pytest.mark.parametrize("enable", [False, True])
@pytest.mark.asyncio
async def test_toggle_record_not_found_is_success(monkeypatch, enable):
    fc = _FakeClient()

    async def fake_client():
        return fc

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_get(client, base_url, auth, email):
        return None, [], "HTTP 200 'Obtain (record not found)'"

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)

    ok, msg = await xray_api.toggle_client_enable({"name": "nl"}, "e", enable)
    assert ok is True and msg == "client absent"
    assert fc.posted == []


@pytest.mark.asyncio
async def test_toggle_network_error_still_fails(monkeypatch):
    """Сеть/5xx/auth — клиент мог быть живым: это РЕАЛЬНАЯ ошибка, повторяем."""
    fc = _FakeClient()

    async def fake_client():
        return fc

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_get(client, base_url, auth, email):
        return None, [], "ConnectTimeout: "

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)

    ok, msg = await xray_api.toggle_client_enable({"name": "nl"}, "e", False)
    assert ok is False and "ConnectTimeout" in msg
    assert fc.posted == []
