"""Тесты пулов v2 — чистые функции (CI без БД)."""
from __future__ import annotations

import random

from stores import pool_overrides as po


_DEFAULTS = {
    "routing_ref": None,
    "balancer_strategy": "leastLoad",
    "observatory_interval": "5m",
    "observatory_interval_happ": "1m",
    "observatory_timeout": "5s",
    "policy_uplink_only": 2,
    "policy_downlink_only": 5,
    "container_json": None,       # None = нет пер-пул оверрайда скелета
}


# ── resolve_pool_overrides ────────────────────────────────────────────────────
def test_overrides_none_pool_all_defaults():
    assert po.resolve_pool_overrides(None, _DEFAULTS) == _DEFAULTS


def test_overrides_pool_value_wins():
    pool = {"balancer_strategy": "leastPing", "observatory_interval": "90s",
            "observatory_timeout": "10s", "policy_uplink_only": 0}
    out = po.resolve_pool_overrides(pool, _DEFAULTS)
    assert out["balancer_strategy"] == "leastPing"
    assert out["observatory_interval"] == "90s"
    assert out["observatory_timeout"] == "10s"     # пер-пул таймаут перекрыл дефолт
    assert out["policy_uplink_only"] == 0          # 0 — валидное значение, не дефолт
    # незаданные — из дефолтов
    assert out["observatory_interval_happ"] == "1m"
    assert out["policy_downlink_only"] == 5


def test_overrides_empty_string_falls_back():
    """Пустая строка в колонке = «не задано» → глобальный дефолт."""
    out = po.resolve_pool_overrides({"balancer_strategy": "  ", "routing_ref": ""}, _DEFAULTS)
    assert out["balancer_strategy"] == "leastLoad"
    assert out["routing_ref"] is None


def test_overrides_routing_ref():
    out = po.resolve_pool_overrides({"routing_ref": "bypass"}, _DEFAULTS)
    assert out["routing_ref"] == "bypass"


# ── pool_kind ────────────────────────────────────────────────────────────────
def test_pool_kind_default_and_known():
    assert po.pool_kind(None) == "server"
    assert po.pool_kind({}) == "server"
    assert po.pool_kind({"pool_kind": "connection"}) == "connection"
    assert po.pool_kind({"pool_kind": "LIFELINE"}) == "lifeline"
    assert po.pool_kind({"pool_kind": "SPLIT"}) == "split"      # ПАРНЫЙ (tcp/udp)
    assert po.pool_kind({"pool_kind": "garbage"}) == "server"   # безопасный фолбэк


def test_split_kind_accepted_and_pair():
    assert "split" in po.POOL_KINDS
    assert po.normalize_pool_v2_input({"pool_kind": "split"})["pool_kind"] == "split"
    # split_pair: conn_type=UDP-сторона, conn_type2=TCP-сторона (нижний регистр)
    assert po.split_pair({"conn_type": "Hysteria", "conn_type2": "VLESS-WS"}) == ("hysteria", "vless-ws")
    assert po.split_pair({}) == ("", "")
    assert po.split_pair(None) == ("", "")


def test_split_primary_is_udp():
    assert po.split_primary_is_udp("hysteria", "vless-ws", "") is False       # пусто → tcp (паритет)
    assert po.split_primary_is_udp("hysteria", "vless-ws", "udp") is True     # явная сторона
    assert po.split_primary_is_udp("hysteria", "vless-ws", "tcp") is False
    assert po.split_primary_is_udp("hysteria", "vless-ws", "Hysteria") is True  # протокол=udp-сторона
    assert po.split_primary_is_udp("hysteria", "vless-ws", "vless-ws") is False  # протокол=tcp-сторона
    assert po.split_primary_is_udp("hysteria", "vless-ws", "vless-reality") is False  # нет в паре → fail-soft tcp


def test_normalize_split_primary():
    assert po.normalize_pool_v2_input({})["split_primary"] is None          # пусто → NULL (глобаль)
    assert po.normalize_pool_v2_input({"split_primary": "UDP"})["split_primary"] == "udp"
    assert po.normalize_pool_v2_input({"split_primary": " Hysteria "})["split_primary"] == "hysteria"


