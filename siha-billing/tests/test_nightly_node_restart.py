"""Ночной профилактический рестарт x-ui на нодах (`node_orchestrator.restart_nodes_nightly`).

Зачем: панель 3x-ui изредка тихо деградирует (отвечает «record not found» на живых
клиентов) и лечится рестартом — ночью чиним заранее, до жалоб в поддержку. Рестартим
ТОЛЬКО x-ui (не сервер целиком) и ПО ОЧЕРЕДИ с паузой: одновременный рестарт всех нод
оборвал бы VPN у всех клиентов разом. SSH/БД мокаются.
"""
from __future__ import annotations

import pytest

from stores import node_orchestrator as no


def _srv(i, *, active=True, host="1.2.3.4"):
    return {"id": i, "name": f"n{i}", "is_active": active, "host": host}


# ────────────── чистый план ──────────────
def test_plan_takes_only_active_with_address_sorted():
    plan = no.nightly_restart_plan([_srv(3), _srv(1), _srv(2, active=False), _srv(4, host="")])
    assert [s["id"] for s in plan] == [1, 3]        # выключенная и безадресная — мимо


def test_plan_empty_is_safe():
    assert no.nightly_restart_plan([]) == []
    assert no.nightly_restart_plan(None) == []


# ────────────── боевой путь ──────────────
class _Res:
    def __init__(self, ok=True, error=None):
        self.ok, self.error, self.data = ok, error, {}


