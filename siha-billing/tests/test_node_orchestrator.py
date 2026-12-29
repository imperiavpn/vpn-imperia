"""Тесты чистой логики stores/node_orchestrator (спека Vision-инбаунда, план
make_exit, автодетект публичных IP). БД/SSH не требуются — модуль грузится, но
эти функции чистые (тест = боевой путь)."""
import base64
import json

import pytest

from stores import node_orchestrator as no


# ── _vision_inbound_spec ────────────────────────────────────────────────────
def test_vision_spec_core_fields():
    spec = no._vision_inbound_spec("UUID-1", "nl.appaz.xyz")
    assert spec["protocol"] == "vless"
    assert spec["port"] == 10443
    assert spec["listen"] == ""              # 0.0.0.0 — принимает DNAT
    assert spec["tag"] == "inbound-10443"
    # bridge-клиента вешает make_exit ЧЕРЕЗ 3x-ui API (не в SQL-спеке) → clients пуст
    assert spec["settings"]["clients"] == []
    assert spec["settings"]["decryption"] == "none"


def test_vision_spec_tls_and_cert_paths():
    spec = no._vision_inbound_spec("U", "exit.example")
    ss = spec["stream_settings"]
    assert ss["network"] == "tcp" and ss["security"] == "tls"
    tls = ss["tlsSettings"]
    assert tls["serverName"] == "exit.example"
    cert = tls["certificates"][0]
    assert cert["certificateFile"] == "/etc/ssl/private/cert.crt"
    assert cert["keyFile"] == "/etc/ssl/private/private.key"


def test_vision_spec_custom_port_and_remark():
    spec = no._vision_inbound_spec("U", "d", port=11443, remark="Свобода | #7")
    assert spec["port"] == 11443 and spec["tag"] == "inbound-11443"
    assert spec["remark"] == "Свобода | #7"


# ── make_exit_plan ──────────────────────────────────────────────────────────
def test_make_exit_plan_step_order_and_relay_per_origin():
    plan = no.make_exit_plan({"host": "nl.appaz.xyz"}, ["1.2.3.4", "5.6.7.8"],
                             bridge_uuid="U-1", vision_port=10443)
    # БЕЗ migrate-sockets: Vision-инбаунд — сырой TCP за DNAT, сокеты ему не нужны
    # (иначе лишний disruptive рестарт xray на боевой ноде).
    assert [s.verb for s in plan] == [
        "relay-add-origin", "relay-add-origin", "create-inbound",
    ]
    assert plan[0].args == ["1.2.3.4"]
    assert plan[1].args == ["5.6.7.8"]


def test_make_exit_plan_no_origins_is_just_inbound():
    # без origin-IP план = только create-inbound (migrate-sockets убран как лишний)
    plan = no.make_exit_plan({"host": "x"}, [], bridge_uuid="U")
    assert [s.verb for s in plan] == ["create-inbound"]


def test_make_exit_plan_create_inbound_b64_roundtrips_to_spec():
    plan = no.make_exit_plan({"host": "nl.appaz.xyz"}, ["9.9.9.9"], bridge_uuid="BRIDGE-U")
    b64 = plan[-1].args[0]
    spec = json.loads(base64.b64decode(b64))
    assert spec["settings"]["clients"] == []     # bridge-клиента вешает make_exit через API
    assert spec["stream_settings"]["tlsSettings"]["serverName"] == "nl.appaz.xyz"
    assert spec["port"] == 10443


def test_make_exit_plan_uses_client_host_fallback_for_domain():
    plan = no.make_exit_plan({"host": "", "client_host": "cli.example"}, [],
                             bridge_uuid="U")
    spec = json.loads(base64.b64decode(plan[-1].args[0]))
    assert spec["stream_settings"]["tlsSettings"]["serverName"] == "cli.example"


# ── _public_ipv4s ───────────────────────────────────────────────────────────
def test_public_ipv4s_filters_private_and_junk():
    # реальные публичные IP (не TEST-NET — их ipaddress считает не-глобальными)
    raw = "77.88.8.8 10.0.0.5 127.0.0.1 192.168.1.1 169.254.1.1 not-an-ip ::1 8.8.4.4"
    assert no._public_ipv4s(raw) == ["77.88.8.8", "8.8.4.4"]


def test_public_ipv4s_dedup_preserves_order():
    assert no._public_ipv4s("8.8.8.8 8.8.8.8 1.1.1.1") == ["8.8.8.8", "1.1.1.1"]


def test_public_ipv4s_empty():
    assert no._public_ipv4s("") == []
    assert no._public_ipv4s("   ") == []


# ── _resolve_host_ips (фолбэк) ──────────────────────────────────────────────
def test_resolve_host_ips_when_host_is_already_public_ip():
    assert no._resolve_host_ips("77.88.8.8") == ["77.88.8.8"]


def test_resolve_host_ips_empty_host():
    assert no._resolve_host_ips("") == []
    assert no._resolve_host_ips("   ") == []