# ── least_loaded_server_with_conns ───────────────────────────────────────────
def test_least_loaded_picks_min_load():
    conns = [{"server_id": 1}, {"server_id": 2}, {"server_id": 3}]
    load = {1: 500.0, 2: 10.0, 3: 999.0}
    assert po.least_loaded_server_with_conns(conns, load) == 2


def test_least_loaded_missing_load_is_zero():
    """Сервер без записи в load_map считается наименее нагруженным (0.0)."""
    conns = [{"server_id": 7}, {"server_id": 8}]
    assert po.least_loaded_server_with_conns(conns, {8: 100.0}) == 7


def test_least_loaded_tie_breaks_by_id():
    conns = [{"server_id": 5}, {"server_id": 2}]
    assert po.least_loaded_server_with_conns(conns, {2: 0.0, 5: 0.0}) == 2


def test_least_loaded_empty():
    assert po.least_loaded_server_with_conns([], {}) is None


# ── pick_pool_connection ─────────────────────────────────────────────────────
def test_pick_single_connection():
    conns = [{"id": 1, "server_id": 1, "conn_type": "vless-ws"}]
    got = po.pick_pool_connection(conns, 1)
    assert got["conn_type"] == "vless-ws"


def test_pick_one_of_many_random_but_from_server():
    conns = [
        {"id": 1, "server_id": 1, "conn_type": "vless-ws"},
        {"id": 2, "server_id": 1, "conn_type": "vless-grpc"},
        {"id": 3, "server_id": 2, "conn_type": "hysteria"},
    ]
    got = po.pick_pool_connection(conns, 1, rng=random.Random(0))
    assert got["server_id"] == 1                    # только с сервера 1
    assert got["conn_type"] in ("vless-ws", "vless-grpc")


def test_pick_none_when_server_absent():
    conns = [{"id": 1, "server_id": 1}]
    assert po.pick_pool_connection(conns, 99) is None


# ── resolve_pool_connection (композиция) ─────────────────────────────────────
def test_resolve_connection_least_loaded_then_one():
    conns = [
        {"id": 1, "server_id": 1, "conn_type": "vless-ws"},
        {"id": 2, "server_id": 2, "conn_type": "vless-xhttp"},
    ]
    # сервер 2 менее нагружен → его единственное подключение
    got = po.resolve_pool_connection(conns, {1: 100.0, 2: 1.0})
    assert got["server_id"] == 2 and got["conn_type"] == "vless-xhttp"


def test_resolve_connection_empty():
    assert po.resolve_pool_connection([], {}) is None


# ── conn_type_of / pick_uri_for_conn (M3: матч подключения по URI) ─────────────
_U_WS = "vless://11111111-1111-1111-1111-111111111111@h:443?type=ws&security=tls#a"
_U_GRPC = "vless://22222222-2222-2222-2222-222222222222@h:443?type=grpc&security=tls#b"
_U_REALITY = "vless://33333333-3333-3333-3333-333333333333@h:8443?type=tcp&security=reality#c"
_U_XHTTP = "vless://44444444-4444-4444-4444-444444444444@h:443?type=xhttp&security=tls#d"
_U_HY = "hysteria2://pw@h:443/?sni=x#e"


def test_conn_type_of():
    assert po.conn_type_of(_U_WS) == "vless-ws"
    assert po.conn_type_of(_U_GRPC) == "vless-grpc"
    assert po.conn_type_of(_U_REALITY) == "vless-reality"   # по security, не type
    assert po.conn_type_of(_U_XHTTP) == "vless-xhttp"
    assert po.conn_type_of(_U_HY) == "hysteria"
    assert po.conn_type_of("vless://x@h:443?type=tcp&security=tls#t") == "vless-tcp"
    assert po.conn_type_of("garbage") == ""
    assert po.conn_type_of("") == ""


def test_pick_uri_for_conn_matches_type():
    uris = [_U_WS, _U_GRPC, _U_REALITY]
    assert po.pick_uri_for_conn(uris, "vless-grpc") == _U_GRPC
    assert po.pick_uri_for_conn(uris, "vless-reality") == _U_REALITY