@pytest.fixture
def env(monkeypatch):
    # Older pytest restores __getattr__ values as persistent instance attributes.
    # Patch a dedicated fixture object, never the request-scoped settings proxy.
    from types import SimpleNamespace
    monkeypatch.setattr(no, "config", SimpleNamespace())
    state = {"calls": [], "sleeps": [], "servers": [_srv(1), _srv(2), _srv(3, active=False)]}

    class _Acq:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    async def fake_pool():
        import types
        return types.SimpleNamespace(acquire=lambda: _Acq())

    async def fake_list(conn):
        return state["servers"]

    async def fake_run(server, verb, *a, **kw):
        state["calls"].append((server["id"], verb))
        return _Res()

    async def fake_sleep(sec):
        state["sleeps"].append(sec)

    monkeypatch.setattr(no.db, "get_pool", fake_pool)
    monkeypatch.setattr(no.server_store, "list_servers", fake_list)
    monkeypatch.setattr(no.node_ssh, "run", fake_run)
    monkeypatch.setattr(no.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_ENABLED", True, raising=False)
    monkeypatch.setattr(no.config, "NODE_SSH_ENABLED", True, raising=False)
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_GAP_SEC", 60, raising=False)
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_WINDOW_MIN", 60, raising=False)
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_LEAD_SEC", 60, raising=False)
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_TAIL_SEC", 300, raising=False)
    monkeypatch.setattr(no.config, "NODE_SSH_TIMEOUT", 40, raising=False)

    async def fake_set_maint(ttl):
        state["maint"].append(int(ttl))
        return True

    from stores import node_runtime as sub_cache
    state["maint"] = []
    monkeypatch.setattr(sub_cache, "set_maintenance", fake_set_maint)
    return state


@pytest.mark.asyncio
async def test_restarts_only_xui_one_by_one_with_gap(env):
    res = await no.restart_nodes_nightly()
    assert res["ok"] is True and res["restarted"] == 2
    assert env["calls"] == [(1, "restart-xui"), (2, "restart-xui")]   # x-ui, не reboot
    # 60 — «тишина» до первой группы, 60 — пауза между группами; после последней нет
    assert env["sleeps"] == [60, 60]


@pytest.mark.asyncio
async def test_disabled_by_default_flag(env, monkeypatch):
    monkeypatch.setattr(no.config, "NODE_NIGHTLY_RESTART_ENABLED", False, raising=False)
    res = await no.restart_nodes_nightly()
    assert res["skipped"] == "disabled" and env["calls"] == []


@pytest.mark.asyncio
async def test_requires_ssh_enabled(env, monkeypatch):
    monkeypatch.setattr(no.config, "NODE_SSH_ENABLED", False, raising=False)
    res = await no.restart_nodes_nightly()
    assert res["ok"] is False and env["calls"] == []


@pytest.mark.asyncio
async def test_one_bad_node_does_not_stop_others(env, monkeypatch):
    async def fake_run(server, verb, *a, **kw):
        env["calls"].append((server["id"], verb))
        if server["id"] == 1:
            raise OSError("ssh refused")
        return _Res()
    monkeypatch.setattr(no.node_ssh, "run", fake_run)
    res = await no.restart_nodes_nightly()
    assert res["restarted"] == 1 and res["failed"] == 1 and res["ok"] is False
    assert [c[0] for c in env["calls"]] == [1, 2]


@pytest.mark.asyncio
async def test_timeout_is_reported_per_node(env, monkeypatch):
    async def fake_run(server, verb, *a, **kw):
        raise TimeoutError
    monkeypatch.setattr(no.node_ssh, "run", fake_run)
    res = await no.restart_nodes_nightly()
    assert res["failed"] == 2
    assert all("таймаут" in (r.get("error") or "") for r in res["results"])


@pytest.mark.asyncio
async def test_results_carry_duration_to_spot_slow_node(env):
    """Время рестарта каждой ноды — чтобы видеть «эта тянется минутами», не заходя на неё."""
    res = await no.restart_nodes_nightly()
    assert all(isinstance(r["took_s"], float) for r in res["results"])

# ────────────── группы: весь прогон влезает в окно ──────────────
@pytest.mark.parametrize("n,gap,window,want", [
    (7,  60, 3600, 1),      # 7 нод при часовом окне — по одной (минимальный обрыв)
    (80, 60, 3600, 2),      # 80 нод по одной = 80 минут → по двое, 40 минут
    (200, 60, 3600, 4),
    (0,  60, 3600, 1),
    (5,  60, 0,    5),      # окно не задано → одна группа, не делим на 0
])
def test_restart_wave_size(n, gap, window, want):
    assert no.restart_wave_size(n, gap_sec=gap, window_sec=window) == want


def test_restart_wave_size_keeps_run_inside_window():
    """Свойство: при любом числе нод прогон не длиннее окна."""
    for n in (1, 7, 59, 61, 80, 500):
        size = no.restart_wave_size(n, gap_sec=60, window_sec=3600)
        waves = -(-n // size)
        assert (waves - 1) * 60 <= 3600


def test_restart_waves_splits_in_order():
    plan = [{"id": i} for i in range(1, 6)]
    assert [[x["id"] for x in w] for w in no.restart_waves(plan, 2)] == [[1, 2], [3, 4], [5]]
    assert no.restart_waves([], 3) == []
    assert len(no.restart_waves(plan, 0)) == 5          # size<1 → по одной, не падаем


# ────────────── окно обслуживания /sub ──────────────
@pytest.mark.parametrize("waves,want", [
    (0, 360),                      # нечего рестартить → только lead+tail
    (1, 60 + 40 + 300),            # одна группа: lead + время группы + tail
    (3, 60 + 120 + 40 + 300),      # 2 паузы между 3 группами
])
def test_maintenance_ttl(waves, want):
    assert no.maintenance_ttl_sec(waves, gap_sec=60, lead_sec=60, tail_sec=300,
                                  per_node_sec=40) == want


@pytest.mark.asyncio
async def test_cache_window_opens_before_and_closes_after(env):
    """Минута «тишины» ДО первого рестарта и 5 минут ПОСЛЕ последнего — всё это время
    /sub отдаёт last-good и не ходит к перезапускающимся панелям."""
    res = await no.restart_nodes_nightly()
    assert env["maint"][0] >= 60 + 300                 # окно открыли заранее, с запасом
    assert env["maint"][-1] == 300                     # в конце оставили ровно хвост
    assert env["sleeps"][0] == 60                      # lead прошёл ДО первого рестарта
    assert res["waves"] == 2 and res["wave_size"] == 1


@pytest.mark.asyncio
async def test_cache_window_closed_even_if_run_breaks(env, monkeypatch):
    """Прогон упал посреди — окно всё равно сворачивается до хвоста (не висит час)."""
    async def boom(*a, **kw):
        for task in a:
            task.close()
        raise RuntimeError("gather boom")
    monkeypatch.setattr(no.asyncio, "gather", boom)
    with pytest.raises(RuntimeError):
        await no.restart_nodes_nightly()
    assert env["maint"][-1] == 300
