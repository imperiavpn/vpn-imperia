"""Пул прокси-нод (`stores/proxy_pool`) — тест=бой.

Боевой кейс ноя-2026: `PROXY_URL` указывал на ОДНУ ноду; она отвалится — у мастера
молча умирают Telegram (бот + уведомления) и платежи. Теперь хост берётся из активных
НЕ-origin нод, при сбое помечается «плохим», и пул переключается на следующую, проверив
её живым запросом. Сеть/Redis/БД не нужны — мокаются.
"""
from __future__ import annotations

import httpx
import pytest

from stores import proxy_pool as pp

TPL = "http://u:p@nl.appaz.xyz:8888"


def _srv(host, *, active=True, origin=False):
    """Ровно та проекция, которую отдаёт `server_store._row_to_host` (без кредов)."""
    return {"host": host, "is_active": active, "is_origin": origin}


# ────────────── чистые функции ──────────────
@pytest.mark.parametrize("tpl,host,want", [
    (TPL, "fi.appaz.xyz", "http://u:p@fi.appaz.xyz:8888"),
    ("http://host:8888", "n2", "http://n2:8888"),             # без кредов
    ("u:p@host:8888", "n2", "http://u:p@n2:8888"),            # без схемы → http
    ("http://u:p@host", "n2", "http://u:p@n2"),               # без порта
    (TPL, "2001:db8::1", "http://u:p@[2001:db8::1]:8888"),    # IPv6 → в скобках
    ("", "n2", ""), (TPL, "", ""),
])
def test_proxy_url_for_host(tpl, host, want):
    assert pp.proxy_url_for_host(tpl, host) == want


def test_proxy_url_keeps_credentials_secret_shape():
    """Креды берутся из шаблона — в карточке ноды полей прокси НЕ заводим."""
    url = pp.proxy_url_for_host(TPL, "fi.appaz.xyz")
    assert url.startswith("http://u:p@") and url.endswith(":8888")


@pytest.mark.parametrize("url,want", [
    (TPL, "nl.appaz.xyz"), ("https://A.B:1/x", "a.b"), ("host:8888", "host"), ("", ""),
])
def test_host_of(url, want):
    assert pp.host_of(url) == want


def test_pool_hosts_only_active_non_origin_plus_template():
    servers = [_srv("nl.x"), _srv("ru.x", origin=True), _srv("dead.x", active=False),
               _srv("fi.x"), _srv("NL.X")]
    assert pp.pool_hosts(servers, TPL) == ["nl.x", "fi.x", "nl.appaz.xyz"]


def test_pool_hosts_template_host_not_duplicated():
    assert pp.pool_hosts([_srv("nl.appaz.xyz")], TPL) == ["nl.appaz.xyz"]


@pytest.mark.parametrize("sticky,bad,want", [
    ("fi.x", set(), "fi.x"),                      # sticky жив → держимся за него
    ("fi.x", {"fi.x"}, "nl.x"),                   # sticky плохой → следующий
    ("gone.x", set(), "nl.x"),                    # sticky не в списке (ноду удалили)
    ("", {"nl.x"}, "fi.x"),
    ("", {"nl.x", "fi.x"}, ""),                   # все плохие → вызывающий берёт PROXY_URL
])
def test_choose_host(sticky, bad, want):
    assert pp.choose_host(["nl.x", "fi.x"], sticky, bad) == want


def test_probe_order_sticky_first_bad_excluded():
    assert pp.probe_order(["nl.x", "fi.x", "us.x"], "fi.x", {"nl.x"}) == ["fi.x", "us.x"]


@pytest.mark.parametrize("exc,want", [
    (httpx.ProxyError("407"), True),
    (httpx.ConnectError("refused"), True),
    (httpx.ConnectTimeout(""), True),
    (httpx.ReadTimeout(""), False),               # медленным может быть и целевой сайт
])
def test_is_proxy_failure(exc, want):
    assert pp.is_proxy_failure(exc) is want


# ────────────── боевой путь ──────────────
class FakeRedis:
    def __init__(self, data=None):
        self.d = dict(data or {})

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.d:
            return None
        self.d[k] = str(v)
        return True

    async def delete(self, k):
        return 1 if self.d.pop(k, None) is not None else 0


@pytest.fixture
def env(monkeypatch):
    fr = FakeRedis()
    probes: list[str] = []

    async def fake_redis():
        return fr

    async def fake_servers():
        return [_srv("nl.x"), _srv("fi.x"), _srv("ru.x", origin=True)]

    async def ok_probe(url):
        probes.append(url)
        return True, ""

    from stores import server_store
    monkeypatch.setattr(pp.redis_store, "get_redis", fake_redis)
    monkeypatch.setattr(server_store, "get_active_hosts", fake_servers)
    monkeypatch.setattr(pp, "probe_host", ok_probe)
    monkeypatch.setattr(pp.config, "PROXY_URL", TPL, raising=False)
    monkeypatch.setattr(pp.config, "PROXY_POOL_ENABLED", True, raising=False)
    pp.reset_cache()
    yield {"redis": fr, "probes": probes}
    pp.reset_cache()