# ══════════════ M4: link_origin (мульти-exit веер) + клонирование ══════════════
# Эталоны в формате dump-config: settings/stream_settings TEXT-колонок приходят
# JSON-СТРОКАМИ (как хранит панель); to_exit — уже распарсенный объект из шаблона.
FROM_CDN_TMPL = {
    "settings": json.dumps({"clients": [{"id": "dev-1", "email": "u1"}],
                            "decryption": "none", "encryption": "none"}),
    "stream_settings": json.dumps({
        "network": "xhttp", "security": "none",
        "xhttpSettings": {"path": "/api-test", "host": "", "mode": "packet-up",
                          "xPaddingBytes": "100-1000", "xPaddingObfsMode": True,
                          "xPaddingKey": "dc", "xPaddingHeader": "X-Cache",
                          "xPaddingPlacement": "queryInHeader",
                          "xPaddingMethod": "tokenish", "scMaxBufferedPosts": 30}}),
    "sniffing": json.dumps({"enabled": False}), "allocate": json.dumps({}),
    "protocol": "vless", "remark": "from-cdn | #4",
    "listen": "/run/xray/bridge.sock,0666", "port": 8003, "tag": "in-8003-tcp",
}
TO_EXIT_TMPL = {
    "tag": "to-exit-nl", "protocol": "vless",
    "settings": {"address": "nl.appaz.xyz", "port": 443,
                 "id": "9b19532a-9782-42ea-b948-9bac3f7424b8",
                 "flow": "xtls-rprx-vision", "encryption": "none",
                 "testseed": [900, 500, 900, 256]},
    "streamSettings": {"network": "tcp", "security": "tls", "finalmask": {"tcp": []},
                       "tlsSettings": {"serverName": "nl.appaz.xyz",
                                       "alpn": ["h2", "http/1.1"], "fingerprint": "firefox",
                                       "echConfigList": "", "verifyPeerCertByName": "",
                                       "pinnedPeerCertSha256": ""}},
}
VISION_TMPL = {
    "settings": json.dumps({"clients": [{"id": "old", "flow": "xtls-rprx-vision",
                                         "email": "e"}],
                            "decryption": "none", "fallbacks": []}),
    "stream_settings": json.dumps({"network": "tcp", "security": "tls",
        "tlsSettings": {"serverName": "nl.appaz.xyz", "alpn": ["h2", "http/1.1"],
                        "certificates": [{"certificateFile": "/etc/ssl/private/cert.crt",
                                          "keyFile": "/etc/ssl/private/private.key"}]}}),
    "sniffing": json.dumps({"enabled": True}), "allocate": json.dumps({}),
    "protocol": "vless", "remark": "vision", "listen": "1.2.3.4", "port": 10443,
    "tag": "inbound-10443",
}


# ── _exit_domain: домен (client_host) в приоритете над host (IP) ─────────────
def test_exit_domain_prefers_client_host_over_host():
    assert no._exit_domain({"host": "1.2.3.4", "client_host": "d.example"}) == "d.example"
    assert no._exit_domain({"host": "1.2.3.4", "client_host": ""}) == "1.2.3.4"
    assert no._exit_domain({"host": "", "client_host": ""}) == ""


# ── clone_* (клонирование живого эталона) ───────────────────────────────────
def test_clone_from_cdn_strips_clients_keeps_fork_fields():
    spec = no.clone_from_cdn_inbound(FROM_CDN_TMPL, 7, "Латвия", port=8017,
                                     listen="/run/xray/from-cdn-7.sock,0666", path="/exit-7")
    assert spec["remark"] == "Латвия | #7"                 # join-ключ /sub
    assert spec["tag"] == "in-8017-tcp"                    # формат форка (routing → сюда)
    assert spec["port"] == 8017
    assert spec["listen"] == "/run/xray/from-cdn-7.sock,0666"
    assert spec["settings"]["clients"] == []               # device-клиенты — через API
    xh = spec["stream_settings"]["xhttpSettings"]
    assert xh["path"] == "/exit-7"                         # переопределён по-exit
    # форк-поля перенесены из эталона дословно (в этом смысл клонирования)
    assert xh["scMaxBufferedPosts"] == 30
    assert xh["xPaddingBytes"] == "100-1000"
    assert xh["mode"] == "packet-up" and xh["xPaddingKey"] == "dc"
    # эталон не мутирован
    assert "clients" in json.loads(FROM_CDN_TMPL["settings"])


def test_clone_from_cdn_settings_as_dict_postgres_path():
    # На postgres settings — jsonb: dump-config отдаёт её ОБЪЕКТОМ (не строкой), и
    # клиентов НЕ стрипает (это делает клон). Проверяем, что clone справляется с dict.
    tmpl = dict(FROM_CDN_TMPL)
    tmpl["settings"] = {"clients": [{"id": "dev-1", "email": "u1"}],
                        "decryption": "none", "encryption": "none"}
    spec = no.clone_from_cdn_inbound(tmpl, 3, "NL", port=8013,
                                     listen="/run/xray/from-cdn-3.sock,0666", path="/exit-3")
    assert spec["settings"]["clients"] == []            # клон убрал device-клиентов
    assert spec["settings"]["decryption"] == "none"
    assert spec["settings"]["encryption"] == "none"     # прочие ключи settings целы
    assert spec["remark"] == "NL | #3" and spec["tag"] == "in-8013-tcp"


def test_clone_vision_inbound_empty_clients_and_domain():
    spec = no.clone_vision_inbound(VISION_TMPL, "BRIDGE-U", "lv.appaz.xyz", port=10443)
    # bridge-клиента вешает make_exit через 3x-ui API → в клон-спеке clients пуст
    assert spec["settings"]["clients"] == []
    assert spec["listen"] == ""                            # 0.0.0.0, не bind-IP эталона
    assert spec["tag"] == "inbound-10443"
    tls = spec["stream_settings"]["tlsSettings"]
    assert tls["serverName"] == "lv.appaz.xyz"
    assert tls["certificates"][0]["certificateFile"] == "/etc/ssl/private/cert.crt"


def test_clone_to_exit_outbound_flat_patch_keeps_fork_fields():
    ob = no.clone_to_exit_outbound(TO_EXIT_TMPL, "lv.appaz.xyz", 7, "BRIDGE-U")
    assert ob["tag"] == "to-exit-7"
    assert ob["settings"]["address"] == "lv.appaz.xyz"     # плоский формат форка
    assert ob["settings"]["id"] == "BRIDGE-U"
    assert ob["settings"]["flow"] == "xtls-rprx-vision"
    assert ob["settings"]["testseed"] == [900, 500, 900, 256]   # форк-поле сохранено
    ss = ob["streamSettings"]
    assert ss["tlsSettings"]["serverName"] == "lv.appaz.xyz"
    assert ss["tlsSettings"]["fingerprint"] == "firefox"        # сохранено
    assert ss["finalmask"] == {"tcp": []}                       # форк-поле сохранено
    # эталон НЕ мутирован (deepcopy)
    assert TO_EXIT_TMPL["settings"]["address"] == "nl.appaz.xyz" and TO_EXIT_TMPL["tag"] == "to-exit-nl"


