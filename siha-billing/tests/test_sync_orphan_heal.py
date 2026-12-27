"""Регресс боевого бага (ноя-2026, HostVDS-Finland, панель 3.11.0): в журнале ошибок

    Не удалось синхронизировать привязки клиента (v3.2)
    HTTP 200 'Something went wrong (email already in use: 50761C0_5CB6)'

`clients/get` клиента НЕ видит (record not found), а `clients/add` спотыкается об остатки по
email (orphan `client_traffics`/`settings` без сущности) → устройство НАВСЕГДА без этой ноды
в подписке. Фикс: `_v32_sync_attachments` сносит остатки `clients/del` и повторяет add ОДИН
раз — только когда get ТОЧНО сказал «нет» (при сетевой/5xx/401-ошибке get клиент мог быть
живым: del обнулил бы его счётчик трафика — квоту обхода). Сеть не нужна — вызовы панели мокаем.
"""
from __future__ import annotations

import pytest

from panel import xray_api

DUP = "HTTP 200 'Something went wrong (email already in use: 50761C0_5CB6\\n)'"
NOT_FOUND = "HTTP 200 'record not found'"


def _patch(monkeypatch, *, get_err: str, add_results: list[tuple[bool, str]]) -> dict:
    calls = {"add": 0, "del": 0}

    async def fake_get(client, base_url, auth, email):
        return None, [], get_err

    async def fake_add(client, base_url, auth, email, ids, **kw):
        res = add_results[calls["add"]]
        calls["add"] += 1
        return res

    async def fake_del(client, base_url, auth, email):
        calls["del"] += 1
        return True, ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    monkeypatch.setattr(xray_api, "_v32_add", fake_add)
    monkeypatch.setattr(xray_api, "_v32_delete", fake_del)
    return calls


async def _sync(email: str = "50761C0_5CB6"):
    return await xray_api._v32_sync_attachments(None, "http://x", {}, email, [7])


@pytest.mark.asyncio
async def test_orphan_dup_email_heals_with_del_and_retry(monkeypatch):
    calls = _patch(monkeypatch, get_err=NOT_FOUND, add_results=[(False, DUP), (True, "")])
    ok, err = await _sync()
    assert ok is True and err == ""
    assert calls == {"add": 2, "del": 1}


@pytest.mark.asyncio
async def test_no_heal_when_get_failed_transport(monkeypatch):
    # get упал по сети → клиент мог быть живым: НЕ сносим (счётчик трафика). Перечитать
    # пробуем (см. ниже), но здесь get и со второго раза не видит → честная ошибка.
    calls = _patch(monkeypatch, get_err="ConnectTimeout: ", add_results=[(False, DUP)])
    ok, err = await _sync()
    assert ok is False and "already in use" in err
    assert calls == {"add": 1, "del": 0}


# ────────────── дубль email при НЕясном get: перечитать, а не отказать ──────────────
@pytest.mark.asyncio
async def test_dup_email_rereads_entity_and_syncs(monkeypatch):
    """Боевой NL ноя-2026: get упал сетью → пошли создавать → «email already in use».
    Сущность ЖИВА: перечитываем и привязываем обычным attach — БЕЗ clients/del
    (он обнулил бы трафик живого клиента) и без ошибки в журнале."""
    calls = {"get": 0, "add": 0, "del": 0, "attach": []}

    async def fake_get(client, base_url, auth, email):
        calls["get"] += 1
        if calls["get"] == 1:
            return None, [], "ReadTimeout: "          # первый раз не увидели
        return {"email": email}, [3], ""              # на самом деле клиент есть

    async def fake_add(client, base_url, auth, email, ids, **kw):
        calls["add"] += 1
        return False, DUP

    async def fake_del(client, base_url, auth, email):
        calls["del"] += 1
        return True, ""

    async def fake_attach(client, base_url, auth, email, ids):
        calls["attach"] = ids
        return True, ""

    async def fake_detach(client, base_url, auth, email, ids):
        calls["detach"] = ids
        return True, ""

    monkeypatch.setattr(xray_api, "_v32_get", fake_get)
    monkeypatch.setattr(xray_api, "_v32_add", fake_add)
    monkeypatch.setattr(xray_api, "_v32_delete", fake_del)
    monkeypatch.setattr(xray_api, "_v32_attach", fake_attach)
    monkeypatch.setattr(xray_api, "_v32_detach", fake_detach)
    ok, err = await xray_api._v32_sync_attachments(None, "http://x", {}, "6727982_C91F", [7])
    assert ok is True and err == ""
    assert calls["del"] == 0                           # живого НЕ сносим
    assert calls["attach"] == [7]                      # привязали недостающий инбаунд
    assert calls["detach"] == [3]                      # и сняли лишний — обычная синхронизация


def test_dup_email_recheck_pure():
    assert xray_api.dup_email_recheck("ReadTimeout: ", DUP)             # get неясен + дубль
    assert xray_api.dup_email_recheck("HTTP 401 ''", DUP)
    assert not xray_api.dup_email_recheck(NOT_FOUND, DUP)               # get: точно нет → heal
    assert not xray_api.dup_email_recheck("", DUP)                      # ответ без client → heal
    assert not xray_api.dup_email_recheck("ReadTimeout: ", "HTTP 500 'boom'")  # не про дубль


@pytest.mark.asyncio
async def test_fresh_client_added_without_del(monkeypatch):
    calls = _patch(monkeypatch, get_err=NOT_FOUND, add_results=[(True, "")])
    ok, _ = await _sync()
    assert ok is True and calls == {"add": 1, "del": 0}


@pytest.mark.asyncio
async def test_heal_retry_still_fails_reports_context(monkeypatch):
    calls = _patch(monkeypatch, get_err="", add_results=[(False, DUP), (False, DUP)])
    ok, err = await _sync()
    assert ok is False and "после очистки остатков" in err
    assert calls == {"add": 2, "del": 1}


@pytest.mark.asyncio
async def test_other_add_error_not_healed(monkeypatch):
    calls = _patch(monkeypatch, get_err=NOT_FOUND, add_results=[(False, "HTTP 500 'boom'")])
    ok, _ = await _sync()
    assert ok is False and calls == {"add": 1, "del": 0}


def test_orphan_heal_allowed_pure():
    assert xray_api._orphan_heal_allowed(NOT_FOUND, DUP)
    assert xray_api._orphan_heal_allowed("", DUP)                       # get: ответ без client
    assert xray_api._orphan_heal_allowed(NOT_FOUND, NOT_FOUND)          # add: «record not found»
    assert not xray_api._orphan_heal_allowed("ReadTimeout: x", DUP)     # get по сети — не «нет»
    assert not xray_api._orphan_heal_allowed("HTTP 401 ''", DUP)        # get без авторизации
    assert not xray_api._orphan_heal_allowed(NOT_FOUND, "HTTP 500 'boom'")