@pytest.mark.asyncio
async def test_disabled_flag_returns_plain_proxy_url(env, monkeypatch):
    monkeypatch.setattr(pp.config, "PROXY_POOL_ENABLED", False, raising=False)
    assert await pp.current_proxy() == TPL
    assert env["probes"] == []                      # выключен → ни одной проверки


@pytest.mark.asyncio
async def test_no_proxy_url_means_no_proxy(env, monkeypatch):
    monkeypatch.setattr(pp.config, "PROXY_URL", "", raising=False)
    assert await pp.current_proxy() is None


@pytest.mark.asyncio
async def test_picks_first_node_and_sticks(env):
    url = await pp.current_proxy()
    assert url == "http://u:p@nl.x:8888"
    assert env["redis"].d[pp._K_CURRENT] == "nl.x"
    assert len(env["probes"]) == 1                  # проверили при переключении
    pp.reset_cache()
    assert await pp.current_proxy() == url
    assert len(env["probes"]) == 1                  # sticky жив → БЕЗ повторной проверки


@pytest.mark.asyncio
async def test_mark_bad_switches_to_next_node(env):
    first = await pp.current_proxy()
    assert await pp.mark_bad(first, "ConnectTimeout") is True
    assert env["redis"].d.get(pp._K_CURRENT) is None          # sticky снят
    assert await pp.current_proxy() == "http://u:p@fi.x:8888"  # переключились
    assert env["redis"].d[pp._K_CURRENT] == "fi.x"


@pytest.mark.asyncio
async def test_dead_candidate_is_skipped_and_marked(env, monkeypatch):
    """На ноде нет 3proxy / чужие креды → пробуем следующую, мёртвую помечаем."""
    async def probe(url):
        env["probes"].append(url)
        return (False, "ProxyError: 407") if "nl.x" in url else (True, "")
    monkeypatch.setattr(pp, "probe_host", probe)
    assert await pp.current_proxy() == "http://u:p@fi.x:8888"
    assert env["redis"].d[pp._K_BAD + "nl.x"].startswith("ProxyError")


@pytest.mark.asyncio
async def test_all_nodes_dead_falls_back_to_plain_url(env, monkeypatch):
    async def probe(url):
        return False, "ConnectError"
    monkeypatch.setattr(pp, "probe_host", probe)
    assert await pp.current_proxy() == TPL           # лучше пробовать, чем совсем без прокси


@pytest.mark.asyncio
async def test_probe_max_limits_attempts(env, monkeypatch):
    many = [_srv(f"n{i}.x") for i in range(10)]

    async def fake_servers():
        return many
    tried: list[str] = []

    async def probe(url):
        tried.append(url)
        return False, "dead"
    from stores import server_store
    monkeypatch.setattr(server_store, "get_active_hosts", fake_servers)
    monkeypatch.setattr(pp, "probe_host", probe)
    monkeypatch.setattr(pp.config, "PROXY_POOL_PROBE_MAX", 3, raising=False)
    await pp.current_proxy()
    assert len(tried) == 3                           # не висим на всех нодах


@pytest.mark.asyncio
async def test_db_failure_falls_back_to_plain_url(env, monkeypatch):
    async def boom():
        raise RuntimeError("db down")
    from stores import server_store
    monkeypatch.setattr(server_store, "get_active_hosts", boom)
    assert await pp.current_proxy() == TPL           # пул не должен ронять запрос


@pytest.mark.asyncio
async def test_mark_bad_noop_when_pool_disabled(env, monkeypatch):
    monkeypatch.setattr(pp.config, "PROXY_POOL_ENABLED", False, raising=False)
    assert await pp.mark_bad(TPL, "x") is False

# ────────────── маскировка пароля в логах ──────────────
@pytest.mark.parametrize("raw,want", [
    ("http://u:p@h.x:8888", "http://u:***@h.x:8888"),      # пароль НЕ светим
    ("http://u@h.x:8888", "http://u@h.x:8888"),            # без пароля — как есть
    ("http://h.x:8888", "http://h.x:8888"),                # без кредов
    ("h.x:8888", "http://h.x:8888"),                       # схему достроим
    ("http://u:p@[2001:db8::1]:8888", "http://u:***@[2001:db8::1]:8888"),
    ("", ""),
    ("   ", ""),
    ("://///", ""),                                        # мусор не светим целиком
])
def test_mask_proxy_url_hides_password(raw, want):
    assert pp.mask_proxy_url(raw) == want


def test_mask_proxy_url_never_leaks_password_substring():
    """Главное свойство: пароля в выводе нет ни в каком виде."""
    assert "sup3rs3cret" not in pp.mask_proxy_url("http://bot:sup3rs3cret@nl.x:8888")