def test_clone_to_exit_outbound_vnext_fallback():
    vnext_tmpl = {"tag": "to-exit-x", "protocol": "vless",
                  "settings": {"vnext": [{"address": "old", "port": 443,
                               "users": [{"id": "old", "flow": "xtls-rprx-vision"}]}]},
                  "streamSettings": {"tlsSettings": {"serverName": "old"}}}
    ob = no.clone_to_exit_outbound(vnext_tmpl, "new.example", 3, "NEW-U")
    v0 = ob["settings"]["vnext"][0]
    assert v0["address"] == "new.example" and v0["users"][0]["id"] == "NEW-U"
    assert ob["streamSettings"]["tlsSettings"]["serverName"] == "new.example"
    assert ob["tag"] == "to-exit-3"


# ── фолбэк-генераторы (в формате форка) ─────────────────────────────────────
def test_from_cdn_fallback_socket_and_no_clients():
    spec = no._from_cdn_inbound_spec(7, "Латвия", port=8017,
                                     listen="/run/xray/from-cdn-7.sock,0666",
                                     path="/exit-7", padding={"padding_key": "dc"})
    assert spec["remark"] == "Латвия | #7" and spec["tag"] == "in-8017-tcp"
    assert spec["listen"] == "/run/xray/from-cdn-7.sock,0666"
    assert spec["settings"]["clients"] == []               # без bridge-клиента
    xh = spec["stream_settings"]["xhttpSettings"]
    assert xh["path"] == "/exit-7" and xh["mode"] == "packet-up"
    assert xh["scMaxBufferedPosts"] == 30


def test_node_stream_for_path_sets_path_and_defaults_network():
    # Фаза 2 sync: подстановка path в нода-часть шаблона (инвариант = боевой jq node-agent).
    tmpl = {"network": "xhttp", "security": "tls",
            "xhttpSettings": {"mode": "packet-up", "path": "/etalon", "xPaddingKey": "dc"},
            "sockopt": {"tcpcongestion": "bbr"}}
    ss = no.node_stream_for_path(tmpl, "/exit-7")
    assert ss["xhttpSettings"]["path"] == "/exit-7"          # уникальный path подставлен
    assert ss["xhttpSettings"]["mode"] == "packet-up"        # остальное — дословно из шаблона
    assert ss["xhttpSettings"]["xPaddingKey"] == "dc"
    assert ss["sockopt"]["tcpcongestion"] == "bbr" and ss["security"] == "tls"
    # deep-copy: исходный шаблон не мутирован (важно — синк идёт по многим инбаундам)
    assert tmpl["xhttpSettings"]["path"] == "/etalon"


def test_node_stream_for_path_defaults_network_and_keeps_empty_path():
    # network проставляется если нет (как в стор-хелпере client_stream рендере)
    ss = no.node_stream_for_path({"xhttpSettings": {"mode": "packet-up"}}, "/exit-1")
    assert ss["network"] == "xhttp" and ss["xhttpSettings"]["path"] == "/exit-1"
    # пустой path не затираем (нечего сохранять → node-agent такой инбаунд пропустит)
    ss2 = no.node_stream_for_path({"network": "xhttp", "xhttpSettings": {"mode": "packet-up"}}, "")
    assert "path" not in ss2["xhttpSettings"]


def test_vision_outbound_fallback_is_flat_firefox():
    ob = no._vision_outbound_spec("U", "nl.appaz.xyz", 4)
    assert ob["tag"] == "to-exit-4" and ob["protocol"] == "vless"
    assert ob["settings"]["address"] == "nl.appaz.xyz"     # ПЛОСКИЙ, не vnext
    assert "vnext" not in ob["settings"]
    assert ob["settings"]["id"] == "U" and ob["settings"]["flow"] == "xtls-rprx-vision"
    assert ob["streamSettings"]["tlsSettings"]["fingerprint"] == "firefox"


def test_routing_rule_links_inbound_to_outbound():
    r = no._routing_rule("in-8014-tcp", 4)
    assert r["inboundTag"] == ["in-8014-tcp"] and r["outboundTag"] == "to-exit-4"


# ── lifeline: выделенный WS TG-only инбаунд + серверный whitelist-routing ────
def test_lifeline_inbound_spec_ws_over_socket():
    spec = no._lifeline_inbound_spec(port=10007, path="/api/lifeline",
                                     socket="/run/xray/lifeline.sock")
    assert spec["protocol"] == "vless"
    ss = spec["stream_settings"]
    assert ss["network"] == "ws"                      # за nginx, не raw TCP
    assert ss["security"] == "none"                   # TLS терминирует nginx
    assert ss["wsSettings"]["path"] == "/api/lifeline"
    assert spec["listen"] == "/run/xray/lifeline.sock,0666"   # сокет, не порт наружу
    assert spec["port"] == 10007 and spec["tag"] == "in-10007-ws"
    # clients=[] — общий LIFELINE_UUID вешает make_lifeline через 3x-ui API
    # (add_bridge_client, как make_exit) → и settings.clients, и реестр client_traffics
    assert spec["settings"]["clients"] == []


def test_lifeline_inbound_spec_loopback_fallback_without_socket():
    spec = no._lifeline_inbound_spec(port=10007, path="/p")
    assert spec["listen"] == "127.0.0.1"


def test_lifeline_routing_whitelist_scoped_and_block_last():
    rules = no._lifeline_routing_rules(
        "in-10007-ws",
        allow_domains=["geosite:telegram", "platega.io", "sihavpn.site"],
        allow_ips=["geoip:telegram"])
    # все правила ограничены inboundTag lifeline-инбаунда (не задеть другие)
    assert all(r["inboundTag"] == ["in-10007-ws"] for r in rules)
    # whitelist доменов → direct, включает платёжку и домен сайта
    assert rules[0]["domain"] == ["geosite:telegram", "platega.io", "sihavpn.site"]
    assert rules[0]["outboundTag"] == "direct"
    assert rules[1]["ip"] == ["geoip:telegram"] and rules[1]["outboundTag"] == "direct"
    # последнее — catch-all (без domain/ip) → block, строго после whitelist
    assert rules[-1]["outboundTag"] == "block"
    assert "domain" not in rules[-1] and "ip" not in rules[-1]
    block_idx = next(i for i, r in enumerate(rules) if r["outboundTag"] == "block")
    assert block_idx == len(rules) - 1


