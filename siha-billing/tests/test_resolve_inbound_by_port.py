"""Тесты panel.xray_api._resolve_inbound_by_port — ретрай резолва inbound по порту.

Боевой баг (M4): make_exit → `create-inbound` рестартит x-ui, затем сразу
`add_bridge_client` резолвит Vision-инбаунд :10443 через panel API. Панель за nginx
на ~секунды отдаёт 502/пустой список (или коннект рвётся) → раньше `add_bridge_client`
сразу падал «не найден на панели» (боевые #2/#3), хотя inbound уже в БД. Ретрай ждёт,
пока панель поднимется. Сеть/БД не нужны — `_fetch_inbounds` мокаем, delay=0.
"""
from __future__ import annotations

import pytest

from panel import xray_api


@pytest.mark.asyncio
async def test_resolve_retries_until_inbound_appears(monkeypatch):
    """Первые 2 fetch'а пустые (панель ещё поднимается после рестарта x-ui), 3-й отдаёт
    inbound → резолвер находит его, а не сдаётся на первой пустоте."""
    calls = {"n": 0}

    async def fake_fetch(client, base_url, auth, name):
        calls["n"] += 1
        if calls["n"] < 3:
            return []
        return [{"port": 443, "id": 1}, {"port": 10443, "id": 7}]

    monkeypatch.setattr(xray_api, "_fetch_inbounds", fake_fetch)
    target = await xray_api._resolve_inbound_by_port(
        None, "http://x", {}, "node", 10443, tries=8, delay=0)
    assert target is not None and int(target["id"]) == 7
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_resolve_returns_none_after_budget(monkeypatch):
    """Панель так и не отдала inbound за все попытки → None (не виснем, не бросаем)."""
    async def empty_fetch(client, base_url, auth, name):
        return []

    monkeypatch.setattr(xray_api, "_fetch_inbounds", empty_fetch)
    target = await xray_api._resolve_inbound_by_port(
        None, "http://x", {}, "node", 10443, tries=4, delay=0)
    assert target is None


@pytest.mark.asyncio
async def test_resolve_survives_fetch_exception(monkeypatch):
    """Коннект-эксепшн в момент рестарта (панель недоступна) не фейлит резолвер, а
    ретраится; когда панель встала — находит inbound."""
    calls = {"n": 0}

    async def flaky_fetch(client, base_url, auth, name):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("connection refused")
        return [{"port": 10443, "id": 3}]

    monkeypatch.setattr(xray_api, "_fetch_inbounds", flaky_fetch)
    target = await xray_api._resolve_inbound_by_port(
        None, "http://x", {}, "node", 10443, tries=4, delay=0)
    assert target is not None and int(target["id"]) == 3


@pytest.mark.asyncio
async def test_resolve_first_hit_no_wait(monkeypatch):
    """Панель здорова — inbound найден с первой попытки, лишних fetch'ей нет."""
    calls = {"n": 0}

    async def ready_fetch(client, base_url, auth, name):
        calls["n"] += 1
        return [{"port": 10443, "id": 9}]

    monkeypatch.setattr(xray_api, "_fetch_inbounds", ready_fetch)
    target = await xray_api._resolve_inbound_by_port(
        None, "http://x", {}, "node", 10443, tries=8, delay=0)
    assert target is not None and int(target["id"]) == 9
    assert calls["n"] == 1
