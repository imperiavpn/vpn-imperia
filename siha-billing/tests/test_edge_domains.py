"""Чистые функции реестра публичных доменов (эпик разделения доменов/IP).
Тест=бой: эндпоинты зовут те же функции. БД тут не нужна."""
from __future__ import annotations

from stores import edge_domains as ed


# ── normalize_domain / valid_domain ──
def test_normalize_domain_strips_scheme_path_port_dot():
    assert ed.normalize_domain("  HTTPS://CDN.Example.COM:443/sub/x.  ".strip()) == "cdn.example.com"
    assert ed.normalize_domain("sihavpn.site") == "sihavpn.site"
    assert ed.normalize_domain("https://a.b.c/") == "a.b.c"
    assert ed.normalize_domain("") == ""


def test_valid_domain():
    assert ed.valid_domain("sihavpn.site")
    assert ed.valid_domain("cdn1.siha.one")
    assert ed.valid_domain("A.B.C")              # нормализуется в lower
    assert not ed.valid_domain("localhost")      # одна метка — нет точки
    assert not ed.valid_domain("-bad.com")       # метка с '-' в начале
    assert not ed.valid_domain("bad-.com")       # метка с '-' в конце
    assert not ed.valid_domain("")
    assert not ed.valid_domain("a..b")           # пустая метка


def test_valid_purpose_provider():
    for p in ("site", "tg_app", "sub", "cdn"):
        assert ed.valid_purpose(p)
    assert not ed.valid_purpose("xxx")
    for pr in ("selectel", "cloudflare", "manual"):
        assert ed.valid_provider(pr)
    assert not ed.valid_provider("route53")


def test_purpose_has_plans():
    assert ed.purpose_has_plans("sub")
    assert ed.purpose_has_plans("cdn")
    assert not ed.purpose_has_plans("site")
    assert not ed.purpose_has_plans("tg_app")


def test_valid_ip():
    assert ed.valid_ip("1.2.3.4")
    assert ed.valid_ip("2606:4700:4700::1111")
    assert ed.valid_ip("  10.0.0.1 ")
    assert not ed.valid_ip("999.1.1.1")
    assert not ed.valid_ip("not-an-ip")
    assert not ed.valid_ip("")


# ── can_remove_target (анти-локаут) ──
def test_can_remove_target_anti_lockout():
    # Последнюю цель снять нельзя.
    assert ed.can_remove_target(["1.1.1.1"], "1.1.1.1") is False
    # Есть ещё одна — можно.
    assert ed.can_remove_target(["1.1.1.1", "2.2.2.2"], "1.1.1.1") is True
    # Удаляемого нет в списке — no-op → True.
    assert ed.can_remove_target(["1.1.1.1"], "9.9.9.9") is True
    # Пустой список — удалять нечего → True (no-op).
    assert ed.can_remove_target([], "1.1.1.1") is True


# ── desired_a_records ──
def test_desired_a_records_dedup_order():
    targets = [{"ip": "1.1.1.1"}, {"ip": "2.2.2.2"}, {"ip": "1.1.1.1"}, {"ip": " "}]
    assert ed.desired_a_records(targets) == ["1.1.1.1", "2.2.2.2"]
    # строки тоже принимаются
    assert ed.desired_a_records(["3.3.3.3", "3.3.3.3"]) == ["3.3.3.3"]


# ── domains_for_plan ──
def test_domains_for_plan_unbound_available_to_all():
    domains = [
        {"id": 1, "purpose": "sub", "enabled": True, "plan_ids": []},        # всем
        {"id": 2, "purpose": "sub", "enabled": True, "plan_ids": [10, 20]},  # 10/20
        {"id": 3, "purpose": "sub", "enabled": False, "plan_ids": []},       # выкл
        {"id": 4, "purpose": "cdn", "enabled": True, "plan_ids": [10]},      # другое назначение
    ]
    # Тариф 10, назначение sub: домен 1 (всем) + домен 2 (явно). Не 3 (выкл), не 4 (cdn).
    got = {d["id"] for d in ed.domains_for_plan(domains, 10, purpose="sub")}
    assert got == {1, 2}
    # Тариф 99, sub: только домен 1 (безпривязочный). Домен 2 ограничен 10/20.
    got2 = {d["id"] for d in ed.domains_for_plan(domains, 99, purpose="sub")}
    assert got2 == {1}
    # Без фильтра purpose — тариф 10: домены 1,2 (sub) + 4 (cdn).
    got3 = {d["id"] for d in ed.domains_for_plan(domains, 10)}
    assert got3 == {1, 2, 4}


# ── cert_targets ──
def test_cert_targets_master_and_dedup():
    targets = [
        {"server_id": None, "ip": "5.5.5.5"},   # мастер
        {"server_id": 7, "ip": "1.1.1.1"},
        {"server_id": 7, "ip": "1.1.1.1"},       # дубль
        {"server_id": 8, "ip": ""},              # пустой ip — пропуск
    ]
    out = ed.cert_targets(targets)
    assert out == [
        {"server_id": None, "ip": "5.5.5.5", "is_master": True},
        {"server_id": 7, "ip": "1.1.1.1", "is_master": False},
    ]


# ── parse_ip_list ────────────────────────────────────────────────────────────
def test_parse_ip_list_mixed_separators_and_dedup():
    assert ed.parse_ip_list("1.1.1.1, 2.2.2.2  1.1.1.1;3.3.3.3") == ["1.1.1.1", "2.2.2.2", "3.3.3.3"]