def test_lifeline_routing_no_ips_still_blocks_rest():
    rules = no._lifeline_routing_rules("t", allow_domains=["geosite:telegram"], allow_ips=[])
    assert [r["outboundTag"] for r in rules] == ["direct", "block"]


def test_lifeline_service_outbounds_direct_and_block():
    obs = {o["tag"]: o["protocol"] for o in no._lifeline_service_outbounds()}
    assert obs == {"direct": "freedom", "block": "blackhole"}


def test_make_lifeline_plan_single_verb_spec_roundtrip():
    plan = no.make_lifeline_plan(
        {"client_host": "nl.appaz.xyz"},
        allow_domains=["geosite:telegram", "platega.io"], allow_ips=["geoip:telegram"],
        port=10007, socket="/run/xray/lifeline.sock", path="/api/lifeline",
        client_uuid="aac45b7a-uuid", email="lifeline")
    assert len(plan) == 1 and plan[0].verb == "make-lifeline"
    spec = json.loads(base64.b64decode(plan[0].args[0]))
    assert spec["inbound"]["stream_settings"]["network"] == "ws"
    assert spec["inbound"]["tag"] == "in-10007-ws"
    assert spec["path"] == "/api/lifeline" and spec["socket"] == "/run/xray/lifeline.sock"
    # clients=[] — общий UUID вешает make_lifeline через API (add_bridge_client)
    assert spec["inbound"]["settings"]["clients"] == []
    # uuid/email в спеке — НЕ для записи клиента, а для само-очистки чужих инбаундов
    assert spec["lifeline_uuid"] == "aac45b7a-uuid" and spec["lifeline_email"] == "lifeline"
    # routing scoped по tag инбаунда, block последним; outbounds direct+block
    assert {r["inboundTag"][0] for r in spec["routing"]} == {"in-10007-ws"}
    assert spec["routing"][-1]["outboundTag"] == "block"
    assert {o["tag"] for o in spec["outbounds"]} == {"direct", "block"}


# ── make_exit_plan с эталоном → клон ────────────────────────────────────────
def test_make_exit_plan_clones_vision_when_template_given():
    plan = no.make_exit_plan({"client_host": "lv.appaz.xyz"}, ["9.9.9.9"],
                             bridge_uuid="BRIDGE-U", template=VISION_TMPL)
    spec = json.loads(base64.b64decode(plan[-1].args[0]))
    assert spec["settings"]["clients"] == []                    # bridge-клиента вешает make_exit через API
    assert spec["stream_settings"]["tlsSettings"]["serverName"] == "lv.appaz.xyz"
    assert spec["stream_settings"]["tlsSettings"]["certificates"][0]["keyFile"] \
        == "/etc/ssl/private/private.key"                        # cert из эталона


# ── _origin_add_exit_spec (композит) ────────────────────────────────────────
def test_origin_add_exit_spec_composite_fallback():
    spec = no._origin_add_exit_spec("BRIDGE", {"id": 7, "display_name": "Латвия",
                                    "client_host": "lv.appaz.xyz"}, base_port=8010,
                                    padding={"padding_key": "dc"})
    assert spec["exit_id"] == 7 and spec["path"] == "/exit-7"
    assert spec["port"] == 8017                             # base + exit_id (идемпотентно)
    assert spec["socket"] == "/run/xray/from-cdn-7.sock"
    assert spec["inbound"]["remark"] == "Латвия | #7"
    assert spec["inbound"]["tag"] == "in-8017-tcp"
    assert spec["outbound"]["tag"] == "to-exit-7"
    assert spec["outbound"]["settings"]["address"] == "lv.appaz.xyz"
    # routing ссылается на РЕАЛЬНЫЙ тег инбаунда
    assert spec["routing"]["inboundTag"] == ["in-8017-tcp"]
    assert spec["routing"]["outboundTag"] == "to-exit-7"


def test_origin_add_exit_spec_uses_templates_when_given():
    spec = no._origin_add_exit_spec("BRIDGE-U", {"id": 7, "display_name": "Латвия",
                                    "client_host": "lv.appaz.xyz"}, base_port=8010,
                                    padding={"padding_key": "dc"},
                                    templates={"from_cdn": FROM_CDN_TMPL, "to_exit": TO_EXIT_TMPL})
    # from-cdn клонирован: форк-поля из эталона, идентити переопределены
    xh = spec["inbound"]["stream_settings"]["xhttpSettings"]
    assert xh["scMaxBufferedPosts"] == 30 and xh["path"] == "/exit-7"
    assert spec["inbound"]["settings"]["clients"] == []
    assert spec["inbound"]["tag"] == "in-8017-tcp"
    # to-exit клонирован: testseed сохранён, address/id/tag переопределены
    assert spec["outbound"]["settings"]["testseed"] == [900, 500, 900, 256]
    assert spec["outbound"]["settings"]["address"] == "lv.appaz.xyz"
    assert spec["outbound"]["settings"]["id"] == "BRIDGE-U"
    assert spec["outbound"]["tag"] == "to-exit-7"


# ── link_origin_plan: порядок + порт по exit_id ─────────────────────────────
def test_link_origin_plan_order_and_ports_by_exit_id():
    origin = {"id": 1, "name": "origin"}
    exits = [{"id": 4, "name": "nl", "client_host": "nl.x"},
             {"id": 7, "name": "lv", "client_host": "lv.x"}]
    plan = no.link_origin_plan(origin, exits, "77.88.8.8", bridge_uuid="U",
                               base_port=8010, padding={"padding_key": "dc"})
    # migrate-sockets на origin первым → relay на каждом exit → origin-add-exit →
    # ОДИН финальный restart-xui на origin (батч)
    assert [(s.target, s.server_id, s.verb) for s in plan] == [
        ("origin", 1, "migrate-sockets"),
        ("exit", 4, "relay-add-origin"), ("exit", 7, "relay-add-origin"),
        ("origin", 1, "origin-add-exit"), ("origin", 1, "origin-add-exit"),
        ("origin", 1, "restart-xui"),
    ]
    assert plan[1].args == ["77.88.8.8"]
    s_nl = json.loads(base64.b64decode(plan[3].args[0]))
    s_lv = json.loads(base64.b64decode(plan[4].args[0]))
    assert s_nl["port"] == 8014 and s_nl["exit_id"] == 4          # base + exit_id
    assert s_lv["port"] == 8017 and s_lv["exit_id"] == 7
    assert s_nl["socket"] == "/run/xray/from-cdn-4.sock"


