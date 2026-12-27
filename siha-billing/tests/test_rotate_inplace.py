"""Тесты in-place ротации ключа (SUB_ROTATE_INPLACE):
  • `_rotate_propagated` — новый UUID реально прописан в settings.clients нод, а старый снят;
  • `_v32_rotate_credentials` — сборка payload update: id→новый, password/auth заново,
    totalGB/subId/limitIp сохранены.

Цель: «обновить ключ» ОТЗЫВАЕТ старый ключ (UUID+password+auth), но НЕ сбрасывает трафик
(счётчик на панели привязан к email, email при ротации не меняется → in-place update его не
трогает, в отличие от delete+recreate). Сеть/БД не нужны — `_v32_get`/httpx мокаем.
"""
from __future__ import annotations

import json

import pytest

from panel import xray_api

OLD = "old-uuid-1111"
NEW = "new-uuid-2222"


def _inb(clients):
    return {"id": 1, "settings": json.dumps({"clients": clients})}


# ────────────── _rotate_propagated ──────────────
def test_propagated_new_in_old_out():
    assert xray_api._rotate_propagated([_inb([{"id": NEW, "email": "e"}])], NEW, OLD) is True


def test_not_propagated_old_still_present():
    inbs = [_inb([{"id": NEW, "email": "e"}]), _inb([{"id": OLD, "email": "e"}])]
    assert xray_api._rotate_propagated(inbs, NEW, OLD) is False   # старый остался → откат


def test_not_propagated_new_absent():
    assert xray_api._rotate_propagated([_inb([{"id": OLD, "email": "e"}])], NEW, OLD) is False


def test_propagated_multi_inbound_new_somewhere_old_nowhere():
    inbs = [_inb([{"id": NEW, "email": "e"}]), _inb([{"id": "other", "email": "x"}])]
    assert xray_api._rotate_propagated(inbs, NEW, OLD) is True


def test_hysteria_empty_id_ignored():
    """Hysteria-клиент id='' штатно — не путаем ни с новым, ни со старым UUID."""
    inbs = [_inb([{"id": NEW, "email": "e"}, {"id": "", "email": "hyst"}])]
    assert xray_api._rotate_propagated(inbs, NEW, OLD) is True


# ────────────── _v32_rotate_credentials ──────────────
class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {"success": True}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class _FakeClient:
    def __init__(self):
        self.posted = []

    async def post(self, url, json=None, **kw):
        self.posted.append({"url": url, "json": json})
        return _Resp()


@pytest.mark.asyncio
async def test_rotate_creds_sets_uuid_regen_secrets_keeps_rest(monkeypatch):
    """id→новый, password/auth перегенерены, totalGB/subId/limitIp/enable/email сохранены."""
    current = {"email": "e", "id": 777, "password": "oldpw", "auth": "oldauth",
               "subId": "keepsub", "totalGB": 20 * 1024 ** 3, "limitIp": 0,
               "enable": True, "expiryTime": 0, "flow": "xtls-rprx-vision"}

    async def fake_get(client, base_url, auth, email):
        return dict(current), [1, 2], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, _msg = await xray_api._v32_rotate_credentials(fc, "http://x", {}, "e", NEW)
    assert ok is True
    p = fc.posted[0]["json"]
    assert p["id"] == NEW                    # новый UUID — отзыв VLESS/VMess
    assert p["password"] != "oldpw"          # Trojan перегенерён
    assert p["auth"] != "oldauth"            # Hysteria2 перегенерён
    assert p["subId"] == "keepsub"           # subId не трогаем
    assert p["totalGB"] == 20 * 1024 ** 3    # КВОТА СОХРАНЕНА (не сброс)
    assert p["email"] == "e" and p["enable"] is True


@pytest.mark.asyncio
async def test_rotate_creds_drops_allowedips_string(monkeypatch):
    """Регресс боевого бага: GET отдаёт allowedIPs СТРОКОЙ, а UPDATE ждёт []string. Payload
    строим по каноническому набору полей → allowedIPs в нём нет → нет «cannot unmarshal string
    into Go struct field .allowedIPs of type []string». Сохраняемые поля не теряются."""
    current = {"email": "e", "id": 5, "allowedIPs": "", "totalGB": 10, "subId": "s",
               "flow": "xtls-rprx-vision", "limitIp": 2}

    async def fake_get(client, base_url, auth, email):
        return dict(current), [1], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, _ = await xray_api._v32_rotate_credentials(fc, "http://x", {}, "e", NEW)
    assert ok is True
    p = fc.posted[0]["json"]
    assert "allowedIPs" not in p                    # источник ошибки исключён
    assert p["id"] == NEW and p["totalGB"] == 10    # квота сохранена
    assert p["subId"] == "s" and p["flow"] == "xtls-rprx-vision" and p["limitIp"] == 2


@pytest.mark.asyncio
async def test_rotate_creds_no_client_no_post(monkeypatch):
    """Клиента нет (clients/get=None) → (False, …) и НИ ОДНОГО POST (вызывающий → recreate)."""
    async def fake_get(client, base_url, auth, email):
        return None, [], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, _msg = await xray_api._v32_rotate_credentials(fc, "http://x", {}, "e", NEW)
    assert ok is False and fc.posted == []


@pytest.mark.asyncio
async def test_rotate_creds_keep_secrets_when_flag_off(monkeypatch):
    """rotate_secrets=False → меняем только UUID, password/auth не трогаем."""
    current = {"email": "e", "id": 1, "password": "oldpw", "auth": "oldauth"}

    async def fake_get(client, base_url, auth, email):
        return dict(current), [1], ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    fc = _FakeClient()
    ok, _ = await xray_api._v32_rotate_credentials(
        fc, "http://x", {}, "e", NEW, rotate_secrets=False)
    p = fc.posted[0]["json"]
    assert p["id"] == NEW and p["password"] == "oldpw" and p["auth"] == "oldauth"