def test_pick_uri_for_conn_empty_type_takes_first():
    uris = [_U_WS, _U_GRPC]
    assert po.pick_uri_for_conn(uris, "") == _U_WS


def test_pick_uri_for_conn_no_match_none():
    assert po.pick_uri_for_conn([_U_WS], "hysteria") is None


def test_pick_uri_for_conn_empty_list():
    assert po.pick_uri_for_conn([], "vless-ws") is None


# ── normalize_pool_v2_input / valid_conn_type (M5: санитизация ввода админки) ──
def test_normalize_pool_v2_defaults():
    out = po.normalize_pool_v2_input({})
    assert out["pool_kind"] == "server"
    assert out["routing_ref"] is None and out["balancer_strategy"] is None
    assert out["policy_uplink_only"] is None
    assert out["observatory_timeout"] is None      # пусто → None (глобальный дефолт)
    # заданный таймаут проходит нормализацию как строка
    assert po.normalize_pool_v2_input(
        {"observatory_timeout": "10s"})["observatory_timeout"] == "10s"


def test_normalize_pool_v2_kind_and_strategy_whitelist():
    out = po.normalize_pool_v2_input({"pool_kind": "CONNECTION",
                                      "balancer_strategy": "leastping"})
    assert out["pool_kind"] == "connection"
    assert out["balancer_strategy"] == "leastPing"        # каноническое
    # мусорные → безопасно
    bad = po.normalize_pool_v2_input({"pool_kind": "hack", "balancer_strategy": "evil"})
    assert bad["pool_kind"] == "server" and bad["balancer_strategy"] is None


def test_normalize_pool_v2_policy_ints():
    out = po.normalize_pool_v2_input({"policy_uplink_only": "3",
                                      "policy_downlink_only": ""})
    assert out["policy_uplink_only"] == 3
    assert out["policy_downlink_only"] is None
    # отрицательное/мусор → None
    assert po.normalize_pool_v2_input({"policy_uplink_only": -1})["policy_uplink_only"] is None
    assert po.normalize_pool_v2_input({"policy_uplink_only": "x"})["policy_uplink_only"] is None


def test_valid_conn_type():
    assert po.valid_conn_type("")            # пусто = любое
    assert po.valid_conn_type("vless-ws")
    assert po.valid_conn_type("HYSTERIA")    # регистронезависимо
    assert not po.valid_conn_type("vless-magic")


# ── container_json (пер-пул оверрайд скелета контейнера) ──────────────────────
def test_normalize_container_json():
    import json as _json
    # пусто/мусор/не-объект → None (нет оверрайда)
    assert po.normalize_pool_v2_input({})["container_json"] is None
    assert po.normalize_pool_v2_input({"container_json": ""})["container_json"] is None
    assert po.normalize_pool_v2_input({"container_json": "}{"})["container_json"] is None
    assert po.normalize_pool_v2_input({"container_json": "[1,2]"})["container_json"] is None
    assert po.normalize_pool_v2_input({"container_json": "{}"})["container_json"] is None
    # валидный объект (строка ИЛИ dict) → компактная JSON-строка
    out = po.normalize_pool_v2_input(
        {"container_json": '{"log": {"loglevel": "warning"}}'})["container_json"]
    assert _json.loads(out) == {"log": {"loglevel": "warning"}}
    out2 = po.normalize_pool_v2_input(
        {"container_json": {"policy": {"levels": {"0": {"bufferSize": 32}}}}})["container_json"]
    assert _json.loads(out2) == {"policy": {"levels": {"0": {"bufferSize": 32}}}}


def test_resolve_container_json_passthrough():
    assert po.resolve_pool_overrides({"container_json": None}, _DEFAULTS)["container_json"] is None
    got = po.resolve_pool_overrides({"container_json": '{"log":{"loglevel":"info"}}'}, _DEFAULTS)
    assert got["container_json"] == '{"log":{"loglevel":"info"}}'


