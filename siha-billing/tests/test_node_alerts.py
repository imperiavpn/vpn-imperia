"""Алерт о ТИХОЙ деградации панели 3x-ui (`stores/node_alerts`) — тест=бой.

Боевой кейс (origin-нода, лечилось рестартом): панель отвечает `HTTP 200, success=false,
msg="Obtain (record not found)"` на СУЩЕСТВУЮЩИХ клиентов → /sub молча отдаёт подписку
без подключений этой ноды, а в коде был только `log.warning`. Теперь порог по РАЗНЫМ
клиентам за окно → алерт владельцу с троттлом на сервер. Redis/Telegram мокаются.
"""
from __future__ import annotations

import pytest

from panel import xray_api
from stores import node_alerts as na

SRV = {"id": 7, "name": "VDSina-Origin-ru-1", "is_origin": True}
ERR = "HTTP 200 'Obtain (record not found)'"


# ────────────── чистые функции ──────────────
@pytest.mark.parametrize("err,want", [
    (ERR, True),
    ("record not found", True),
    ("HTTP 200 'Obtain (RECORD NOT FOUND)'", True),
    ("ConnectTimeout: ", False),          # недоступность — другой симптом
    ("HTTP 401 ''", False),
    ("", False), (None, False),
])
def test_is_degraded(err, want):
    assert na.is_degraded(err) is want


def test_format_alert_has_facts_and_escapes():
    t = na.format_alert(server_name="NL<1>", is_origin=False, err="<b>x</b> record not found",
                        clients=3, window_min=5)
    assert "теряет клиентов" in t and "(exit)" in t
    assert "NL&lt;1&gt;" in t and "<b>x</b>" not in t      # внешнее экранировано
    assert "за 5 мин" in t and ">3<" in t
    assert "systemctl restart x-ui" in t                   # подсказка по починке


def test_format_alert_marks_origin():
    assert "(origin)" in na.format_alert(server_name="o", is_origin=True, err=ERR,
                                         clients=3, window_min=5)


# ────────────── боевой путь ──────────────
class FakeRedis:
    def __init__(self):
        self.sets: dict[str, set] = {}
        self.kv: dict[str, str] = {}

    async def sadd(self, k, v):
        self.sets.setdefault(k, set()).add(v)
        return 1

    async def expire(self, k, ttl):
        return True

    async def scard(self, k):
        return len(self.sets.get(k, ()))

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True


@pytest.fixture
def env(monkeypatch):
    fr, sent = FakeRedis(), []

    async def fake_redis():
        return fr

    async def fake_alert(text, thread_id=0):
        sent.append(text)
        return True

    from stores import notifications
    monkeypatch.setattr(na.redis_store, "get_redis", fake_redis)
    monkeypatch.setattr(notifications, "notify_admin_alert", fake_alert)
    monkeypatch.setattr(na.config, "PANEL_DEGRADED_ALERT_ENABLED", True, raising=False)
    monkeypatch.setattr(na.config, "PANEL_DEGRADED_MIN_CLIENTS", 3, raising=False)
    monkeypatch.setattr(na.config, "PANEL_DEGRADED_WINDOW_MIN", 5, raising=False)
    monkeypatch.setattr(na.config, "PANEL_DEGRADED_THROTTLE_MIN", 15, raising=False)
    return {"redis": fr, "sent": sent}


@pytest.mark.asyncio
async def test_alerts_only_after_three_distinct_clients(env):
    assert await na.note_link_failure(SRV, "A1_B2", ERR) is False
    assert await na.note_link_failure(SRV, "A1_B2", ERR) is False   # тот же клиент — не считаем
    assert await na.note_link_failure(SRV, "C3_D4", ERR) is False
    assert await na.note_link_failure(SRV, "E5_F6", ERR) is True    # третий РАЗНЫЙ → алерт
    assert len(env["sent"]) == 1 and "VDSina-Origin-ru-1" in env["sent"][0]
    assert "(origin)" in env["sent"][0] and "за 5 мин" in env["sent"][0]


@pytest.mark.asyncio
async def test_throttled_per_server(env):
    for em in ("a", "b", "c", "d", "e"):
        await na.note_link_failure(SRV, em, ERR)
    assert len(env["sent"]) == 1                                    # повтор в окне — молчим


@pytest.mark.asyncio
async def test_counters_are_per_server(env):
    other = {"id": 9, "name": "NL-2", "is_origin": False}
    for em in ("a", "b"):
        await na.note_link_failure(SRV, em, ERR)
        await na.note_link_failure(other, em, ERR)
    assert env["sent"] == []                                        # по 2 клиента на сервер
    assert await na.note_link_failure(other, "c", ERR) is True
    assert "NL-2" in env["sent"][0] and "(exit)" in env["sent"][0]


@pytest.mark.asyncio
async def test_non_degraded_error_ignored(env):
    for em in ("a", "b", "c", "d"):
        assert await na.note_link_failure(SRV, em, "ConnectTimeout: ") is False
    assert env["sent"] == [] and env["redis"].sets == {}


@pytest.mark.asyncio
async def test_disabled_flag(env, monkeypatch):
    monkeypatch.setattr(na.config, "PANEL_DEGRADED_ALERT_ENABLED", False, raising=False)
    for em in ("a", "b", "c"):
        assert await na.note_link_failure(SRV, em, ERR) is False
    assert env["sent"] == []


@pytest.mark.asyncio
async def test_redis_down_never_breaks_sub(env, monkeypatch):
    async def boom():
        raise ConnectionError("redis down")
    monkeypatch.setattr(na.redis_store, "get_redis", boom)
    assert await na.note_link_failure(SRV, "a", ERR) is False


# ────────────── хук в боевом пути /sub ──────────────
def test_xray_api_hook_fires_in_background(monkeypatch):
    """`_note_link_failure` логирует и отправляет алерт ФОНОМ — /sub его не ждёт."""
    fired: list = []
    monkeypatch.setattr(na, "fire", lambda coro: (fired.append(coro), coro.close()))
    xray_api._note_link_failure(SRV, "A1_B2", ERR)
    assert len(fired) == 1


def test_xray_api_hook_skips_plain_timeouts(monkeypatch):
    fired: list = []
    monkeypatch.setattr(na, "fire", lambda coro: (fired.append(coro), coro.close()))
    xray_api._note_link_failure(SRV, "A1_B2", "ReadTimeout: ")
    assert fired == []


def test_xray_api_hook_never_raises(monkeypatch):
    """Сбой алерта не должен ронять выдачу подписки."""
    def boom(coro):
        coro.close()
        raise RuntimeError("alert broken")
    monkeypatch.setattr(na, "fire", boom)
    xray_api._note_link_failure(SRV, "A1_B2", ERR)      # не бросает