def test_link_origin_plan_port_stable_regardless_of_exit_order():
    # тот же exit #7 при РАЗНОМ составе списка → тот же порт (по exit_id, не индекс) —
    # иначе смена состава exits создавала бы дубли (баг base+index)
    def port_last(pl):
        oae = [s for s in pl if s.verb == "origin-add-exit"]   # -1 теперь restart-xui
        return json.loads(base64.b64decode(oae[-1].args[0]))["port"]
    p1 = no.link_origin_plan({"id": 1}, [{"id": 7, "client_host": "lv.x"}], "1.1.1.1",
                             bridge_uuid="U", base_port=8010, padding={"padding_key": "dc"})
    p2 = no.link_origin_plan({"id": 1}, [{"id": 4, "client_host": "nl.x"},
                                         {"id": 7, "client_host": "lv.x"}], "1.1.1.1",
                             bridge_uuid="U", base_port=8010, padding={"padding_key": "dc"})
    assert port_last(p1) == 8017 and port_last(p2) == 8017


def test_link_origin_plan_remark_parsed_by_bypass_marker():
    # КОНТРАКТ: remark из оркестратора → bypass.parse_conn_marker понимает exit_id
    from stores import bypass
    plan = no.link_origin_plan({"id": 1, "name": "o"},
                               [{"id": 42, "display_name": "Свобода", "client_host": "e.x"}],
                               "77.88.8.8", bridge_uuid="U", base_port=8010,
                               padding={"padding_key": "dc"})
    oae = [s for s in plan if s.verb == "origin-add-exit"]   # -1 теперь restart-xui
    spec = json.loads(base64.b64decode(oae[-1].args[0]))
    mk = bypass.parse_conn_marker(spec["inbound"]["remark"])
    assert mk["kind"] == "exit" and mk["exit_id"] == 42 and mk["name"] == "Свобода"


def test_link_origin_plan_batches_xui_restart():
    # БАТЧ: каждый origin-add-exit несёт --no-restart (рестарт отложен), а в конце —
    # ровно ОДИН restart-xui на origin (N exit'ов → 1 рестарт = 1 моргание, не N).
    origin = {"id": 1}
    exits = [{"id": 4, "client_host": "nl.x"}, {"id": 7, "client_host": "lv.x"}]
    plan = no.link_origin_plan(origin, exits, "77.88.8.8", bridge_uuid="U",
                               base_port=8010, padding={"padding_key": "dc"})
    oae = [s for s in plan if s.verb == "origin-add-exit"]
    assert oae and all(s.args[-1] == "--no-restart" for s in oae)  # у всех отложен
    restarts = [s for s in plan if s.verb == "restart-xui"]
    assert len(restarts) == 1                                      # ровно один
    assert restarts[0].server_id == 1 and plan[-1].verb == "restart-xui"  # на origin, в конце
    # без exit'ов — нет ни origin-add-exit, ни финального рестарта (нечего связывать)
    empty = no.link_origin_plan(origin, [], "77.88.8.8", bridge_uuid="U",
                                base_port=8010, padding={"padding_key": "dc"})
    assert not any(s.verb == "restart-xui" for s in empty)


# ── partition_ready_exits: связываем только exit'ы с Vision-инбаундом ─────────
def test_partition_ready_exits_splits_by_vision():
    exits = [{"id": 1, "client_host": "a"}, {"id": 2, "client_host": "b"},
             {"id": 3, "client_host": "c"}]
    ready, no_vision = no.partition_ready_exits(exits, {1: True, 2: False})  # 3 нет в карте
    assert [e["id"] for e in ready] == [1]      # только с Vision
    assert no_vision == [2, 3]                   # без Vision + отсутствующий → не готовы


def test_partition_ready_exits_all_and_none():
    exits = [{"id": 4}, {"id": 5}]
    ready, nv = no.partition_ready_exits(exits, {4: True, 5: True})
    assert [e["id"] for e in ready] == [4, 5] and nv == []
    ready2, nv2 = no.partition_ready_exits(exits, {})   # ни у кого нет Vision
    assert ready2 == [] and nv2 == [4, 5]


# ── classify_stale_exits: три кейса недействительной связи origin↔exit ────────
def _srv(sid, *, active=True, origin=False, host="d.example", chost=None):
    s = {"id": sid, "is_active": active, "is_origin": origin, "host": host}
    if chost is not None:
        s["client_host"] = chost
    return s


def test_classify_stale_gone_and_disabled():
    # 1 активен (адрес совпадает) → keep; 2 нет в БД → gone; 3 выключен → disabled;
    # 4 помечен origin (больше не exit) → disabled.
    servers = {1: _srv(1, chost="nl.example"),
               3: _srv(3, active=False, chost="de.example"),
               4: _srv(4, origin=True, chost="fr.example")}
    addrs = {"1": "nl.example", "3": "de.example", "4": "fr.example"}
    b = no.classify_stale_exits({1, 2, 3, 4}, servers, addrs, relink=True)
    assert b["gone"] == [2]
    assert b["disabled"] == [3, 4]
    assert b["keep"] == [1]
    assert b["repoint"] == []