def test_pick_uri_prefers_base_over_port_hop():
    """Порт-хоп дублирует hysteria (базовый :443 + вариант с ports=): для пула
    берём БАЗОВЫЙ на реальном порту, а не хоп-диапазон."""
    base = "hysteria2://pw@nl.example:443/?sni=x#hy"
    hop = "hysteria2://pw@nl.example:443/?sni=x&ports=20000-50000#hy-hop"
    got = po.pick_uri_for_conn([hop, base], "hysteria")
    assert got == base
    # если ВСЕ варианты с портхопом — фолбэк на любой (не None)
    assert po.pick_uri_for_conn([hop], "hysteria") == hop


# ── is_pool_marked / conn_display_name / prefer_pool (M-пулы: | pool) ─────────
_U_POOL = ("vless://55555555-5555-5555-5555-555555555555@h:443?type=xhttp&"
           "security=tls#Gemini%20xHTTP%20%7C%20pool")
_U_POOL_EMAIL = ("vless://55555555-5555-5555-5555-555555555555@h:443?type=xhttp&"
                 "security=tls#Gemini%20xHTTP%20%7C%20pool-6727_8D30")
_U_NORMAL_XHTTP = ("vless://66666666-6666-6666-6666-666666666666@h:443?type=xhttp&"
                   "security=tls#%D0%9D%D0%B8%D0%B4%D0%B5%D1%80%D0%BB%D0%B0%D0%BD%D0%B4%D1%8B")
_U_HY_NAMED = "hysteria2://pw@h:443/?sni=x#%D0%98%D0%B3%D1%80%D0%BE%D0%B2%D0%BE%D0%B9-6727_8D30"


def test_is_pool_marked():
    assert po.is_pool_marked(_U_POOL)
    assert po.is_pool_marked(_U_POOL_EMAIL)      # терпим 3x-ui суффикс -email
    assert not po.is_pool_marked(_U_NORMAL_XHTTP)
    assert not po.is_pool_marked(_U_WS)
    assert not po.is_pool_marked("")


def test_conn_display_name_before_pipe():
    assert po.conn_display_name(_U_POOL) == "Gemini xHTTP"
    # суффикс -email режется при известном email (подключение БЕЗ '|')
    assert po.conn_display_name(_U_HY_NAMED, "6727_8D30") == "Игровой"
    # с '|' имя чистое и без передачи email
    assert po.conn_display_name(_U_POOL_EMAIL) == "Gemini xHTTP"
    assert po.conn_display_name("") == ""


def test_pick_uri_prefer_pool_marked():
    """prefer_pool: среди совпадений по conn_type берём | pool-меченое (Gemini),
    даже если рядом обычный xhttp того же типа."""
    uris = [_U_NORMAL_XHTTP, _U_POOL]
    assert po.pick_uri_for_conn(uris, "vless-xhttp", prefer_pool=True) == _U_POOL
    # без prefer_pool — обычный приоритет (базовый первый, оба базовые → детермин.
    # только когда один; здесь оба базовые → выбор из двух, поэтому просто
    # проверяем, что pool не форсится)
    got = po.pick_uri_for_conn(uris, "vless-xhttp",
                               rng=random.Random(0), prefer_pool=False)
    assert got in uris
    # нет pool-меченых → prefer_pool не мешает
    assert po.pick_uri_for_conn([_U_NORMAL_XHTTP], "vless-xhttp",
                                prefer_pool=True) == _U_NORMAL_XHTTP


def test_normalize_pool_v2_sort_order():
    assert po.normalize_pool_v2_input({})["sort_order"] == 0
    assert po.normalize_pool_v2_input({"sort_order": "5"})["sort_order"] == 5
    assert po.normalize_pool_v2_input({"sort_order": -2})["sort_order"] == -2
    assert po.normalize_pool_v2_input({"sort_order": "x"})["sort_order"] == 0


# ── порт-хоп-варианты в имени/выборе (xray_api._variant: ' (443)'/' (hop)', fm) ─
_U_HY_DIRECT = "hysteria2://pw@nl:443/?sni=x#NL-2 HYSTERIA (443)"
_U_HY_HOP = "hysteria2://pw@nl:443/?sni=x&fm=%7Bx%7D#NL-2 HYSTERIA (hop)"