def test_parse_ip_list_drops_invalid_and_empty():
    assert ed.parse_ip_list("1.1.1.1, notanip, , 10.0.0.1") == ["1.1.1.1", "10.0.0.1"]
    assert ed.parse_ip_list("") == []
    assert ed.parse_ip_list(["4.4.4.4", "bad", "4.4.4.4"]) == ["4.4.4.4"]


# ── node_targets_for_domain ──────────────────────────────────────────────────
_SRV = [
    {"id": 1, "name": "nl", "host": "1.1.1.1", "is_active": True, "is_origin": False},
    {"id": 2, "name": "us", "host": "2.2.2.2", "is_active": True, "is_origin": False},
    {"id": 5, "name": "origin", "host": "5.5.5.5", "is_active": True, "is_origin": True},
    {"id": 7, "name": "off", "host": "7.7.7.7", "is_active": False, "is_origin": False},
    {"id": 9, "name": "domainhost", "host": "node.example.com", "is_active": True, "is_origin": False},
]


def test_node_targets_site_includes_origin_and_master():
    targets, skipped = ed.node_targets_for_domain(_SRV, "site", master_ips=["9.9.9.9"])
    ips = [t["ip"] for t in targets]
    assert ips == ["1.1.1.1", "2.2.2.2", "5.5.5.5", "9.9.9.9"]   # вкл origin(5) + мастер; off(7) нет
    assert {t["ip"]: t["server_id"] for t in targets}["9.9.9.9"] is None   # master → server_id None
    assert [s["server_id"] for s in skipped] == [9]              # host-домен пропущен


def test_node_targets_sub_excludes_origin_but_includes_master():
    targets, skipped = ed.node_targets_for_domain(_SRV, "sub", master_ips=["9.9.9.9"])
    assert [t["ip"] for t in targets] == ["1.1.1.1", "2.2.2.2", "9.9.9.9"]  # без origin(5), НО с мастером
    assert [s["server_id"] for s in skipped] == [9]


def test_node_targets_tg_app_excludes_origin_includes_master():
    targets, _ = ed.node_targets_for_domain(_SRV, "tg_app", master_ips=["9.9.9.9"])
    ips = [t["ip"] for t in targets]
    assert "5.5.5.5" not in ips and "9.9.9.9" in ips             # origin исключён, мастер добавлен


def test_node_targets_cdn_origin_only_no_master():
    targets, _ = ed.node_targets_for_domain(_SRV, "cdn", master_ips=["9.9.9.9"])
    assert [t["ip"] for t in targets] == ["5.5.5.5"]             # ТОЛЬКО origin(5), без мастера/обычных


def test_fill_rule_label():
    assert ed.fill_rule_label("site") == "все ноды (вкл. origin) + мастер"
    assert ed.fill_rule_label("sub") == "ноды без origin + мастер"
    assert ed.fill_rule_label("tg_app") == "ноды без origin + мастер"
    assert ed.fill_rule_label("cdn") == "только origin-ноды"


def test_node_targets_dedup_same_host():
    srv = [
        {"id": 1, "host": "1.1.1.1", "is_active": True, "is_origin": False},
        {"id": 2, "host": "1.1.1.1", "is_active": True, "is_origin": False},
    ]
    targets, _ = ed.node_targets_for_domain(srv, "sub")
    assert [t["ip"] for t in targets] == ["1.1.1.1"]             # дубль IP схлопнут


# ── pick_sub_domain (round-robin хоста /sub по тарифу) ───────────────────────
_SUBD = [{"id": 1, "name": "d1.siha.one"}, {"id": 2, "name": "d2.siha.one"}]


def test_pick_sub_domain_empty():
    assert ed.pick_sub_domain([], None, 0) == (None, None)


def test_pick_sub_domain_sticky_kept_when_in_list():
    chosen, persist = ed.pick_sub_domain(_SUBD, 2, 0)
    assert chosen["id"] == 2 and persist is None          # закреплён и жив — не трогаем


def test_pick_sub_domain_round_robin_when_no_sticky():
    c0, p0 = ed.pick_sub_domain(_SUBD, None, 0)
    c1, p1 = ed.pick_sub_domain(_SUBD, None, 1)
    assert (c0["id"], p0) == (1, 1)
    assert (c1["id"], p1) == (2, 2)                        # разные домены по счётчику


def test_pick_sub_domain_stale_sticky_repicks():
    chosen, persist = ed.pick_sub_domain(_SUBD, 99, 1)     # 99 не в списке (домен ушёл)
    assert chosen["id"] == 2 and persist == 2             # переназначили + persist


def test_pick_sub_domain_skips_nameless():
    chosen, persist = ed.pick_sub_domain([{"id": 1}, {"id": 2, "name": "ok.siha.one"}], None, 0)
    assert chosen["name"] == "ok.siha.one"                # без name отфильтрован


# ── pick_lk_domain (round-robin хоста ссылки ЛК в боте, без sticky) ──
def test_pick_lk_domain_round_robin():
    doms = [{"id": 1, "name": "a.cfd"}, {"id": 2, "name": "b.cfd"}]
    assert ed.pick_lk_domain(doms, 0)["name"] == "a.cfd"
    assert ed.pick_lk_domain(doms, 1)["name"] == "b.cfd"
    assert ed.pick_lk_domain(doms, 2)["name"] == "a.cfd"   # обёртка по модулю


def test_pick_lk_domain_empty_is_none():
    assert ed.pick_lk_domain([], 5) is None
    assert ed.pick_lk_domain(None, 0) is None
    assert ed.pick_lk_domain([{"id": 1, "name": ""}], 0) is None   # без имени — пропуск