def test_classify_stale_repoint_on_domain_change():
    # exit активен, но адрес to-exit на origin устарел (старый домен) → repoint при relink.
    servers = {1: _srv(1, chost="new.example"), 2: _srv(2, chost="same.example")}
    addrs = {"1": "old.example", "2": "same.example"}
    b = no.classify_stale_exits({1, 2}, servers, addrs, relink=True)
    assert b["repoint"] == [1] and b["keep"] == [2]
    # relink=False → смену домена НЕ трогаем (удалять без замены нельзя) → keep
    b2 = no.classify_stale_exits({1, 2}, servers, addrs, relink=False)
    assert b2["repoint"] == [] and b2["keep"] == [1, 2]


def test_classify_stale_no_addr_is_not_repoint():
    # dump-config не вернул адрес (пусто) → НЕ флагаем repoint (ложное срабатывание).
    servers = {1: _srv(1, chost="nl.example")}
    b = no.classify_stale_exits({1}, servers, {}, relink=True)
    assert b["repoint"] == [] and b["keep"] == [1]
    # int-ключи адресов тоже поддержаны (не только строковые из JSON)
    b2 = no.classify_stale_exits({1}, servers, {1: "old.example"}, relink=True)
    assert b2["repoint"] == [1]


def test_classify_stale_force_repoint_without_addrs():
    # force_repoint (enroll: адрес exit сменился) → repoint ДАЖЕ без to_exit_addrs (старый
    # агент origin не отдаёт адреса), если exit в linked и активен.
    servers = {1: _srv(1, chost="nl.example"), 2: _srv(2, chost="lv.example")}
    b = no.classify_stale_exits({1, 2}, servers, {}, relink=True, force_repoint={1})
    assert b["repoint"] == [1] and b["keep"] == [2]
    # force_repoint НЕ воскрешает удалённый/выключенный (gone/disabled важнее)
    servers2 = {1: _srv(1, active=False, chost="x")}
    b2 = no.classify_stale_exits({1}, servers2, {}, relink=True, force_repoint={1})
    assert b2["disabled"] == [1] and b2["repoint"] == []
    # relink=False → force тоже не repoint (нечем заменить)
    b3 = no.classify_stale_exits({1}, servers, {}, relink=False, force_repoint={1})
    assert b3["repoint"] == [] and b3["keep"] == [1]


def test_classify_stale_force_all_semantics():
    # Кнопка «Пере-связать принудительно» = clean_origin_exits(force_all=True) → в classify
    # уходит force_repoint=set(linked): ВСЕ активные размеченные exit'ы → repoint (даже без
    # to_exit_addrs — старый агент origin), а gone/disabled отфильтрованы как обычно.
    servers = {1: _srv(1, chost="nl.example"), 2: _srv(2, chost="lv.example"),
               3: _srv(3, active=False, chost="x")}  # 3 выключен, 4 удалён (нет в БД)
    linked = {1, 2, 3, 4}
    b = no.classify_stale_exits(linked, servers, {}, relink=True, force_repoint=set(linked))
    assert b["repoint"] == [1, 2]   # оба активных пере-связываются принудительно
    assert b["disabled"] == [3] and b["gone"] == [4] and b["keep"] == []


# ── гард от параллельных живых прогонов ──────────────────────────────────────
def test_provision_guard_blocks_second_until_release():
    sid = 424242
    assert no._try_acquire_provision(sid) is True     # заняли слот
    assert no._try_acquire_provision(sid) is False    # второй прогон — занято
    no._release_provision(sid)
    assert no._try_acquire_provision(sid) is True      # после release — свободно
    no._release_provision(sid)


# ── _find_vision_template: параллельно + короткий таймаут + ранний выход ──────
@pytest.mark.asyncio
async def test_find_vision_template_parallel_early_exit(monkeypatch):
    seen_timeouts = []

    async def fake_run(server, verb, *a, timeout=None):
        seen_timeouts.append(timeout)
        vis = {"port": 10443, "remark": "from-origin-vision"} if server["id"] == 2 else None
        return no.node_ssh.NodeResult(ok=True, data={"vision": vis})

    monkeypatch.setattr(no.node_ssh, "run", fake_run)
    servers = [
        {"id": 1, "is_active": True},
        {"id": 2, "is_active": True},                 # у этого есть vision
        {"id": 9, "is_origin": True, "is_active": True},   # origin — пропускаем
        {"id": 5, "is_active": False},                # выключен — пропускаем
    ]
    tmpl = await no._find_vision_template(servers, exclude_id=99)
    assert tmpl == {"port": 10443, "remark": "from-origin-vision"}
    assert 15 in seen_timeouts                         # короткий пробный таймаут, не 60с


@pytest.mark.asyncio
async def test_find_vision_template_none_when_no_vision(monkeypatch):
    async def fake_run(server, verb, *a, timeout=None):
        return no.node_ssh.NodeResult(ok=True, data={"vision": None})

    monkeypatch.setattr(no.node_ssh, "run", fake_run)
    servers = [{"id": 1, "is_active": True}, {"id": 2, "is_active": True}]
    assert await no._find_vision_template(servers, exclude_id=99) is None


# ── Часть 2: спека set-sub-proxy (sub_proxy_spec) ──
def test_sub_proxy_spec_valid():
    s = no.sub_proxy_spec("Ab3xK9m2", "https://sihavpn.site", dry_run=True)
    assert s == {"sub_path": "Ab3xK9m2", "master": "sihavpn.site", "dry_run": True}


def test_sub_proxy_spec_strips_scheme_and_path():
    # master из полного URL → только хост
    s = no.sub_proxy_spec("Ab3xK9m2", "https://sihavpn.site/cabinet/", dry_run=False)
    assert s["master"] == "sihavpn.site" and s["dry_run"] is False


def test_sub_proxy_spec_remove_ignores_path_master():
    s = no.sub_proxy_spec("", "", dry_run=False, remove=True)
    assert s == {"remove": True, "dry_run": False}


def test_sub_proxy_spec_bad_path_raises():
    with pytest.raises(ValueError):
        no.sub_proxy_spec("short", "sihavpn.site")
    with pytest.raises(ValueError):
        no.sub_proxy_spec("Ab3xK9m2", "bad host!")   # пробел/символ в хосте