def test_conn_display_name_strips_hop_variant_suffix():
    # порт-хоп дописывает ' (443)'/' (hop)' в конец фрагмента — режем, имя = remark
    assert po.conn_display_name(_U_HY_DIRECT) == "NL-2 HYSTERIA"
    assert po.conn_display_name(_U_HY_HOP) == "NL-2 HYSTERIA"
    # хвост-вариант + email + '|' одновременно
    u = "hysteria2://pw@nl:443/?sni=x#NL HY | pool-6727_8D30 (443)"
    assert po.conn_display_name(u, "6727_8D30") == "NL HY"


def test_is_port_hop_detects_fm():
    assert po._is_port_hop_uri(_U_HY_HOP)          # fm= → хоп-вариант
    assert not po._is_port_hop_uri(_U_HY_DIRECT)   # прямой :443 → база


def test_pick_uri_prefers_direct_over_fm_hop():
    """Для пула берём БАЗОВЫЙ (реальный порт 443), а не fm-хоп-вариант."""
    got = po.pick_uri_for_conn([_U_HY_HOP, _U_HY_DIRECT], "hysteria")
    assert got == _U_HY_DIRECT


def test_normalize_pool_v2_inbound_protocol():
    assert po.normalize_pool_v2_input({})["inbound_protocol"] is None
    assert po.normalize_pool_v2_input({"inbound_protocol": "MIXED"})["inbound_protocol"] == "mixed"
    assert po.normalize_pool_v2_input({"inbound_protocol": "socks"})["inbound_protocol"] == "socks"
    assert po.normalize_pool_v2_input({"inbound_protocol": "HTTP"})["inbound_protocol"] == "http"
    assert po.normalize_pool_v2_input({"inbound_protocol": "hybrid"})["inbound_protocol"] is None  # невалидный → дефолт
    assert po.normalize_pool_v2_input({"inbound_protocol": "evil"})["inbound_protocol"] is None


# ── server_pool_override_map: карта {server_id: пул} для пер-пул стратегии ──
def _pool(pid, members, strategy="leastPing", sort=0):
    return {"pool": {"id": pid, "balancer_strategy": strategy},
            "members": members}


def test_server_pool_override_map_basic():
    pools = [_pool(1, [10, 11], "leastPing")]
    m = po.server_pool_override_map(pools, served_ids=[10, 11, 99])
    # только члены пула, попавшие в выдачу
    assert set(m) == {10, 11}
    assert m[10]["balancer_strategy"] == "leastPing"
    assert 99 not in m


def test_server_pool_override_map_only_served():
    # член пула, которого НЕТ в выдаче (не выбран sticky-резолвом) → не в карте
    pools = [_pool(1, [10, 11, 12], "random")]
    m = po.server_pool_override_map(pools, served_ids=[11])
    assert set(m) == {11}


def test_server_pool_override_map_first_pool_wins_on_overlap():
    # сервер 10 в двух пулах → выигрывает ПЕРВЫЙ по порядку (sort_order,id)
    pools = [_pool(1, [10], "leastPing"), _pool(2, [10], "roundRobin")]
    m = po.server_pool_override_map(pools, served_ids=[10])
    assert m[10]["id"] == 1
    assert m[10]["balancer_strategy"] == "leastPing"


def test_server_pool_override_map_coerces_and_ignores_bad_ids():
    pools = [{"pool": {"id": 1, "balancer_strategy": "leastPing"},
              "members": ["10", 11, None, "x"]}]
    m = po.server_pool_override_map(pools, served_ids=["10", 11])
    assert set(m) == {10, 11}        # "10"→10, мусор (None/"x") пропущен


def test_server_pool_override_map_empty():
    assert po.server_pool_override_map([], served_ids=[1, 2]) == {}
    assert po.server_pool_override_map(None, served_ids=None) == {}
    assert po.server_pool_override_map([_pool(1, [10])], served_ids=[]) == {}
