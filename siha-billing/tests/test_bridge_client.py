"""Тесты panel.xray_api.add_bridge_client — провижн мостового/lifeline-клиента через
API КЛИЕНТ-СУЩНОСТЕЙ панели (`/panel/api/clients/*`).

Боевой баг (nl#4): un-smear (снятие «размазанного» lifeline с чужих инбаундов) звался
через легаси `/panel/api/inbounds/{id}/delClient/{uuid}` — на этой панели он **404**, поэтому
un-smear молча не срабатывал, а `clients/add` падал «email already in use». Плюс идемпотентность
считалась по `clientStats`/`settings` (панель их синтезирует → врут: Amsterdam репортил «есть»,
а сущности в панели не было → клиент не виден).

Фикс: источник правды — клиент-СУЩНОСТЬ (`clients/get`); если привязана не ровно к целевому
inbound'у — сносим целиком (`clients/del`, снимает со ВСЕХ инбаундов) и создаём начисто.
Сеть/БД не нужны — `_v32_get`/`_v32_delete`/`_bridge_clients_add`/резолв мокаем.
"""
from __future__ import annotations

import pytest

from panel import xray_api

SRV = {"name": "nl4", "host": "1.2.3.4"}
KEEP_ID = 8
UUID = "aac45b7a-9253-413f-99dc-e0b1fa0616cc"


@pytest.fixture
def patched(monkeypatch):
    """Мокаем окружение add_bridge_client; возвращаем журнал вызовов del/add."""
    calls: dict = {"del": [], "add": []}

    async def fake_client():
        return object()

    async def fake_auth(client, server):
        return {"headers": {}}

    async def fake_resolve(client, base_url, auth, name, port, **kw):
        return {"id": KEEP_ID, "port": port}

    async def fake_del(client, base_url, auth, email):
        calls["del"].append(email)
        return True, ""

    async def fake_add(client, base_url, auth, inbound_id, uuid, email, flow, srv_name="?"):
        calls["add"].append({"inbound_id": int(inbound_id), "uuid": uuid,
                             "email": email, "flow": flow})
        return True, ""

    monkeypatch.setattr(xray_api.http_client, "get_xray_client", fake_client)
    monkeypatch.setattr(xray_api, "get_auth_kwargs", fake_auth)
    monkeypatch.setattr(xray_api, "_base_url", lambda s: "http://x")
    monkeypatch.setattr(xray_api, "_resolve_inbound_by_port", fake_resolve)
    monkeypatch.setattr(xray_api, "_v32_delete", fake_del)
    monkeypatch.setattr(xray_api, "_bridge_clients_add", fake_add)
    return calls


def _set_get(monkeypatch, obj, ids, err=""):
    async def fake_get(client, base_url, auth, email):
        return obj, list(ids), err
    monkeypatch.setattr(xray_api, "_v32_get", fake_get)


@pytest.mark.asyncio
async def test_entity_absent_del_then_adds(patched, monkeypatch):
    """Сущности нет → всё равно СНОСИМ по email (best-effort, чистит возможный orphan
    ct/settings без сущности) и создаём на целевом inbound'е."""
    _set_get(monkeypatch, None, [])
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True
    assert patched["del"] == ["lifeline"]                       # pre-add clients/del
    assert patched["add"] == [{"inbound_id": KEEP_ID, "uuid": UUID, "email": "lifeline", "flow": ""}]


@pytest.mark.asyncio
async def test_entity_exactly_on_target_is_noop(patched, monkeypatch):
    """Сущность привязана РОВНО к целевому inbound'у → «exists», ни delete, ни add."""
    _set_get(monkeypatch, {"email": "lifeline"}, [KEEP_ID])
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True and msg == "exists"
    assert patched["del"] == [] and patched["add"] == []


@pytest.mark.asyncio
async def test_smeared_on_others_del_then_add(patched, monkeypatch):
    """Боевой nl#4: сущность размазана на обычные инбаунды [2,3,4,5,6] (НЕ на целевом 8) →
    сносим целиком clients/del и создаём начисто на 8."""
    _set_get(monkeypatch, {"email": "lifeline"}, [2, 3, 4, 5, 6])
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True
    assert patched["del"] == ["lifeline"]                       # снесли сущность целиком
    assert patched["add"] == [{"inbound_id": KEEP_ID, "uuid": UUID, "email": "lifeline", "flow": ""}]


@pytest.mark.asyncio
async def test_target_plus_extra_is_not_exists(patched, monkeypatch):
    """Привязана к целевому И к лишнему ([8,2]) → это НЕ «ровно на целевом» → del+add."""
    _set_get(monkeypatch, {"email": "lifeline"}, [KEEP_ID, 2])
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True
    assert patched["del"] == ["lifeline"]
    assert len(patched["add"]) == 1


@pytest.mark.asyncio
async def test_add_dup_triggers_del_and_retry(patched, monkeypatch):
    """Страховка: clients/get не показал сущность (None), но clients/add упал «email already
    in use» (гонка/рассинхрон) → сносим clients/del и повторяем add один раз → успех."""
    _set_get(monkeypatch, None, [])
    seq = {"n": 0}

    async def flaky_add(client, base_url, auth, inbound_id, uuid, email, flow, srv_name="?"):
        seq["n"] += 1
        patched["add"].append({"inbound_id": int(inbound_id), "email": email})
        if seq["n"] == 1:
            return False, "HTTP 200 'Something went wrong (email already in use: lifeline\\n)'"
        return True, ""

    monkeypatch.setattr(xray_api, "_bridge_clients_add", flaky_add)
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True
    assert patched["del"] == ["lifeline", "lifeline"]   # pre-add + после «in use»
    assert seq["n"] == 2                                # add вызван дважды (дубль, затем успех)