def test_sub_proxy_spec_b64_roundtrips():
    import base64 as _b64
    import json as _json
    s = no.sub_proxy_spec("Ab3xK9m2", "sihavpn.site")
    enc = no._spec_b64(s)
    assert _json.loads(_b64.b64decode(enc)) == s


# ── panel-over-443: спека set-panel-proxy (panel_proxy_spec) ──
def test_panel_proxy_spec_valid():
    s = no.panel_proxy_spec("aB3xK9m2Qw7zLp0r", dry_run=True)   # 16 симв.
    assert s == {"proxy_path": "aB3xK9m2Qw7zLp0r", "dry_run": True}


def test_panel_proxy_spec_with_allow_ip():
    s = no.panel_proxy_spec("aB3xK9m2Qw7zLp0r", "203.0.113.9", dry_run=False)
    assert s == {"proxy_path": "aB3xK9m2Qw7zLp0r", "dry_run": False,
                 "allow_ip": "203.0.113.9"}


def test_panel_proxy_spec_remove_ignores_path():
    s = no.panel_proxy_spec("", dry_run=False, remove=True)
    assert s == {"remove": True, "dry_run": False}


def test_panel_proxy_spec_bad_path_raises():
    with pytest.raises(ValueError):
        no.panel_proxy_spec("short")                       # < 16 символов
    with pytest.raises(ValueError):
        no.panel_proxy_spec("has space in it!!!!!!")       # не alnum
    with pytest.raises(ValueError):
        no.panel_proxy_spec("x" * 129)                     # > 128


def test_panel_proxy_spec_bad_ip_raises():
    with pytest.raises(ValueError):
        no.panel_proxy_spec("aB3xK9m2Qw7zLp0r", "not-an-ip")


def test_panel_proxy_spec_blank_ip_omitted():
    # Пустой allow_ip → ключ не добавляем (граница = секретный путь + API-токен).
    s = no.panel_proxy_spec("aB3xK9m2Qw7zLp0r", "  ", dry_run=True)
    assert "allow_ip" not in s


def test_panel_proxy_spec_b64_roundtrips():
    import base64 as _b64
    import json as _json
    s = no.panel_proxy_spec("aB3xK9m2Qw7zLp0r", "203.0.113.9")
    enc = no._spec_b64(s)
    assert _json.loads(_b64.b64decode(enc)) == s


# ── partition_agent_targets (кнопка «Обновить агент»: выключенные — не трогаем) ──
def test_partition_agent_targets_skips_disabled_and_hostless():
    servers = [
        {"id": 1, "name": "nl", "host": "1.2.3.4", "is_active": True},
        {"id": 7, "name": "Sweden", "host": "193.25.216.68", "is_active": False},
        {"id": 9, "display_name": "no-host", "host": "", "is_active": True},
    ]
    eligible, skipped = no.partition_agent_targets(servers)
    assert [s["id"] for s in eligible] == [1]
    by_id = {s["server_id"]: s for s in skipped}
    assert by_id[7]["reason"] == "выключен"
    assert by_id[7]["name"] == "Sweden"
    assert by_id[9]["reason"] == "нет ssh-хоста"       # включён, но без адреса


def test_partition_agent_targets_ssh_host_preferred_and_name_fallback():
    # ssh_host перекрывает host; имя — display_name → name → #id
    servers = [
        {"id": 2, "ssh_host": "10.0.0.2", "host": "", "is_active": True},
        {"id": 3, "is_active": True},                  # нет ни ssh_host, ни host → skip
    ]
    eligible, skipped = no.partition_agent_targets(servers)
    assert [s["id"] for s in eligible] == [2]
    assert skipped[0]["server_id"] == 3 and skipped[0]["name"] == "#3"


def test_partition_agent_targets_empty():
    assert no.partition_agent_targets([]) == ([], [])


# ── valid_ipv4 (гейт set_node_ingress_ip/set_node_egress_ip) ──
def test_valid_ipv4_accepts_good():
    assert no.valid_ipv4("203.0.113.10") is True
    assert no.valid_ipv4("1.2.3.4") is True
    assert no.valid_ipv4("255.255.255.255") is True
    assert no.valid_ipv4("  10.0.0.1  ") is True   # трим


def test_valid_ipv4_rejects_bad():
    assert no.valid_ipv4("999.1.1.1") is False      # октет >255
    assert no.valid_ipv4("1.2.3") is False          # неполный
    assert no.valid_ipv4("1.2.3.4.5") is False      # лишний октет
    assert no.valid_ipv4("1.2.3.x") is False        # не цифры
    assert no.valid_ipv4("1.2.3.4444") is False     # >3 цифр
    assert no.valid_ipv4("") is False
    assert no.valid_ipv4(None) is False


# ── egress_tunnel_spec (IPIP egress exit→бек: детерминированные /30 по exit_id) ──
def test_egress_tunnel_spec_basic():
    s = no.egress_tunnel_spec(5)
    assert s["exit_tun_name"] == "siha-egress"
    assert s["back_tun_name"] == "siha-egr-5"
    assert s["back_cidr"] == "10.201.0.21/30"   # off=20 → o4=20, back=.21
    assert s["exit_cidr"] == "10.201.0.22/30"   # exit=.22
    assert s["back_ip"] == "10.201.0.21"
    assert s["exit_ip"] == "10.201.0.22"
    assert s["table_id"] == 51 and s["fwmark"] == "0x1"


def test_egress_tunnel_spec_unique_per_exit_no_collision():
    # разные exit_id → разные /30-подсети (один бек обслуживает много exit'ов)
    nets = {no.egress_tunnel_spec(i)["back_cidr"] for i in range(1, 60)}
    assert len(nets) == 59          # все уникальны
    names = {no.egress_tunnel_spec(i)["back_tun_name"] for i in range(1, 60)}
    assert len(names) == 59         # имена на беке уникальны


def test_egress_tunnel_spec_crosses_octet():
    # exit_id, где off пересекает 256 → o3 инкрементится, /30 всё ещё валиден
    s = no.egress_tunnel_spec(64)   # off=256 → o3=1, o4=0
    assert s["back_ip"] == "10.201.1.1"
    assert s["exit_ip"] == "10.201.1.2"


def test_egress_tunnel_spec_octet4_stays_aligned():
    # o4 всегда кратен 4 (шаг off=4) → back=.o4+1, exit=.o4+2, broadcast=.o4+3 внутри /30
    for i in range(1, 300):
        s = no.egress_tunnel_spec(i)
        o4 = int(s["back_ip"].split(".")[3]) - 1
        assert o4 % 4 == 0 and o4 <= 252


# ── _bek_pseudo_server (бек = поля карточки exit, SSH-псевдосервер) ──
def test_bek_pseudo_server():
    import core.config as _c
    s = no._bek_pseudo_server(5, "9.9.9.9", 2250)
    assert s["host"] == "9.9.9.9" and s["ssh_port"] == 2250
    assert s["id"] == -5                       # синтетический, не пересекается с реальными
    # пустой/битый порт → дефолт NODE_SSH_PORT
    assert no._bek_pseudo_server(7, "1.1.1.1", None)["ssh_port"] == _c.NODE_SSH_PORT
    assert no._bek_pseudo_server(7, "1.1.1.1", "bad")["ssh_port"] == _c.NODE_SSH_PORT


# ── egress_setup_bek_spec (мастер→exit→бек: exit гонит egress-gw на бек egress-ключом) ──
def test_egress_setup_bek_spec():
    gw = {"peer_ip": "1.2.3.4", "tun_name": "siha-egr-5", "tun_local": "10.201.0.1/30",
          "tun_remote": "10.201.0.2", "dry_run": False, "remove": False}
    s = no.egress_setup_bek_spec("9.9.9.9", 2250, gw)
    assert s["bek_host"] == "9.9.9.9" and s["bek_ssh_port"] == 2250
    assert s["gw_spec"] == gw                       # gw-спека прокинута как есть (та же, что egress-gw)
    assert s["gw_spec"] is not gw                   # копия (не мутируем вход)


def test_egress_setup_bek_spec_port_fallback():
    import core.config as _c
    # пустой/битый порт → дефолт NODE_SSH_PORT (а не падение); host тримится
    s = no.egress_setup_bek_spec(" 9.9.9.9 ", None, {})
    assert s["bek_host"] == "9.9.9.9" and s["bek_ssh_port"] == _c.NODE_SSH_PORT
    assert no.egress_setup_bek_spec("x", "bad", {})["bek_ssh_port"] == _c.NODE_SSH_PORT


# ── beks_from_servers / net_stabilize_spec (эпик net-stabilize, ноя-2026) ────
def test_beks_from_servers():
    servers = [
        {"id": 4, "name": "NL", "is_active": True, "bek_host": "217.60.98.42", "bek_ssh_port": 1922},
        {"id": 5, "name": "FI", "is_active": True, "bek_host": "", "bek_ssh_port": None},   # нет бека
        {"id": 6, "name": "US", "is_active": False, "bek_host": "9.9.9.9", "bek_ssh_port": 22},  # выключен
        {"id": 7, "name": "FR", "is_active": True, "bek_host": "8.8.8.8"},  # порт по умолчанию 22
    ]
    out = no.beks_from_servers(servers)
    ids = {b["exit_id"] for b in out}
    assert ids == {4, 7}                       # только активные с bek_host
    nl = next(b for b in out if b["exit_id"] == 4)
    assert nl["bek_host"] == "217.60.98.42" and nl["bek_ssh_port"] == 1922
    fr = next(b for b in out if b["exit_id"] == 7)
    assert fr["bek_ssh_port"] == 22            # дефолт порта
    assert no.beks_from_servers([]) == []


def test_net_stabilize_spec():
    d = no.net_stabilize_spec(dry_run=True)
    assert d == {"dry_run": True, "detect": False, "accept_ra_off": False, "swap_enable": True}
    # accept_ra по умолчанию НЕ трогаем (IPv6 жив); меняется только явным флагом
    assert no.net_stabilize_spec(dry_run=False, accept_ra_off=True)["accept_ra_off"] is True
    assert no.net_stabilize_spec(swap_enable=False)["swap_enable"] is False


def test_lifeline_matchers_round_trip_without_implicit_prefixes():
    from stores.subscription_policy import domains
    raw=" GeoSite:TELEGRAM, FULL:PlateGa.io , LAVA.TOP \r\ndomain:lava.TOP,\nfull:shop.example.org, geosite:category-x_2@cn"
    expected=["geosite:telegram","full:platega.io","lava.top","domain:lava.top",
              "full:shop.example.org","geosite:category-x_2@cn"]
    assert domains("lava.top, lava.top")==["lava.top","lava.top"]
    assert domains(raw)==domains([raw])==domains(expected)==expected
    assert domains(" \n,,")==[]
    plan=no.make_lifeline_plan({},allow_domains=raw,allow_ips=["geoip:telegram"],
                               port=10007,path="/test",socket="/run/xray/test.sock")
    rules=json.loads(base64.b64decode(plan[0].args[0]))["routing"]
    assert rules[0]["domain"]==expected and rules[0]["outboundTag"]=="direct"
    assert rules[1]["ip"]==["geoip:telegram"] and rules[1]["outboundTag"]=="direct"
    assert rules[2]["outboundTag"]=="block"
    assert all(r["inboundTag"]==["in-10007-ws"] for r in rules)


@pytest.mark.parametrize("bad",["geosite:","geosite:@telegram","geosite:-telegram","geosite:a;b",
    "geosite:x$(whoami)","geosite:foo bar","geosite:hello.world","geosite:xx/zz","domain:",
    "domain:*.example.org","full:domain:a.org","full:example.org:443","https://example.org",
    "regexp:.*","two.example three.example","127.0.0.1","bad\x00value","domain: example.org"])
def test_lifeline_invalid_matcher_position(bad):
    from stores.subscription_policy import DomainListError,domains
    with pytest.raises(DomainListError) as err:
        domains(["ok.example", "first.example, "+bad])
    assert (err.value.line,err.value.position)==(2,2)
    assert "Строка 2" in str(err.value)