@pytest.mark.asyncio
async def test_add_missing_record_triggers_del_and_retry(patched, monkeypatch):
    """Боевой Amsterdam: сущности нет (clients/get='record not found'), но в БД остался
    orphan ct/settings → первый clients/add падает «record not found» → clients/del +
    повтор add → успех."""
    _set_get(monkeypatch, None, [], err="HTTP 200 'Obtain (record not found)'")
    seq = {"n": 0}

    async def flaky_add(client, base_url, auth, inbound_id, uuid, email, flow, srv_name="?"):
        seq["n"] += 1
        if seq["n"] == 1:
            return False, "HTTP 200 'Something went wrong (record not found)'"
        return True, ""

    monkeypatch.setattr(xray_api, "_bridge_clients_add", flaky_add)
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is True
    assert patched["del"] == ["lifeline", "lifeline"]   # pre-add + после «record not found»
    assert seq["n"] == 2


@pytest.mark.asyncio
async def test_add_fails_non_recoverable_no_retry(patched, monkeypatch):
    """Ошибка add НЕ про дубль/record-not-found (напр. 500) → НЕ ретраим (pre-add del
    уже был), возвращаем ошибку."""
    _set_get(monkeypatch, None, [])
    seq = {"n": 0}

    async def failing_add(client, base_url, auth, inbound_id, uuid, email, flow, srv_name="?"):
        seq["n"] += 1
        return False, "HTTP 500 'boom'"

    monkeypatch.setattr(xray_api, "_bridge_clients_add", failing_add)
    ok, msg = await xray_api.add_bridge_client(SRV, port=10007, uuid=UUID, email="lifeline", flow="")
    assert ok is False and "boom" in msg
    assert patched["del"] == ["lifeline"]        # только pre-add del, без ретрая
    assert seq["n"] == 1                          # add вызван один раз


@pytest.mark.asyncio
async def test_bridge_vision_forces_flow(patched, monkeypatch):
    """make_exit-путь: flow форсируется в add (xtls-rprx-vision), email по умолчанию."""
    _set_get(monkeypatch, None, [])
    ok, _ = await xray_api.add_bridge_client(SRV, port=10443, uuid=UUID)  # дефолты
    assert ok is True
    assert patched["add"][0]["flow"] == "xtls-rprx-vision"
    assert patched["add"][0]["email"] == "bridge-vision"


# ────────────── _looks_like_dup_email ──────────────
@pytest.mark.parametrize("msg", [
    "HTTP 200 'Something went wrong (email already in use: lifeline\\n)'",
    "duplicate email",
    "Email already in use",
    "... in use",
])
def test_looks_like_dup_email_true(msg):
    assert xray_api._looks_like_dup_email(msg) is True


@pytest.mark.parametrize("msg", ["HTTP 500 'boom'", "timeout", "", "not found"])
def test_looks_like_dup_email_false(msg):
    assert xray_api._looks_like_dup_email(msg) is False


# ────────────── _looks_like_missing_record ──────────────
@pytest.mark.parametrize("msg", [
    "HTTP 200 'Something went wrong (record not found)'",
    "Obtain (record not found)",
])
def test_looks_like_missing_record_true(msg):
    assert xray_api._looks_like_missing_record(msg) is True


@pytest.mark.parametrize("msg", ["HTTP 500 'boom'", "email already in use", ""])
def test_looks_like_missing_record_false(msg):
    assert xray_api._looks_like_missing_record(msg) is False


# ────────────── _v32_detach идемпотентен на «record not found» ──────────────
class _FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, resp):
        self._resp = resp
        self.calls = 0

    async def post(self, url, **kw):
        self.calls += 1
        return self._resp


@pytest.mark.asyncio
async def test_v32_detach_record_not_found_is_success():
    """detach ИДЕМПОТЕНТЕН: панель вернула success=false «record not found» (клиента в
    этих инбаундах и так нет — тест/служебные входы origin) → ok=True, НЕ фатал. Иначе
    _v32_sync_attachments ронял get_origin_exit_links → биллинг откатывался на plain и
    НЕ выдавал авто-дубли (боевой ноя-2026)."""
    resp = _FakeResp(200, {"success": False, "msg": "Something went wrong (record not found)"})
    client = _FakeClient(resp)
    ok, err = await xray_api._v32_detach(client, "http://x", {}, "USR_AB12", [2, 3])
    assert ok is True and err == ""


@pytest.mark.asyncio
async def test_v32_detach_real_error_stays_fatal():
    """Прочие ошибки detach остаются фатальными (не глушим всё подряд)."""
    resp = _FakeResp(200, {"success": False, "msg": "boom"})
    client = _FakeClient(resp)
    ok, err = await xray_api._v32_detach(client, "http://x", {}, "USR_AB12", [2])
    assert ok is False and "boom" in err


@pytest.mark.asyncio
async def test_v32_detach_empty_is_noop():
    """Пустой список инбаундов → success без обращения к панели."""
    client = _FakeClient(_FakeResp(200, {"success": True}))
    ok, err = await xray_api._v32_detach(client, "http://x", {}, "USR_AB12", [])
    assert ok is True and client.calls == 0
