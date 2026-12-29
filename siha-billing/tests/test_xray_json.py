"""Тесты генерации JSON-подписки (panel/xray_json.py): парсинг URI в outbound,
сборка контейнера (observatory/balancer) и вариантов INCY/HAPP/generic.

Структура выверена по рабочему шаблону провайдера (форк xray-core):
  • hysteria = protocol "hysteria" (v2) + finalmask.salamander, НЕ "hysteria2";
  • vless = стандартный vnext;
  • INCY берёт имя из тега первого outbound'а → tag[0]=display_name, прочие —
    ASCII без пересечения по префиксу (иначе observatory пингует только первый).
"""
from __future__ import annotations

import json

import pytest

from panel import xray_json

_VLESS_WS = ("vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443"
             "?type=ws&security=tls&sni=example.com&path=%2Fws&host=example.com&fp=chrome#NL-ws")
_VLESS_REALITY = ("vless://22222222-2222-2222-2222-222222222222@1.2.3.4:8443"
                  "?type=tcp&security=reality&flow=xtls-rprx-vision&pbk=PUBKEY&fp=chrome"
                  "&sni=www.apple.com&sid=abcd#NL-reality")
_HY2 = "hysteria2://pass%21word@1.2.3.4:443/?sni=example.com&insecure=1#NL-hy"
_HY2_OBFS = "hysteria2://pw@1.2.3.4:443/?sni=ex.com&obfs=salamander&obfs-password=obfspw#h"
_VLESS_XHTTP = ("vless://33333333-3333-3333-3333-333333333333@nl.appaz.xyz:443"
                "?type=xhttp&security=tls&sni=nl.appaz.xyz"
                "&path=%2Fapi%2Fsync%2Fstate&host=nl.appaz.xyz#NL-xhttp")
_VLESS_GRPC = ("vless://44444444-4444-4444-4444-444444444444@lv.appaz.xyz:443"
               "?type=grpc&security=tls&sni=lv.appaz.xyz&serviceName=chri-grpc"
               "&fp=randomized#LV-grpc")

_PROXY = ("direct", "block")   # служебные outbound'ы (не proxy)


def _proxies(prof):
    return [o for o in prof["outbounds"] if o["tag"] not in _PROXY]


@pytest.fixture(autouse=True)
def _no_decoy(monkeypatch):
    """По умолчанию тесты проверяют «чистый» контейнер (без decoy); тесты decoy
    включают его явно. Так механика observatory/тегов проверяется в изоляции.
    SUB_JSON_DECOY_URI гасим в "" → включённый decoy = синтетический (127.0.0.1),
    не зависим от настроек конкретного проекта."""
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_REALITY", False)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_URI", "")


# ═════════════ uri_to_outbound ═════════════


def test_vless_ws_tls():
    ob = xray_json.uri_to_outbound(_VLESS_WS, "t")
    assert ob["protocol"] == "vless"
    v = ob["settings"]["vnext"][0]
    assert v["address"] == "1.2.3.4" and v["port"] == 443
    assert v["users"][0]["id"] == "11111111-1111-1111-1111-111111111111"
    assert "flow" not in v["users"][0]
    ss = ob["streamSettings"]
    assert ss["network"] == "ws" and ss["security"] == "tls"
    assert ss["tlsSettings"]["serverName"] == "example.com"
    assert ss["wsSettings"]["path"] == "/ws"
    assert ss["wsSettings"]["headers"]["Host"] == "example.com"


def test_vless_reality():
    ob = xray_json.uri_to_outbound(_VLESS_REALITY, "t")
    v = ob["settings"]["vnext"][0]
    assert v["port"] == 8443
    assert v["users"][0]["flow"] == "xtls-rprx-vision"
    r = ob["streamSettings"]["realitySettings"]
    assert ob["streamSettings"]["security"] == "reality"
    assert r["publicKey"] == "PUBKEY" and r["shortId"] == "abcd"
    assert r["serverName"] == "www.apple.com" and r["show"] is False


def test_hysteria_outbound():
    # hysteria2:// → protocol "hysteria" (v2), не "hysteria2"
    ob = xray_json.uri_to_outbound(_HY2, "t")
    assert ob["protocol"] == "hysteria"
    assert ob["settings"] == {"address": "1.2.3.4", "port": 443, "version": 2}
    ss = ob["streamSettings"]
    assert ss["network"] == "hysteria" and ss["security"] == "tls"
    assert ss["tlsSettings"]["serverName"] == "example.com"
    assert ss["tlsSettings"]["allowInsecure"] is True
    assert ss["hysteriaSettings"] == {"auth": "pass!word", "version": 2, "udpIdleTimeout": 120}
    assert "finalmask" not in ss          # без obfs


def test_hysteria_salamander_obfs():
    ss = xray_json.uri_to_outbound(_HY2_OBFS, "t")["streamSettings"]
    fm = ss["finalmask"]["udp"][0]
    assert fm["type"] == "salamander"
    assert fm["settings"]["password"] == "obfspw"


# ═════════════ xHTTP keepalive (починка HAPP idle-обрывов) ═════════════
def test_xhttp_keepalive_on_by_default(monkeypatch):
    # SUB_JSON_XHTTP_KEEPALIVE=True → xhttp-outbound пиннит packet-up + xmux + sc*
    # (1:1 с рабочим per-connection конфигом; держит соединение тёплым на простое).
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    xs = xray_json.uri_to_outbound(_VLESS_XHTTP, "t")["streamSettings"]["xhttpSettings"]
    assert xs["path"] == "/api/sync/state" and xs["host"] == "nl.appaz.xyz"
    assert xs["mode"] == "packet-up"
    assert xs["extra"]["mode"] == "packet-up"
    assert xs["extra"]["xmux"]["hKeepAlivePeriod"] == 30
    assert xs["extra"]["xmux"]["maxConnections"] == "4"
    assert xs["scMaxEachPostBytes"] == 1000000


def test_xhttp_keepalive_off_is_bare(monkeypatch):
    # OFF = прежнее голое поведение {path,host} (мгновенный откат).
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", False)
    xs = xray_json.uri_to_outbound(_VLESS_XHTTP, "t")["streamSettings"]["xhttpSettings"]
    assert xs == {"path": "/api/sync/state", "host": "nl.appaz.xyz"}


def test_grpc_gets_alpn_h2():
    # gRPC поверх TLS обязан согласовать ALPN h2, иначе строгий клиент (INCY)
    # роняет весь профиль контейнера (симптом: работает только не-grpc сервер).
    ss = xray_json.uri_to_outbound(_VLESS_GRPC, "t")["streamSettings"]
    assert ss["network"] == "grpc"
    assert ss["grpcSettings"]["serviceName"] == "chri-grpc"
    assert ss["tlsSettings"]["alpn"] == ["h2"]
    # fp=randomized рандомизирует ALPN (uTLS) и стирает h2 → демоутим на
    # randomizednoalpn, чтобы наш h2 реально ушёл (иначе grpc не встаёт на INCY).
    assert ss["tlsSettings"]["fingerprint"] == "randomizednoalpn"


def test_grpc_keeps_node_alpn_if_present():
    # Если нода прислала свой alpn — не перетираем.
    uri = ("vless://55555555-5555-5555-5555-555555555555@lv.appaz.xyz:443"
           "?type=grpc&security=tls&sni=lv.appaz.xyz&serviceName=s&alpn=h2,http%2F1.1#g")
    ss = xray_json.uri_to_outbound(uri, "t")["streamSettings"]
    assert ss["tlsSettings"]["alpn"] == ["h2", "http/1.1"]


def test_xhttp_keepalive_is_deep_copied(monkeypatch):
    # Мутация одного outbound не должна протекать в константу/другие outbound'ы.
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    a = xray_json.uri_to_outbound(_VLESS_XHTTP, "t")["streamSettings"]["xhttpSettings"]
    a["extra"]["xmux"]["hKeepAlivePeriod"] = 999
    b = xray_json.uri_to_outbound(_VLESS_XHTTP, "t")["streamSettings"]["xhttpSettings"]
    assert b["extra"]["xmux"]["hKeepAlivePeriod"] == 30


# ═════════════ policy relax (тайминги полузакрытых соединений) ═════════════
def test_policy_default_level0_lenient(monkeypatch):
    # policy на level "0" (применяется ко всем — раньше была "8" и мёртвая).
    # Дефолт uplinkOnly/downlinkOnly=0 (= xray-дефолты 2/5), handshake 10, bufferSize 16.
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_RELAX", False)
    lvl = xray_json._policy()["levels"]["0"]
    assert lvl["uplinkOnly"] == 0 and lvl["downlinkOnly"] == 0
    assert lvl["connIdle"] == 300 and lvl["handshake"] == 10
    assert lvl["bufferSize"] == 16


def test_policy_relax_applies_config_values(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_RELAX", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_UPLINK_ONLY", 2)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_DOWNLINK_ONLY", 5)
    lvl = xray_json._policy()["levels"]["0"]
    assert lvl["uplinkOnly"] == 2 and lvl["downlinkOnly"] == 5
    # connIdle/handshake не трогаем.
    assert lvl["connIdle"] == 300 and lvl["handshake"] == 10


def test_policy_relax_custom_values(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_RELAX", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_UPLINK_ONLY", 0)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_DOWNLINK_ONLY", 0)
    lvl = xray_json._policy()["levels"]["0"]
    assert lvl["uplinkOnly"] == 0 and lvl["downlinkOnly"] == 0


def test_policy_does_not_mutate_constant(monkeypatch):
    # _policy() отдаёт deep-copy — константа _POLICY не портится.
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_RELAX", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_UPLINK_ONLY", 9)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_POLICY_DOWNLINK_ONLY", 9)
    xray_json._policy()
    assert xray_json._POLICY["levels"]["0"]["uplinkOnly"] == 0
    assert xray_json._POLICY["levels"]["0"]["downlinkOnly"] == 0


# ═════════════ observatory interval (общий + отдельный для HAPP) ═════════════
def _mk_intervals(monkeypatch, common="5m", happ="1m"):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_INTERVAL", common)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_INTERVAL_HAPP", happ)


def test_observatory_interval_happ_vs_common(monkeypatch):
    _mk_intervals(monkeypatch, common="5m", happ="1m")
    assert xray_json._observatory_interval("happ") == "1m"
    assert xray_json._observatory_interval("incy") == "5m"
    assert xray_json._observatory_interval("generic") == "5m"


def test_observatory_interval_happ_empty_falls_back_to_common(monkeypatch):
    _mk_intervals(monkeypatch, common="3m", happ="")
    assert xray_json._observatory_interval("happ") == "3m"


def test_observatory_interval_common_empty_hard_default(monkeypatch):
    _mk_intervals(monkeypatch, common="", happ="")
    assert xray_json._observatory_interval("happ") == "5m"
    assert xray_json._observatory_interval("generic") == "5m"


def test_build_profile_happ_gets_happ_interval(monkeypatch):
    # HAPP-контейнер (burstObservatory) получает HAPP-интервал, generic — общий.
    _mk_intervals(monkeypatch, common="5m", happ="1m")
    ph = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "happ")
    assert ph["burstObservatory"]["pingConfig"]["interval"] == "1m"
    pg = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "generic")
    assert pg["burstObservatory"]["pingConfig"]["interval"] == "5m"


# ═════════════ observatory timeout (ping-зонд, глобальный + пер-пул) ══════════
def test_observatory_timeout_global_and_default(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_TIMEOUT", "10s")
    assert xray_json._observatory_timeout() == "10s"          # глобальный флаг
    assert xray_json._observatory_timeout({"observatory_timeout": "7s"}) == "7s"  # пер-пул перекрыл
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_TIMEOUT", "")
    assert xray_json._observatory_timeout() == "5s"           # пусто → жёсткий дефолт


def test_build_profile_timeout_in_pingconfig(monkeypatch):
    # burstObservatory.pingConfig.timeout берётся из флага (раньше был хардкод 5s).
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_TIMEOUT", "10s")
    p = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "generic")
    assert p["burstObservatory"]["pingConfig"]["timeout"] == "10s"


def test_build_profile_timeout_per_pool_override(monkeypatch):
    # Пер-пул observatory_timeout перекрывает глобальный.
    monkeypatch.setattr(xray_json.config, "SUB_JSON_OBSERVATORY_TIMEOUT", "10s")
    p = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "generic",
                               overrides={"observatory_timeout": "15s"})
    assert p["burstObservatory"]["pingConfig"]["timeout"] == "15s"


def test_junk_returns_none():
    assert xray_json.uri_to_outbound("not-a-uri", "t") is None
    assert xray_json.uri_to_outbound("ss://xxxx@1.2.3.4:443#s", "t") is None
    assert xray_json.uri_to_outbound("", "t") is None


# ═════════════ build_profile ═════════════


def test_build_profile_happ():
    prof = xray_json.build_profile("Нидерланды", [_VLESS_WS, _VLESS_REALITY], "happ")
    assert prof["remarks"] == "Нидерланды"
    # Дефолт логирования — none (логи xray копились в HAPP и роняли ядро).
    assert prof["log"]["loglevel"] == "none"
    assert prof["meta"]["serverDescription"]
    assert "stats" not in prof   # SUB_JSON_CLIENT_STATS off по умолчанию — клиента не грузим
    assert prof["dns"]["servers"] == ["8.8.8.8"]
    assert prof["inbounds"][0]["protocol"] == "mixed"
    tags = [o["tag"] for o in _proxies(prof)]
    assert tags[0] == "Нидерланды"
    assert len(tags) == len(set(tags)) == 2
    # регресс INCY: прочие теги не начинаются с display_name и ASCII
    assert not tags[1].startswith("Нидерланды")
    assert tags[1].isascii()
    for a in tags:
        for b in tags:
            if a is not b:
                assert not b.startswith(a)   # ни один тег не префикс другого
    assert prof["burstObservatory"]["subjectSelector"] == tags
    assert prof["routing"]["balancers"][0]["selector"] == tags
    assert prof["routing"]["balancers"][0]["strategy"]["type"] == "leastLoad"
    assert prof["routing"]["balancers"][0]["strategy"]["settings"]["baselines"] == ["500ms", "1000ms", "4000ms"]
    assert prof["routing"]["rules"][0]["balancerTag"] == "balancer"
    # HAPP получает свой (короткий) интервал observatory — дефолт 1m.
    assert prof["burstObservatory"]["pingConfig"]["interval"] == "1m"
    assert any(o["tag"] == "direct" and o["protocol"] == "freedom" for o in prof["outbounds"])
    assert any(o["tag"] == "block" and o["protocol"] == "blackhole" for o in prof["outbounds"])
    assert prof["burstObservatory"]["pingConfig"]["destination"].startswith("http://")


def test_build_profile_includes_hysteria():
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    proxies = _proxies(prof)
    assert len(proxies) == 2
    assert {o["protocol"] for o in proxies} == {"vless", "hysteria"}
    assert proxies[0]["tag"] == "Рига"
    assert proxies[1]["protocol"] == "hysteria" and proxies[1]["tag"] == "hysteria-1"


def test_build_profile_incy():
    prof = xray_json.build_profile("Рига", [_VLESS_WS], "incy")
    assert "stats" not in prof   # SUB_JSON_CLIENT_STATS off по умолчанию
    assert "remarks" not in prof
    proxy = _proxies(prof)[0]
    assert proxy["tag"] == "Рига"
    assert proxy["meta"]["serverDescription"]


def test_client_stats_off_by_default_and_toggle(monkeypatch):
    # Дефолт OFF: клиента разгружаем — ни stats-движка, ни policy.system stats-флагов;
    # тайминги соединений (policy.levels) остаются.
    prof = xray_json.build_profile("NL", [_VLESS_WS], "happ")
    assert "stats" not in prof
    assert "system" not in prof["policy"]
    assert prof["policy"]["levels"]["0"]["connIdle"] == 300   # тайминги на месте (level 0)
    # ON: прежнее поведение (stats:{} + system.stats* true)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_CLIENT_STATS", True)
    prof2 = xray_json.build_profile("NL", [_VLESS_WS], "happ")
    assert prof2["stats"] == {}
    assert prof2["policy"]["system"]["statsOutboundUplink"] is True
    # СВОБОДА-контейнер (standalone CDN) — тот же контракт
    ob = xray_json.build_cdn_outbound("u", "cdn.x", tag="cdn-svoboda", path="/exit-1")
    monkeypatch.setattr(xray_json.config, "SUB_JSON_CLIENT_STATS", False)
    sc = xray_json.build_standalone_cdn_profile("СВОБОДА", ob, "happ")
    assert "stats" not in sc and "system" not in sc["policy"]


def test_build_profile_generic():
    prof = xray_json.build_profile("Рига", [_VLESS_WS], "generic")
    assert prof["remarks"] == "Рига"
    # Логи выключены для ВСЕХ клиентов (не только HAPP): без явного log xray
    # по умолчанию пишет warning → ставим none.
    assert prof["log"]["loglevel"] == "none"
    assert "meta" not in _proxies(prof)[0]


# ═════════════ inbounds_for / v2raytun-десктоп 10808-конфликт ═════════════


def test_inbounds_for_forks_vs_generic():
    # Форки (INCY/HAPP) — наш mixed-инбаунд на 127.0.0.1:10808 (нужны наши
    # sniffing/routeOnly). generic (vanilla v2raytun) — БЕЗ inbound'ов, клиент
    # поднимает свой (иначе двойной bind 10808 на ДЕСКТОПЕ → «Only one usage of
    # each socket address»). Тест фиксирует и порт/listen форков.
    for k in ("incy", "happ"):
        inb = xray_json.inbounds_for(k)
        assert len(inb) == 1
        assert inb[0]["port"] == 10808 and inb[0]["listen"] == "127.0.0.1"
        assert inb[0]["protocol"] == "mixed"
    assert xray_json.inbounds_for("generic") == []
    assert xray_json.inbounds_for("v2raytun") == []   # любой не-форк → пусто
    # deepcopy: мутация результата не трогает глобальный _INBOUNDS
    xray_json.inbounds_for("incy")[0]["port"] = 1
    assert xray_json._INBOUNDS[0]["port"] == 10808


def test_generic_has_no_inbounds_all_builders():
    # v2raytun/generic: ни один вид JSON-контейнера не несёт inbound на 10808.
    # multi-outbound (balancer) и single-outbound (один сервер) — обе ветки.
    p_multi = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "generic")
    p_single = xray_json.build_profile("NL", [_VLESS_WS], "generic")
    assert p_multi["inbounds"] == [] and p_single["inbounds"] == []
    # СВОБОДА (standalone CDN)
    ob = xray_json.build_cdn_outbound("u", "cdn.x", tag="cdn-svoboda", path="/exit-1")
    assert xray_json.build_standalone_cdn_profile("СВОБОДА", ob, "generic")["inbounds"] == []
    # пул подключений (+ inbound_protocol override должен быть no-op на пустом списке)
    pc = xray_json.build_connection_profile("P", _VLESS_WS, "generic",
                                            inbound_protocol="socks")
    assert pc["inbounds"] == []
    # «уведомительный» контейнер (lifeline)
    assert xray_json.build_notice_profile("Пополните баланс", "generic")["inbounds"] == []


def test_forks_keep_inbound_all_builders():
    # Регресс-страховка: форки (INCY/HAPP) по-прежнему получают mixed:10808 во
    # всех типах контейнеров (на мобиле конфликта нет, наш sniffing нужен).
    for k in ("incy", "happ"):
        assert xray_json.build_profile("NL", [_VLESS_WS, _HY2], k)["inbounds"][0]["port"] == 10808
        ob = xray_json.build_cdn_outbound("u", "cdn.x", tag="cdn-svoboda", path="/exit-1")
        assert xray_json.build_standalone_cdn_profile("СВ", ob, k)["inbounds"][0]["port"] == 10808
        assert xray_json.build_connection_profile("P", _VLESS_WS, k)["inbounds"][0]["port"] == 10808
        assert xray_json.build_notice_profile("N", k)["inbounds"][0]["port"] == 10808


def test_generic_connection_pool_inbound_protocol_override_safe():
    # inbound_protocol='socks' на generic (inbounds=[]) не должен падать и не
    # создаёт inbound — клиент сам поднимает свой слушатель.
    pc = xray_json.build_connection_profile("P", _VLESS_WS, "generic",
                                            inbound_protocol="socks")
    assert pc is not None and pc["inbounds"] == []
    # а на форке override применяется к mixed-in как раньше
    ph = xray_json.build_connection_profile("P", _VLESS_WS, "happ",
                                            inbound_protocol="socks")
    assert ph["inbounds"][0]["protocol"] == "socks"


# ── Оверрайд скелета контейнера (container.json / пер-пул) ────────────────────
def test_deep_merge_dict_and_scalar_list_replace():
    # dict — рекурсивно; скаляр-список (destOverride) — ЗАМЕНА (можно убрать quic)
    base = {"sniffing": {"enabled": True, "routeOnly": False,
                         "destOverride": ["http", "tls", "quic"]}}
    patch = {"sniffing": {"routeOnly": True, "destOverride": ["http", "tls"]}}
    out = xray_json._deep_merge(base, patch)
    assert out["sniffing"]["routeOnly"] is True
    assert out["sniffing"]["enabled"] is True                 # не затёрто
    assert out["sniffing"]["destOverride"] == ["http", "tls"]  # quic УБРАН (замена)
    assert base["sniffing"]["destOverride"] == ["http", "tls", "quic"]  # вход не мутирован


def test_deep_merge_dict_list_by_index():
    # список словарей (inbounds) — мердж по индексу (патчим [0], не переписывая)
    base = [{"tag": "mixed-in", "port": 10808, "sniffing": {"enabled": True}}]
    patch = [{"sniffing": {"enabled": False}}]
    out = xray_json._deep_merge(base, patch)
    assert out[0]["port"] == 10808 and out[0]["tag"] == "mixed-in"   # сохранено
    assert out[0]["sniffing"]["enabled"] is False                     # пропатчено


def test_apply_container_override_whitelist_protects_auto():
    prof = {"inbounds": [{"tag": "mixed-in", "sniffing": {"enabled": True,
                          "destOverride": ["http", "tls", "quic"]}}],
            "outbounds": [{"tag": "proxy"}], "dns": {"servers": ["8.8.8.8"]},
            "routing": {"rules": [{"x": 1}]}, "log": {"loglevel": "none"}}
    ov = {"inbounds": [{"sniffing": {"destOverride": ["http", "tls"]}}],
          "log": {"loglevel": "warning"},
          "outbounds": [{"tag": "HACKED"}], "dns": {"servers": ["evil"]},
          "routing": {"rules": []}}       # авто-ключи — ИГНОР
    out = xray_json.apply_container_override(prof, ov)
    assert out["inbounds"][0]["sniffing"]["destOverride"] == ["http", "tls"]  # quic убран
    assert out["log"]["loglevel"] == "warning"
    assert out["outbounds"] == [{"tag": "proxy"}]             # авто НЕ тронут
    assert out["dns"]["servers"] == ["8.8.8.8"]               # авто НЕ тронут
    assert out["routing"]["rules"] == [{"x": 1}]              # авто НЕ тронут


def test_load_container_override_reads_file(tmp_path, monkeypatch):
    import json as _json
    f = tmp_path / "container.json"
    f.write_text(_json.dumps({"log": {"loglevel": "warning"}}), encoding="utf-8")
    monkeypatch.setattr(xray_json, "_CONTAINER_PATH", f)
    monkeypatch.setattr(xray_json, "_container_cache", {"key": None, "data": None})
    assert xray_json.load_container_override() == {"log": {"loglevel": "warning"}}
    # нет файла → {} (НЕ фолбэк на .example — применяется только сохранённый)
    monkeypatch.setattr(xray_json, "_CONTAINER_PATH", tmp_path / "nope.json")
    monkeypatch.setattr(xray_json, "_container_cache", {"key": None, "data": None})
    assert xray_json.load_container_override() == {}
    # не-объект в файле → {} (fail-soft)
    bad = tmp_path / "bad.json"
    bad.write_text("[1,2,3]", encoding="utf-8")
    monkeypatch.setattr(xray_json, "_CONTAINER_PATH", bad)
    monkeypatch.setattr(xray_json, "_container_cache", {"key": None, "data": None})
    assert xray_json.load_container_override() == {}


def test_apply_container_override_generic_no_inbounds_noop():
    prof = {"inbounds": [], "outbounds": [{"tag": "p"}]}
    out = xray_json.apply_container_override(
        prof, {"inbounds": [{"sniffing": {"routeOnly": True}}]})
    assert out["inbounds"] == []                              # vanilla листенер не навязываем


def test_build_profile_container_override_global(monkeypatch):
    # Серверный контейнер: глобальный container.json мерджит sniffing/log, авто не трогает
    monkeypatch.setattr(xray_json.config, "SUB_CONTAINER_OVERRIDE_ENABLED", True)
    monkeypatch.setattr(xray_json, "load_container_override", lambda: {
        "inbounds": [{"sniffing": {"destOverride": ["http", "tls"], "routeOnly": True}}],
        "log": {"loglevel": "warning"},
        "outbounds": [{"tag": "HACKED"}]})     # авто → игнор
    prof = xray_json.build_profile("NL", [_VLESS_WS, _HY2], "happ")
    sniff = prof["inbounds"][0]["sniffing"]
    assert sniff["destOverride"] == ["http", "tls"] and sniff["routeOnly"] is True
    assert prof["log"]["loglevel"] == "warning"
    assert all(o.get("tag") != "HACKED" for o in prof["outbounds"])   # outbounds авто


def test_build_connection_profile_container_override_per_pool(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_CONTAINER_OVERRIDE_ENABLED", True)
    monkeypatch.setattr(xray_json, "load_container_override", lambda: {})   # глобаля нет
    import json as _json
    pp = _json.dumps({"inbounds": [{"sniffing": {"enabled": False}}]})
    prof = xray_json.build_connection_profile("P", _VLESS_WS, "happ",
                                              overrides={"container_json": pp})
    assert prof["inbounds"][0]["sniffing"]["enabled"] is False
    # флаг OFF → паритет (sniffing дефолтный)
    monkeypatch.setattr(xray_json.config, "SUB_CONTAINER_OVERRIDE_ENABLED", False)
    off = xray_json.build_connection_profile("P", _VLESS_WS, "happ",
                                             overrides={"container_json": pp})
    assert off["inbounds"][0]["sniffing"]["enabled"] is True


def test_build_profile_only_hysteria_ok():
    prof = xray_json.build_profile("X", [_HY2], "happ")
    proxies = _proxies(prof)
    assert len(proxies) == 1 and proxies[0]["protocol"] == "hysteria"
    # мусор всё ещё → None (нечего класть)
    assert xray_json.build_profile("X", ["garbage", "ss://x@h:1#y"], "happ") is None


def test_hysteria_udp_idle_timeout_configurable(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_HYSTERIA_UDP_IDLE_TIMEOUT", 300)
    ob = xray_json.uri_to_outbound(_HY2, tag="g")
    assert ob["streamSettings"]["hysteriaSettings"]["udpIdleTimeout"] == 300
    monkeypatch.setattr(xray_json.config, "SUB_HYSTERIA_UDP_IDLE_TIMEOUT", 99999)   # > 600 → кламп
    assert xray_json.uri_to_outbound(_HY2, tag="g")["streamSettings"]["hysteriaSettings"]["udpIdleTimeout"] == 600
    monkeypatch.setattr(xray_json.config, "SUB_HYSTERIA_UDP_IDLE_TIMEOUT", 0)        # мусор → фолбэк 120
    assert xray_json.uri_to_outbound(_HY2, tag="g")["streamSettings"]["hysteriaSettings"]["udpIdleTimeout"] == 120


def test_happ_sub_headers():
    hdrs = xray_json.happ_sub_headers(json.dumps({"xray-tun-enable": "true", "xray-tun-mtu": 1400}))
    assert ("xray-tun-enable", "true") in hdrs
    assert ("xray-tun-mtu", "1400") in hdrs                 # int → str
    assert xray_json.happ_sub_headers({"xray-tun-mtu": "1400"}) == [("xray-tun-mtu", "1400")]  # dict-вход
    # вложенный объект (custom-tunnel-config, десктоп-MTU) → ВАЛИДНАЯ JSON-строка, не python-repr
    assert xray_json.happ_sub_headers({"custom-tunnel-config": {"type": "tun", "mtu": 1400}}) == [
        ("custom-tunnel-config", '{"type":"tun","mtu":1400}')
    ]
    assert xray_json.happ_sub_headers("") == []             # пусто
    assert xray_json.happ_sub_headers("{bad") == []         # битый JSON
    assert xray_json.happ_sub_headers('["a"]') == []        # не-объект (строка)
    assert xray_json.happ_sub_headers(["a"]) == []          # не-объект (не str/dict)
    # non-ASCII значение отбрасывается, остальное — нет
    assert xray_json.happ_sub_headers(json.dumps({"x": "привет", "y": "ok"})) == [("y", "ok")]
    # анти-инъекция: CR/LF/':'/пробел в имени или CR/LF в значении → пропуск
    assert xray_json.happ_sub_headers(json.dumps({"a\nb": "1", "c": "d\ne", "e f": "1"})) == []


# ═════════════ split (ПАРНЫЙ) контейнер ═════════════
def test_split_routing_rules_catch_all():
    # Без extra-правил → только catch-all: udp→udp-tag, tcp→tcp-tag (в этом порядке).
    assert xray_json.split_routing_rules([], "T", "U") == [
        {"type": "field", "network": "udp", "outboundTag": "U"},
        {"type": "field", "network": "tcp", "outboundTag": "T"},
    ]


def test_split_routing_rules_proxy_splits_block_direct_kept():
    extra = [
        {"type": "field", "domain": ["domain:x"], "outboundTag": "block"},
        {"type": "field", "ip": ["geoip:ru"], "outboundTag": "direct"},
        {"type": "field", "domain": ["domain:ai"], "balancerTag": "balancer"},            # proxy → раздвоить
        {"type": "field", "domain": ["domain:d"], "network": "udp", "balancerTag": "balancer"},  # только udp
    ]
    rules = xray_json.split_routing_rules(extra, "T", "U")
    # block/direct — как есть
    assert rules[0]["outboundTag"] == "block" and "balancerTag" not in rules[0]
    assert rules[1]["outboundTag"] == "direct"
    # proxy без network → два правила (tcp→T, udp→U), balancerTag убран
    r_ai = [r for r in rules if r.get("domain") == ["domain:ai"]]
    assert {(r["network"], r["outboundTag"]) for r in r_ai} == {("tcp", "T"), ("udp", "U")}
    assert all("balancerTag" not in r for r in rules)
    # proxy c network=udp → только udp-сторона
    r_d = [r for r in rules if r.get("domain") == ["domain:d"]]
    assert len(r_d) == 1 and r_d[0]["network"] == "udp" and r_d[0]["outboundTag"] == "U"
    # финал — catch-all
    assert rules[-2:] == [
        {"type": "field", "network": "udp", "outboundTag": "U"},
        {"type": "field", "network": "tcp", "outboundTag": "T"},
    ]


def test_build_split_profile_two_outbounds_no_observatory():
    prof = xray_json.build_split_profile("GAME", _VLESS_WS, _HY2, "generic")
    proxies = _proxies(prof)
    assert {o["tag"] for o in proxies} == {"tcp-out", "udp-out"}
    by_tag = {o["tag"]: o for o in proxies}
    assert by_tag["tcp-out"]["protocol"] == "vless"      # tcp-сторона = vless
    assert by_tag["udp-out"]["protocol"] == "hysteria"   # udp-сторона = hysteria
    # ни observatory, ни balancer (детерминированный выбор по network)
    assert "observatory" not in prof and "burstObservatory" not in prof
    assert "balancers" not in prof["routing"]
    # финал: udp→udp-out, tcp→tcp-out
    assert prof["routing"]["rules"][-2:] == [
        {"type": "field", "network": "udp", "outboundTag": "udp-out"},
        {"type": "field", "network": "tcp", "outboundTag": "tcp-out"},
    ]


def test_build_split_profile_failsoft_single_side():
    # Одна сторона не парсится → одиночный контейнер по другой (не None, без краша).
    prof = xray_json.build_split_profile("GAME", _VLESS_WS, "garbage", "generic")
    assert prof is not None and len(_proxies(prof)) == 1    # фолбэк на build_connection_profile
    # обе пустые → None
    assert xray_json.build_split_profile("GAME", "garbage", None, "generic") is None


def test_build_split_profile_incy_names_tcp_first():
    prof = xray_json.build_split_profile("Нидерланды", _VLESS_WS, _HY2, "incy")
    assert prof["outbounds"][0]["tag"] == "Нидерланды"     # INCY берёт имя из первого outbound
    assert prof["outbounds"][0]["protocol"] == "vless"     # деф. tcp-сторона первой
    udp = [o for o in _proxies(prof) if o["protocol"] == "hysteria"][0]
    assert udp["tag"] == "udp-out"
    assert all("meta" in o for o in _proxies(prof))        # INCY: meta на обоих


def test_build_split_profile_primary_udp_names_hysteria_first():
    # primary_udp=True → udp(hysteria)-сторона первая и несёт имя (INCY)
    prof = xray_json.build_split_profile("Нидерланды", _VLESS_WS, _HY2, "incy", primary_udp=True)
    assert prof["outbounds"][0]["protocol"] == "hysteria"
    assert prof["outbounds"][0]["tag"] == "Нидерланды"
    tcp = [o for o in _proxies(prof) if o["protocol"] == "vless"][0]
    assert tcp["tag"] == "tcp-out"
    # routing по РОЛИ не сломался: udp→имя-tag, tcp→tcp-out
    assert prof["routing"]["rules"][-2:] == [
        {"type": "field", "network": "udp", "outboundTag": "Нидерланды"},
        {"type": "field", "network": "tcp", "outboundTag": "tcp-out"},
    ]
    # generic — просто порядок (udp первый), имя из remarks
    pg = xray_json.build_split_profile("GAME", _VLESS_WS, _HY2, "generic", primary_udp=True)
    assert _proxies(pg)[0]["protocol"] == "hysteria" and pg["remarks"] == "GAME"


# ═════════════ build_subscription / helpers ═════════════


def test_build_subscription_one_container_per_server():
    groups = [
        ({"id": 1, "display_name": "Нидерланды", "name": "nl1"}, [_VLESS_WS, _VLESS_REALITY]),
        ({"id": 2, "display_name": "", "name": "de1"}, [_VLESS_REALITY]),
        ({"id": 3, "display_name": "Рига", "name": "lv"}, [_HY2]),
    ]
    out = xray_json.build_subscription(groups, "happ")
    assert len(out) == 3
    assert out[0]["remarks"] == "Нидерланды"
    assert out[1]["remarks"] == "de1"       # display_name пуст → name
    assert out[2]["remarks"] == "Рига"


def test_build_subscription_skips_empty():
    groups = [({"id": 9, "display_name": "X", "name": "x"}, ["garbage", "ss://x@h:1#y"])]
    assert xray_json.build_subscription(groups, "happ") == []


def test_build_subscription_dedup_same_name():
    # два «Нидерланды» → оба с суффиксом (-1, -2); уникальное «Рига» — без.
    groups = [
        ({"id": 1, "display_name": "Нидерланды", "name": "nl1"}, [_VLESS_WS]),
        ({"id": 2, "display_name": "Нидерланды", "name": "nl2"}, [_VLESS_REALITY]),
        ({"id": 3, "display_name": "Рига", "name": "lv"}, [_HY2]),
    ]
    out = xray_json.build_subscription(groups, "happ")
    assert [p["remarks"] for p in out] == ["Нидерланды-1", "Нидерланды-2", "Рига"]


def test_build_subscription_dedup_propagates_to_decoy(monkeypatch):
    # суффикс уходит и в тег decoy (имя контейнера для INCY)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_REALITY", True)
    groups = [
        ({"id": 1, "display_name": "Рига", "name": "lv1"}, [_VLESS_WS]),
        ({"id": 2, "display_name": "Рига", "name": "lv2"}, [_VLESS_WS]),
    ]
    out = xray_json.build_subscription(groups, "incy")
    assert _proxies(out[0])[0]["tag"] == "Рига-1"
    assert _proxies(out[1])[0]["tag"] == "Рига-2"


def test_server_shown_name_fallback():
    assert xray_json.server_shown_name({"display_name": "Нидерланды", "name": "nl", "id": 1}) == "Нидерланды"
    assert xray_json.server_shown_name({"display_name": "", "name": "nl", "id": 1}) == "nl"
    assert xray_json.server_shown_name({"display_name": "", "name": "", "id": 7}) == "#7"


def test_client_kind_from_ua():
    assert xray_json.client_kind_from_ua("Happ/1.0") == "happ"
    assert xray_json.client_kind_from_ua("INCY/2 iOS") == "incy"
    assert xray_json.client_kind_from_ua("v2raytun/android") == "generic"
    assert xray_json.client_kind_from_ua("") == "generic"


def test_client_supports_routing_header():
    # Регресс сен-2026: routing-заголовок шёл только UA=happ → на INCY
    # маршрутизация не работала. Оба форка (INCY и HAPP) его читают.
    assert xray_json.client_supports_routing_header("Happ/1.0") is True
    assert xray_json.client_supports_routing_header("INCY/2 iOS") is True
    # Vanilla xray (v2raytun/generic) заголовок не понимает — не шлём.
    assert xray_json.client_supports_routing_header("v2raytun/android") is False
    assert xray_json.client_supports_routing_header("") is False


# ═════════════ decoy VLESS-TCP-REALITY (косметический бейдж) ═════════════


def _enable_decoy(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_REALITY", True)


def test_decoy_pubkey_is_valid_x25519():
    import base64
    pbk = xray_json._DECOY_PBK
    assert len(pbk) == 43                       # x25519 base64url без паддинга
    assert base64.urlsafe_b64decode(pbk + "=")  # декодируется без ошибки


def test_decoy_first_and_excluded_from_observatory(monkeypatch):
    _enable_decoy(monkeypatch)
    prof = xray_json.build_profile("Нидерланды", [_VLESS_WS, _HY2], "incy")
    proxies = _proxies(prof)
    # decoy — первый: vless+reality, tag = имя контейнера (INCY берёт имя/бейдж)
    decoy = proxies[0]
    assert decoy["tag"] == "Нидерланды"
    assert decoy["protocol"] == "vless"
    assert decoy["streamSettings"]["security"] == "reality"
    assert decoy["streamSettings"]["network"] == "tcp"
    assert decoy["settings"]["vnext"][0]["users"][0]["flow"] == "xtls-rprx-vision"
    # адрес decoy — 127.0.0.1 (не реальный сервер): проба у клиентов, что
    # пингуют каждый outbound, мгновенно падает как нерабочая
    assert decoy["settings"]["vnext"][0]["address"] == xray_json._DECOY_ADDR
    assert decoy["settings"]["vnext"][0]["address"] == "127.0.0.1"
    assert decoy["settings"]["vnext"][0]["address"] != "1.2.3.4"
    # serverName остаётся доменным (только бейдж/SNI, наружу не ходит)
    assert decoy["streamSettings"]["realitySettings"]["serverName"] == xray_json._DECOY_SNI
    # реальные идут после decoy и НЕ носят имя контейнера
    real = proxies[1:]
    assert len(real) == 2
    real_tags = [o["tag"] for o in real]
    assert "Нидерланды" not in real_tags
    # observatory/balancer — ТОЛЬКО реальные теги (decoy не пингуется/не роутится)
    assert prof["burstObservatory"]["subjectSelector"] == real_tags
    assert prof["routing"]["balancers"][0]["selector"] == real_tags
    # INCY: decoy тоже несёт meta (подпись под именем)
    assert decoy["meta"]["serverDescription"]


def test_decoy_tags_unique_no_prefix_collision(monkeypatch):
    _enable_decoy(monkeypatch)
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _VLESS_REALITY, _HY2], "incy")
    tags = [o["tag"] for o in _proxies(prof)]
    assert len(tags) == len(set(tags))          # все уникальны (вкл. decoy)
    real_tags = prof["burstObservatory"]["subjectSelector"]
    for a in real_tags:
        for b in real_tags:
            if a is not b:
                assert not b.startswith(a)      # ни один реальный тег не префикс


def test_decoy_fork_clients_only(monkeypatch):
    # decoy — только форк-клиенты (INCY/HAPP) с observatory. Vanilla generic
    # (v2raytun) пингует каждый outbound → decoy уронил бы контейнер в n/a,
    # поэтому generic отдаётся без decoy (первый outbound — реальный).
    _enable_decoy(monkeypatch)
    # decoy — фича observatory (мульти-outbound); при одиночном outbound observatory
    # нет и decoy не добавляется, поэтому здесь ДВА реальных uri.
    for kind in ("incy", "happ"):
        decoy = _proxies(xray_json.build_profile("Рига", [_VLESS_WS, _HY2], kind))[0]
        assert decoy["streamSettings"]["security"] == "reality"   # бейдж есть
    # generic — без decoy: первый outbound реальный (ws/tls, не reality)
    gp = _proxies(xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "generic"))
    assert len(gp) == 2
    assert gp[0]["streamSettings"]["security"] == "tls"
    # meta.serverDescription — только INCY
    assert _proxies(xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "incy"))[0]["meta"]
    assert "meta" not in _proxies(xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ"))[0]


def test_balancer_has_fallback_tag():
    # fallbackTag — реальный тег: трафик идёт сразу, не ждёт observatory.
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    bal = prof["routing"]["balancers"][0]
    assert bal["fallbackTag"] == prof["burstObservatory"]["subjectSelector"][0]
    assert bal["fallbackTag"] in bal["selector"]


def test_single_outbound_no_observatory():
    # Один outbound (один транспорт, без АВТО-резерва) → observatory/balancer НЕ нужны:
    # клиента не грузим постоянным ping-зондом, tcp,udp роутим напрямую на него.
    prof = xray_json.build_profile("Рига", [_VLESS_WS], "happ")
    assert "burstObservatory" not in prof and "observatory" not in prof
    assert "balancers" not in prof["routing"]
    fin = prof["routing"]["rules"][-1]                 # финал — прямой outboundTag
    assert fin["network"] == "tcp,udp" and fin["outboundTag"] == "Рига"
    assert "balancerTag" not in fin
    # ≥2 транспортов → observatory возвращается (есть из чего выбирать)
    multi = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    assert "burstObservatory" in multi and multi["routing"]["balancers"]
    # один основной + АВТО-резерв → observatory нужен (детект failover на CDN)
    reserve = xray_json.build_cdn_outbound("u", "cdn.x", tag="cdn-reserve", path="/e")
    withres = xray_json.build_profile("Рига", [_VLESS_WS], "happ", cdn_reserve=reserve)
    assert "burstObservatory" in withres and withres["routing"]["balancers"]


def test_decoy_off_first_is_real_outbound(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_REALITY", False)
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    proxies = _proxies(prof)
    assert len(proxies) == 2                     # без decoy — только реальные
    assert proxies[0]["tag"] == "Рига"           # имя даёт первый реальный outbound
    assert prof["burstObservatory"]["subjectSelector"][0] == "Рига"


def test_decoy_from_config_uri(monkeypatch):
    # SUB_JSON_DECOY_URI задан → decoy = реальный reality-endpoint из URI
    # (реальный адрес/ключ, не синтетический 127.0.0.1), тег = имя контейнера.
    _enable_decoy(monkeypatch)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_URI", _VLESS_REALITY)
    prof = xray_json.build_profile("Нидерланды", [_VLESS_WS, _HY2], "incy")
    decoy = _proxies(prof)[0]
    assert decoy["tag"] == "Нидерланды"
    assert decoy["streamSettings"]["security"] == "reality"
    v = decoy["settings"]["vnext"][0]
    assert v["address"] == "1.2.3.4" and v["port"] == 8443   # из URI, не 127.0.0.1
    assert decoy["streamSettings"]["realitySettings"]["publicKey"] == "PUBKEY"
    assert decoy["meta"]["serverDescription"]                # INCY meta наложен
    # всё ещё вне observatory/балансировщика
    assert "Нидерланды" not in prof["burstObservatory"]["subjectSelector"]
    assert "Нидерланды" not in prof["routing"]["balancers"][0]["selector"]


def test_decoy_config_uri_bad_falls_back_to_synthetic(monkeypatch):
    _enable_decoy(monkeypatch)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_URI", "garbage-not-a-uri")
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    decoy = _proxies(prof)[0]
    assert decoy["settings"]["vnext"][0]["address"] == "127.0.0.1"   # синтетический


def test_default_decoy_has_no_external_endpoint(monkeypatch):
    assert xray_json.config._DECOY_URI_DEFAULT == ""
    _enable_decoy(monkeypatch)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_DECOY_URI", xray_json.config._DECOY_URI_DEFAULT)
    profile = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    decoy = _proxies(profile)[0]
    assert decoy["settings"]["vnext"][0]["address"] == "127.0.0.1"


def test_reality_parses_spiderx():
    uri = _VLESS_REALITY.replace("#NL-reality", "&spx=%2Fpath#NL-reality")
    rs = xray_json.uri_to_outbound(uri, "t")["streamSettings"]["realitySettings"]
    assert rs["spiderX"] == "/path"
    # без spx ключа нет
    assert "spiderX" not in xray_json.uri_to_outbound(_VLESS_REALITY, "t")[
        "streamSettings"]["realitySettings"]


# ═════════════ HAPP routing.json → Xray (routing/dns/fakedns) ═════════════

_HAPP_ROUTING = {
    "Name": "SihaVPN-RU-Bypass",
    "GlobalProxy": "true",
    "RemoteDNSType": "DoH",
    "RemoteDNSDomain": "https://cloudflare-dns.com/dns-query",
    "RemoteDNSIP": "1.1.1.1",
    "DomesticDNSType": "DoH",
    "DomesticDNSDomain": "https://common.dot.dns.yandex.net/dns-query",
    "DomesticDNSIP": "77.88.8.8",
    "DnsHosts": {
        "cloudflare-dns.com": "1.1.1.1",
        "common.dot.dns.yandex.net": "77.88.8.8",
    },
    "ProxySites": ["domain:github.com", "domain:sihavpn.site"],
    "DirectSites": ["domain:ru", "domain:vk.com"],
    "BlockSites": ["domain:pornhub.com"],
    "DirectIp": ["geoip:ru", "10.0.0.0/8"],
    "BlockIp": ["1.1.1.2/32"],
    "ProxyIp": ["8.8.8.8/32"],
    "DomainStrategy": "IPIfNonMatch",
    "FakeDNS": "false",
}


def _find(rules, key, val):
    return [r for r in rules if r.get(key) == val]


def test_sniffing_route_only_false():
    # sniffing.routeOnly=false ЯВНО — sniffer подменяет адрес на домен, outbound
    # ре-резолвит через DNS туннеля. Перебивает глобальный тумблер INCY
    # «Маршрутизация по домену» (иначе сервер мёртв на любом транспорте).
    prof = xray_json.build_profile("Рига", [_VLESS_WS], "incy")
    sniff = prof["inbounds"][0]["sniffing"]
    assert sniff["enabled"] is True
    assert sniff["routeOnly"] is False


def test_no_routing_json_keeps_legacy_output():
    # Без routing.json — JSON-подписка идентична прежней (dns=8.8.8.8, единственное
    # правило tcp,udp→balancer, domainStrategy=AsIs, никаких fakedns/dns-out).
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ")
    assert prof["dns"]["servers"] == ["8.8.8.8"]
    assert prof["routing"]["domainStrategy"] == "AsIs"
    assert prof["routing"]["rules"] == [
        {"type": "field", "network": "tcp,udp", "balancerTag": "balancer"},
    ]
    assert "fakedns" not in prof
    assert not any(o.get("protocol") == "dns" for o in prof["outbounds"])
    # sniffing не трогается (fakedns не добавляется)
    assert "fakedns" not in prof["inbounds"][0]["sniffing"]["destOverride"]


def test_happ_routing_translates_block_proxy_direct_order():
    prof = xray_json.build_profile("Рига", [_VLESS_WS, _HY2], "happ", happ_routing=_HAPP_ROUTING)
    rules = prof["routing"]["rules"]
    # Порядок: СНАЧАЛА все доменные правила (Block → QUIC → Proxy → Direct),
    # ПОТОМ все IP-правила тем же порядком корзин, в конце финальный balancer.
    # Правила читаются сверху вниз; Proxy ПЕРЕД Direct — конкретный ProxySites-домен
    # обязан перебивать широкий DirectSites (`domain:ru` матчит и `seasonvar.ru`).
    # Домены выше IP — чтобы при DomainStrategy=IPOnDemand решение по имени
    # принималось без лишнего DNS-резолва (ноя-2026).
    tags = [r.get("outboundTag") or r.get("balancerTag") for r in rules]
    # QUIC-глушилка проксируемых доменов/IP (udp/443→block) идёт ДО их balancer-
    # правила (SUB_JSON_BLOCK_QUIC дефолт True) — в своей группе.
    assert tags == ["block", "block", "balancer", "direct",
                    "block", "block", "balancer", "direct", "balancer"]
    # QUIC-правила: network=udp, port=443, на те же ProxySites/ProxyIp, → block.
    quic = [r for r in rules if r.get("network") == "udp" and r.get("port") == "443"]
    assert len(quic) == 2
    assert all(r["outboundTag"] == "block" for r in quic)
    assert any(r.get("domain") == ["domain:github.com", "domain:sihavpn.site"] for r in quic)
    assert any(r.get("ip") == ["8.8.8.8/32"] for r in quic)
    # Последнее — финальный catch-all tcp,udp
    assert rules[-1] == {"type": "field", "network": "tcp,udp", "balancerTag": "balancer"}
    # BlockSites → domain rule с outboundTag=block
    block_dom = _find(rules, "outboundTag", "block")[0]
    assert block_dom["domain"] == ["domain:pornhub.com"]
    # ProxySites → domain rule с balancerTag=balancer
    proxy_dom = [r for r in rules if r.get("balancerTag") == "balancer"
                 and "domain" in r][0]
    assert proxy_dom["domain"] == ["domain:github.com", "domain:sihavpn.site"]
    # DirectIp → ip rule с outboundTag=direct
    direct_ip = [r for r in rules if r.get("outboundTag") == "direct"
                 and "ip" in r][0]
    assert direct_ip["ip"] == ["geoip:ru", "10.0.0.0/8"]


def test_proxysite_overrides_broad_directsite():
    # Регресс: `domain:ru` (DirectSites) в Xray матчит и `seasonvar.ru`. Правило
    # ProxySites для `domain:seasonvar.ru` обязано идти РАНЬШЕ широкого direct-
    # правила, иначе сайт утекает в директ (баг, замеченный на проде).
    hr = {
        "GlobalProxy": "true",
        "ProxySites": ["domain:seasonvar.ru"],
        "DirectSites": ["domain:ru"],
        "DomainStrategy": "IPIfNonMatch",
    }
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    rules = prof["routing"]["rules"]
    # ОДИН outbound (один _VLESS_WS) → single_outbound: balancer не создаётся, а
    # balancerTag:"balancer" в ProxySites-правиле схлопывается в прямой outboundTag на
    # единственный реальный тег ("Р"). Раньше правило несло balancerTag:"balancer" БЕЗ
    # определённого балансера (висячий тег = битый конфиг на проде — фикс 3e33c28).
    # Инвариант тот же: ProxySites-правило ПЕРЕД широким direct (иначе seasonvar.ru утечёт
    # в direct по `domain:ru`). Берём именно proxy-правило (не QUIC-block с тем же доменом).
    proxy_idx = next(i for i, r in enumerate(rules)
                     if r.get("domain") == ["domain:seasonvar.ru"]
                     and r.get("outboundTag") not in (None, "block", "direct"))
    direct_idx = next(i for i, r in enumerate(rules)
                      if r.get("domain") == ["domain:ru"])
    assert proxy_idx < direct_idx
    # Семантика: seasonvar.ru → реальный proxy-outbound ("Р"), ru → direct.
    assert rules[proxy_idx].get("outboundTag") == "Р"
    assert rules[proxy_idx].get("balancerTag") is None   # балансера нет — висячего тега быть не должно
    assert rules[direct_idx].get("outboundTag") == "direct"


def test_block_quic_flag_off_parity(monkeypatch):
    # SUB_JSON_BLOCK_QUIC=False → QUIC-правил нет (паритет со старым поведением).
    monkeypatch.setattr(xray_json.config, "SUB_JSON_BLOCK_QUIC", False)
    prof = xray_json.build_profile("Рига", [_VLESS_WS], "happ", happ_routing=_HAPP_ROUTING)
    quic = [r for r in prof["routing"]["rules"]
            if r.get("network") == "udp" and r.get("port") == "443"]
    assert quic == []


def test_happ_routing_domain_strategy():
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=_HAPP_ROUTING)
    assert prof["routing"]["domainStrategy"] == "IPIfNonMatch"


def test_happ_routing_dns_split_domestic_remote():
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=_HAPP_ROUTING)
    dns = prof["dns"]
    # ProxySites — на Remote-резолвере ПЕРВЫМ (раньше Domestic): иначе .ru-домен из
    # ProxySites ушёл бы на цензурирующий РФ-резолвер по широкому domain:ru.
    assert dns["servers"][0] == {
        "address": "https://cloudflare-dns.com/dns-query",
        "domains": ["domain:github.com", "domain:sihavpn.site"],
    }
    # Domestic-сервер следом — для DirectSites (skipFallback: без него
    # NXDOMAIN на локальный домен уйдёт спрашивать Remote и утечёт).
    _domestic = [s for s in dns["servers"] if isinstance(s, dict) and s.get("skipFallback")]
    assert _domestic == [{
        "address": "https://common.dot.dns.yandex.net/dns-query",
        "domains": ["domain:ru", "domain:vk.com"],
        "skipFallback": True,
    }]
    # Remote — дефолтный (последним, plain-строкой)
    assert dns["servers"][-1] == "https://cloudflare-dns.com/dns-query"
    # DnsHosts переносятся 1:1 — иначе DoH-домен не резолвнется (петля)
    assert dns["hosts"]["cloudflare-dns.com"] == "1.1.1.1"
    assert dns["hosts"]["common.dot.dns.yandex.net"] == "77.88.8.8"


def test_dns_remote_fallback_chain():
    """RemoteDNSFallbacks — резервные прокси-резолверы ПОСЛЕ основного, по порядку
    (отказоустойчивость: xray пробит их, если основной не ответил). Строка и
    {type,domain,ip} оба принимаются."""
    hr = {**_HAPP_ROUTING,
          "RemoteDNSFallbacks": ["https://dns.quad9.net/dns-query",
                                 {"type": "DoH", "domain": "https://dns.google/dns-query", "ip": "8.8.8.8"}]}
    servers = xray_json._happ_to_xray_dns(hr)["servers"]
    remotes = [s for s in servers if isinstance(s, str)]
    assert remotes == ["https://cloudflare-dns.com/dns-query",
                       "https://dns.quad9.net/dns-query",
                       "https://dns.google/dns-query"]


def test_dns_domestic_fallback_chain():
    """DomesticDNSFallbacks — резервы для DirectSites (RU), тоже skipFallback, по порядку."""
    hr = {**_HAPP_ROUTING, "DomesticDNSFallbacks": ["https://dns2.yandex.ru/dns-query"]}
    domestics = [s for s in xray_json._happ_to_xray_dns(hr)["servers"]
                 if isinstance(s, dict) and s.get("skipFallback")]
    assert [d["address"] for d in domestics] == [
        "https://common.dot.dns.yandex.net/dns-query",
        "https://dns2.yandex.ru/dns-query"]
    assert all(d["skipFallback"] and d["domains"] for d in domestics)


def test_dns_fallback_empty_backcompat():
    """Без Fallback-полей поведение прежнее: 1 domestic (первым) + 1 remote (последним)."""
    servers = xray_json._happ_to_xray_dns(_HAPP_ROUTING)["servers"]
    assert isinstance(servers[0], dict)
    assert servers[-1] == "https://cloudflare-dns.com/dns-query"


def test_fallback_addrs_normalizes():
    out = xray_json._fallback_addrs([
        "https://a/dns-query", {"type": "DoH", "domain": "https://b/dns-query"},
        {"type": "DoT", "domain": "", "ip": "9.9.9.9"}, "  ", None, 123])
    assert out == ["https://a/dns-query", "https://b/dns-query", "9.9.9.9"]


def test_happ_routing_dns_ip_only():
    # Type=DoT / нет DoH-URL → используется IP
    hr = {**_HAPP_ROUTING, "RemoteDNSType": "DoT", "RemoteDNSDomain": "",
          "DomesticDNSDomain": "", "DomesticDNSType": "", "DirectSites": []}
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    assert prof["dns"]["servers"] == ["1.1.1.1"]


def test_dns_query_strategy_default_and_override():
    """QueryStrategy: нет ключа → дефолт UseIP; задан → как есть."""
    assert xray_json._happ_to_xray_dns(_HAPP_ROUTING)["queryStrategy"] == "UseIP"
    hr = {**_HAPP_ROUTING, "QueryStrategy": "UseIPv4"}
    assert xray_json._happ_to_xray_dns(hr)["queryStrategy"] == "UseIPv4"


def test_dns_domestic_expect_ips():
    """DomesticDNSExpectIPs → каждому domestic-серверу (RU) добавляется expectIPs
    (ответ РФ-резолвера принимается только если IP из набора — анти-подмена)."""
    hr = {**_HAPP_ROUTING, "DomesticDNSExpectIPs": ["geoip:ru", "  "]}
    domestics = [s for s in xray_json._happ_to_xray_dns(hr)["servers"]
                 if isinstance(s, dict) and s.get("skipFallback")]
    assert domestics and all(d["expectIPs"] == ["geoip:ru"] for d in domestics)
    # без ключа — поля expectIPs нет (паритет со старым выводом)
    base = [s for s in xray_json._happ_to_xray_dns(_HAPP_ROUTING)["servers"] if isinstance(s, dict)]
    assert all("expectIPs" not in d for d in base)


def test_dns_proxysites_on_remote_before_domestic():
    """ProxySites резолвятся Remote-резолвером РАНЬШЕ Domestic. Иначе .ru-домен из
    ProxySites (заблокированный РКН seasonvar.ru/rutracker.org) матчит широкий
    `domain:ru` у Domestic, уходит на РФ-резолвер и цензурируется (NXDOMAIN) →
    сайт не резолвится. Remote-ProxySites идёт БЕЗ skipFallback (при сбое падает
    на bare-Remote в конце, а не на цензурирующий Domestic)."""
    hr = {**_HAPP_ROUTING,
          "ProxySites": ["domain:seasonvar.ru", "domain:rutracker.org"],
          "DirectSites": ["domain:ru"]}
    servers = xray_json._happ_to_xray_dns(hr)["servers"]
    # первым — Remote c ProxySites-доменами, без skipFallback
    assert servers[0] == {
        "address": "https://cloudflare-dns.com/dns-query",
        "domains": ["domain:seasonvar.ru", "domain:rutracker.org"],
    }
    # ProxySites-сервер (без skipFallback) стоит РАНЬШЕ Domestic (со skipFallback)
    idx_proxy = next(i for i, s in enumerate(servers)
                     if isinstance(s, dict) and not s.get("skipFallback"))
    idx_dom = next(i for i, s in enumerate(servers)
                   if isinstance(s, dict) and s.get("skipFallback"))
    assert idx_proxy < idx_dom
    # Backcompat: без Domestic-скоупа (DirectSites пуст) ProxySites-Remote НЕ
    # добавляется — bare-Remote и так ловит всё, вывод прежний.
    hr2 = {**_HAPP_ROUTING, "DirectSites": []}
    servers2 = xray_json._happ_to_xray_dns(hr2)["servers"]
    assert not any(isinstance(s, dict) and not s.get("skipFallback") for s in servers2)


def test_dns_bool_flags_only_when_set():
    """serveStale/enableParallelQuery/disableFallback/disableFallbackIfMatch —
    только если ключ задан (иначе поле не добавляем → паритет со старым выводом)."""
    base = xray_json._happ_to_xray_dns(_HAPP_ROUTING)
    for k in ("serveStale", "enableParallelQuery", "disableFallback", "disableFallbackIfMatch"):
        assert k not in base
    hr = {**_HAPP_ROUTING, "DnsServeStale": "true", "DnsEnableParallelQuery": True,
          "DnsDisableFallback": "false", "DnsDisableFallbackIfMatch": "1"}
    dns = xray_json._happ_to_xray_dns(hr)
    assert dns["serveStale"] is True
    assert dns["enableParallelQuery"] is True
    assert dns["disableFallback"] is False
    assert dns["disableFallbackIfMatch"] is True


def test_fakedns_enabled_wires_full_chain():
    hr = {**_HAPP_ROUTING, "FakeDNS": "true"}
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    # fakedns pool на top-level (стандартный TEST-NET диапазон xray)
    assert prof["fakedns"] == [{"ipPool": "198.18.0.0/15", "poolSize": 65535}]
    # dns.servers — fakedns первым (клиент видит фейковый IP сразу)
    assert prof["dns"]["servers"][0] == "fakedns"
    # sniffing.destOverride — fakedns первым (иначе http/tls sniffer вернёт
    # реальный домен без консультации с fakedns → весь смысл теряется)
    for inb in prof["inbounds"]:
        assert inb["sniffing"]["destOverride"][0] == "fakedns"
    # dns-out outbound + правило перехвата 53 порта на позиции 0
    assert any(o.get("tag") == "dns-out" and o.get("protocol") == "dns"
               for o in prof["outbounds"])
    assert prof["routing"]["rules"][0] == {"type": "field", "port": 53, "outboundTag": "dns-out"}


def test_fakedns_disabled_by_default():
    # FakeDNS="false" (или отсутствует) — никаких fakedns-артефактов
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=_HAPP_ROUTING)
    assert "fakedns" not in prof
    assert not any(o.get("protocol") == "dns" for o in prof["outbounds"])
    assert "fakedns" not in prof["inbounds"][0]["sniffing"]["destOverride"]
    # ни одно из user-правил не про 53-порт
    for r in prof["routing"]["rules"]:
        assert r.get("port") != 53


def test_fakedns_bool_true_accepted():
    # HAPP хранит булевы строками, но нативный bool тоже должен работать
    hr = {**_HAPP_ROUTING, "FakeDNS": True}
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    assert prof["fakedns"]


def test_build_subscription_loads_routing_once(monkeypatch, tmp_path):
    # build_subscription должен читать routing.json ОДИН раз на всю подписку,
    # а не на каждый контейнер (иначе N файловых операций на N серверов).
    routing_file = tmp_path / "routing.json"
    routing_file.write_text(json.dumps(_HAPP_ROUTING))
    monkeypatch.setattr(xray_json, "_ROUTING_PATH", routing_file)
    reads = {"n": 0}
    orig = xray_json.load_routing_config

    def _counted():
        reads["n"] += 1
        return orig()
    monkeypatch.setattr(xray_json, "load_routing_config", _counted)

    groups = [
        ({"id": 1, "display_name": "A", "name": "a"}, [_VLESS_WS]),
        ({"id": 2, "display_name": "B", "name": "b"}, [_VLESS_WS]),
        ({"id": 3, "display_name": "C", "name": "c"}, [_VLESS_WS]),
    ]
    out = xray_json.build_subscription(groups, "happ")
    assert len(out) == 3
    assert reads["n"] == 1                          # одно чтение на 3 сервера
    # и правила из routing.json действительно применились ко всем контейнерам
    for prof in out:
        assert prof["routing"]["domainStrategy"] == "IPIfNonMatch"


def test_load_routing_config_missing_file_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(xray_json, "_ROUTING_PATH", tmp_path / "does-not-exist.json")
    assert xray_json.load_routing_config() is None


def test_load_routing_config_bad_json_returns_none(monkeypatch, tmp_path):
    p = tmp_path / "routing.json"
    p.write_text("{ not json")
    monkeypatch.setattr(xray_json, "_ROUTING_PATH", p)
    assert xray_json.load_routing_config() is None


def test_load_routing_config_non_object_returns_none(monkeypatch, tmp_path):
    p = tmp_path / "routing.json"
    p.write_text('["array-not-object"]')
    monkeypatch.setattr(xray_json, "_ROUTING_PATH", p)
    assert xray_json.load_routing_config() is None


def test_empty_lists_do_not_create_empty_rules():
    hr = {**_HAPP_ROUTING, "BlockSites": [], "BlockIp": [], "DirectIp": [],
          "ProxyIp": []}
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    for r in prof["routing"]["rules"][:-1]:          # без финального catch-all
        assert r.get("domain") or r.get("ip")        # ни одного пустого правила
    # осталось: QUIC-block ProxySites (domain), ProxySites→balancer (domain),
    # DirectSites (domain), + финал = 4 (QUIC-глушилка дефолт вкл.)
    assert len(prof["routing"]["rules"]) == 4


def test_fakedns_does_not_double_when_already_present():
    # Идемпотентность: если dns.servers уже содержит "fakedns" (внешне заданный
    # routing), повторно добавлять нельзя — иначе xray на дубликате может ругаться
    hr = {**_HAPP_ROUTING, "FakeDNS": "true", "DnsHosts": {}, "DirectSites": [],
          "RemoteDNSDomain": "", "DomesticDNSDomain": "",
          "RemoteDNSIP": "", "DomesticDNSIP": ""}
    prof = xray_json.build_profile("Р", [_VLESS_WS], "happ", happ_routing=hr)
    fakedns_count = sum(
        1 for s in prof["dns"]["servers"]
        if s == "fakedns" or (isinstance(s, dict) and s.get("address") == "fakedns")
    )
    assert fakedns_count == 1


# ─── Пулы v2 (M2): пер-пул overrides + connection/lifeline контейнеры ─────────
def test_observatory_interval_override():
    """ov перекрывает глобальный интервал; None → глобал (паритет)."""
    assert xray_json._observatory_interval("incy", {"observatory_interval": "42s"}) == "42s"
    # happ берёт свой, если задан
    assert xray_json._observatory_interval(
        "happ", {"observatory_interval": "42s", "observatory_interval_happ": "9s"}) == "9s"
    # пусто в ov → фолбэк на глобал (не пусто/жёсткий дефолт)
    assert xray_json._observatory_interval("incy", {"observatory_interval": ""}) in (
        (config_val("SUB_JSON_OBSERVATORY_INTERVAL") or "5m"),)


def config_val(name):
    from core import config
    return getattr(config, name, None)


def test_balancer_setup_override_strategy():
    key, _obs, strat = xray_json._balancer_setup(["a", "b"], "5m", {"balancer_strategy": "leastPing"})
    assert key == "observatory" and strat == {"type": "leastPing"}
    # None → дефолт (leastLoad/burstObservatory)
    key2, _o2, _s2 = xray_json._balancer_setup(["a"], "5m", None)
    assert key2 == "burstObservatory"


def test_ping_url_hot_reload(monkeypatch):
    """SUB_JSON_PING_URL — hot-reload адрес зонда observatory; пусто → gstatic-дефолт."""
    from core import config
    monkeypatch.setattr(config, "SUB_JSON_PING_URL", "http://example.com/gen_204")
    assert xray_json._ping_url() == "http://example.com/gen_204"
    monkeypatch.setattr(config, "SUB_JSON_PING_URL", "  ")   # пусто/пробелы → дефолт
    assert xray_json._ping_url() == xray_json._PING_URL_DEFAULT
    assert xray_json._PING_URL_DEFAULT.startswith("http://")


def test_ping_url_injected_into_balancer(monkeypatch):
    """Адрес зонда попадает в burstObservatory.pingConfig (leastLoad) и в
    observatory.probeUrl (leastPing) — оба берут config.SUB_JSON_PING_URL."""
    from core import config
    monkeypatch.setattr(config, "SUB_JSON_PING_URL", "http://ping.test/generate_204")
    # leastLoad (дефолт) → burstObservatory.pingConfig
    _k, burst, _s = xray_json._balancer_setup(["a", "b"], "90s", None)
    pc = burst["pingConfig"]
    assert pc["destination"] == "http://ping.test/generate_204"
    assert pc["connectivity"] == "http://ping.test/generate_204"
    assert pc["interval"] == "90s"        # interval-параметр перекрывает дефолт _OBS_PING
    # leastPing → observatory.probeUrl
    _k2, obs, _s2 = xray_json._balancer_setup(["a"], "90s", {"balancer_strategy": "leastPing"})
    assert obs["probeUrl"] == "http://ping.test/generate_204"


def test_policy_override_direct():
    """Пер-пул policy применяется напрямую, минуя флаг RELAX."""
    pol = xray_json._policy({"policy_uplink_only": 3, "policy_downlink_only": 7})
    lvl = pol["levels"]["0"]
    assert lvl["uplinkOnly"] == 3 and lvl["downlinkOnly"] == 7
    # None → дефолтные значения (0/0 = дефолт xray, если RELAX off)
    base = xray_json._policy(None)["levels"]["0"]
    assert base["uplinkOnly"] in (0, config_val("SUB_JSON_POLICY_UPLINK_ONLY"))


def test_routing_path_for_fallback(tmp_path, monkeypatch):
    """ref без файла → общий routing.json; с файлом → per-pool."""
    base = xray_json._routing_path_for(None)
    assert base.name == "routing.json"
    # несуществующий ref → общий
    assert xray_json._routing_path_for("nope").name == "routing.json"


def test_build_connection_profile_single_no_balancer():
    """Connection-пул: один outbound, без observatory/balancer."""
    prof = xray_json.build_connection_profile("NL-1", _VLESS_WS, "generic")
    assert prof is not None
    assert "burstObservatory" not in prof and "observatory" not in prof
    assert "balancers" not in prof["routing"]
    # ровно один proxy-outbound + direct + block
    tags = [o["tag"] for o in prof["outbounds"]]
    assert "direct" in tags and "block" in tags
    proxies = [o for o in prof["outbounds"] if o["protocol"] not in ("freedom", "blackhole", "dns")]
    assert len(proxies) == 1
    # финальное правило гонит tcp,udp в это подключение
    finals = [r for r in prof["routing"]["rules"] if r.get("network") == "tcp,udp"]
    assert finals and finals[-1]["outboundTag"] == proxies[0]["tag"]


def test_build_connection_profile_lifeline_tg_only():
    """Lifeline: Telegram → подключение, остальное → direct."""
    prof = xray_json.build_connection_profile("Lifeline", _VLESS_WS, "generic",
                                              telegram_only=True)
    rules = prof["routing"]["rules"]
    tg = [r for r in rules if "geosite:telegram" in (r.get("domain") or [])]
    assert tg, "нет правила geosite:telegram"
    conn_tag = tg[0]["outboundTag"]
    # финал (tcp,udp) уходит в direct, НЕ в подключение
    final = [r for r in rules if r.get("network") == "tcp,udp"][-1]
    assert final["outboundTag"] == "direct"
    assert conn_tag != "direct"


def test_build_connection_profile_lifeline_explicit_telegram_fallback():
    """TG матчится не только по geosite/geoip (зависят от geo-файлов клиента), но и по
    ЯВНЫМ доменам/CIDR Telegram — иначе на форках с неполным geo TG уходит в direct и
    «не грузит». Явные домен+CIDR идут в тот же outbound подключения, что и geosite."""
    prof = xray_json.build_connection_profile("Lifeline", _VLESS_WS, "generic",
                                              telegram_only=True)
    rules = prof["routing"]["rules"]
    ip_rule = [r for r in rules if "geoip:telegram" in (r.get("ip") or [])][0]
    dom_rule = [r for r in rules if "geosite:telegram" in (r.get("domain") or [])][0]
    # официальные CIDR/домены Telegram присутствуют и ведут в подключение (не direct)
    assert "149.154.160.0/20" in ip_rule["ip"]
    assert "domain:t.me" in dom_rule["domain"]
    assert ip_rule["outboundTag"] == dom_rule["outboundTag"] != "direct"


def test_build_connection_profile_bad_uri_none():
    assert xray_json.build_connection_profile("x", "not-a-uri", "generic") is None


def test_build_profile_overrides_strategy_applied():
    """build_profile прокидывает overrides в балансировщик."""
    prof = xray_json.build_profile("NL", [_VLESS_WS, _VLESS_GRPC], "generic",
                                   overrides={"balancer_strategy": "leastPing"})
    assert "observatory" in prof  # leastPing → классический observatory
    assert prof["routing"]["balancers"][0]["strategy"] == {"type": "leastPing"}


# ─────────── geo-strip для vanilla (v2raytun) ───────────
def test_is_geo_token():
    assert xray_json._is_geo_token("geosite:google")
    assert xray_json._is_geo_token("geoip:ru")
    assert xray_json._is_geo_token("GeoIP:RU")          # регистр не важен
    assert xray_json._is_geo_token("ext:mydata:cat")
    assert not xray_json._is_geo_token("youtube.com")
    assert not xray_json._is_geo_token("1.2.3.4/24")
    assert not xray_json._is_geo_token(123)


def test_strip_geo_keeps_literals():
    hr = {
        "ProxySites": ["geosite:google", "youtube.com"],
        "DirectSites": ["geosite:category-ru", "mail.ru"],
        "BlockSites": ["geosite:category-ads"],
        "DirectIp": ["geoip:ru", "10.0.0.0/8"],
        "DomesticDNSExpectIPs": ["geoip:ru"],
        "RemoteDNSIP": "1.1.1.1",           # не трогаем
    }
    out = xray_json.strip_geo_from_routing(hr)
    assert out["ProxySites"] == ["youtube.com"]
    assert out["DirectSites"] == ["mail.ru"]
    assert out["BlockSites"] == []
    assert out["DirectIp"] == ["10.0.0.0/8"]
    assert out["DomesticDNSExpectIPs"] == []
    assert out["RemoteDNSIP"] == "1.1.1.1"
    assert hr["ProxySites"] == ["geosite:google", "youtube.com"]   # вход не мутирован


_GEO_HR = {
    "ProxySites": ["geosite:google", "youtube.com"],
    "DirectSites": ["geosite:category-ru", "mail.ru"],
    "DomesticDNSIP": "77.88.8.8", "RemoteDNSIP": "1.1.1.1",
    "DomesticDNSExpectIPs": ["geoip:ru"],
}


def test_build_subscription_generic_strips_geo(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_GENERIC_STRIP_GEO", True, raising=False)
    groups = [({"id": 1, "display_name": "США"}, [_VLESS_WS])]
    body = json.dumps(xray_json.build_subscription(groups, "generic", happ_routing=dict(_GEO_HR)))
    assert "geosite:" not in body and "geoip:" not in body
    assert "youtube.com" in body and "mail.ru" in body   # литералы сохранены


def test_build_subscription_happ_keeps_geo():
    groups = [({"id": 1, "display_name": "США"}, [_VLESS_WS])]
    body = json.dumps(xray_json.build_subscription(groups, "happ", happ_routing=dict(_GEO_HR)))
    assert "geosite:google" in body and "geoip:ru" in body   # форкам гео оставляем


def test_build_subscription_generic_strip_off(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_GENERIC_STRIP_GEO", False, raising=False)
    groups = [({"id": 1, "display_name": "США"}, [_VLESS_WS])]
    body = json.dumps(xray_json.build_subscription(groups, "generic", happ_routing=dict(_GEO_HR)))
    assert "geosite:google" in body   # флаг off → гео остаётся (прежнее поведение)


def test_build_profile_generic_strips_geo():
    """Строгая проверка на самом билдере (не только через build_subscription)."""
    prof = xray_json.build_profile("США", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR))
    assert "geosite:" not in json.dumps(prof) and "geoip:" not in json.dumps(prof)


def test_build_connection_profile_generic_strips_geo():
    """Пул подключений (собирается в web.py МИМО build_subscription) тоже без гео."""
    prof = xray_json.build_connection_profile("Pool", _VLESS_WS, "generic",
                                              happ_routing=dict(_GEO_HR))
    body = json.dumps(prof)
    assert "geosite:" not in body and "geoip:" not in body
    assert "mail.ru" in body          # литерал сохранён


def test_build_connection_profile_happ_keeps_geo():
    prof = xray_json.build_connection_profile("Pool", _VLESS_WS, "happ",
                                              happ_routing=dict(_GEO_HR))
    assert "geosite:category-ru" in json.dumps(prof)


# ═════════ per-platform гео-стрип (v2raytun desktop=sing-box / mobile=Xray) ═════════

def test_ua_keeps_geo():
    assert xray_json.ua_keeps_geo("v2raytun/android") is True
    assert xray_json.ua_keeps_geo("v2raytun/ios") is True        # iOS подтверждён (Xray)
    assert xray_json.ua_keeps_geo("v2raytun/windows") is False
    # ⚠️ критично: "ios" НЕ должен матчить "macos" (иначе macOS c sing-box упал бы)
    assert xray_json.ua_keeps_geo("v2raytun/macos") is False
    assert xray_json.ua_keeps_geo("v2raytun/linux") is False
    assert xray_json.ua_keeps_geo("v2rayTun") is False           # без платформы
    assert xray_json.ua_keeps_geo("") is False


def test_should_strip_geo():
    S = xray_json.should_strip_geo
    # форки — никогда (гео нативно)
    assert S("incy", "v2raytun/windows", True) is False
    assert S("happ", "anything", True) is False
    # generic desktop/unknown + флаг → режем (sing-box упадёт)
    assert S("generic", "v2raytun/windows", True) is True
    assert S("generic", "v2raytun/macos", True) is True          # macOS неизвестен → режем
    assert S("generic", "", True) is True                        # легаси/тесты — как раньше
    # generic МОБИЛЬНЫЙ (android/ios) → НЕ режем (Xray без sing-box)
    assert S("generic", "v2raytun/android", True) is False
    assert S("generic", "v2raytun/ios", True) is False
    # kill-switch: флаг off → никогда
    assert S("generic", "v2raytun/windows", False) is False
    assert S("generic", "v2raytun/android", False) is False


def test_build_subscription_generic_desktop_strips_geo():
    groups = [({"id": 1, "display_name": "США"}, [_VLESS_WS])]
    body = json.dumps(xray_json.build_subscription(
        groups, "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/windows"))
    assert "geosite:" not in body and "geoip:" not in body       # desktop → вырезано


def test_build_subscription_generic_mobile_keeps_geo():
    groups = [({"id": 1, "display_name": "США"}, [_VLESS_WS])]
    body = json.dumps(xray_json.build_subscription(
        groups, "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/android"))
    assert "geosite:category-ru" in body and "geoip:ru" in body  # mobile → гео оставлено


def test_merge_ru_direct():
    hr = {"DirectSites": ["domain:ru", "domain:vk.com"], "DirectIp": ["10.0.0.0/8"]}
    ru = {"DirectSites": ["domain:yandex.net", "domain:vk.com"],  # vk.com — дубль
          "DirectIp": ["5.45.192.0/18", "10.0.0.0/8"]}            # 10.0.0.0/8 — дубль
    out = xray_json.merge_ru_direct(hr, ru)
    # routing впереди, РФ-список следом, дубли убраны, порядок сохранён
    assert out["DirectSites"] == ["domain:ru", "domain:vk.com", "domain:yandex.net"]
    assert out["DirectIp"] == ["10.0.0.0/8", "5.45.192.0/18"]
    assert hr["DirectSites"] == ["domain:ru", "domain:vk.com"]    # вход не мутирован
    # пустой/None ru → hr как есть
    assert xray_json.merge_ru_direct(hr, None) == hr
    assert xray_json.merge_ru_direct(hr, {}) == hr


def test_desktop_gets_ru_direct(monkeypatch):
    monkeypatch.setattr(xray_json, "load_ru_direct",
                        lambda: {"DirectSites": ["domain:yandex.net"],
                                 "DirectIp": ["5.45.192.0/18"]})
    monkeypatch.setattr(xray_json.config, "SUB_DESKTOP_RU_DIRECT", True, raising=False)
    # desktop: гео вырезано, РФ-литералы дописаны
    body_w = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/windows"))
    assert "geoip:" not in body_w and "geosite:" not in body_w
    assert "domain:yandex.net" in body_w and "5.45.192.0/18" in body_w
    # mobile: гео оставлено, РФ-литералы НЕ дописаны (у них geoip:ru)
    body_a = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/android"))
    assert "geoip:ru" in body_a
    assert "domain:yandex.net" not in body_a and "5.45.192.0/18" not in body_a


def test_desktop_ru_direct_flag_off(monkeypatch):
    monkeypatch.setattr(xray_json, "load_ru_direct",
                        lambda: {"DirectSites": ["domain:yandex.net"]})
    monkeypatch.setattr(xray_json.config, "SUB_DESKTOP_RU_DIRECT", False, raising=False)
    body = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/windows"))
    assert "geoip:" not in body                       # гео всё равно вырезано
    assert "domain:yandex.net" not in body            # но РФ-литералы НЕ дописаны


def test_build_standalone_cdn_mobile_keeps_geo():
    # СВОБОДА-путь (build_standalone_cdn_profile) — тоже per-platform.
    ob = {"tag": "cdn-svoboda", "protocol": "vless",
          "settings": {"vnext": [{"address": "x", "port": 443,
                                  "users": [{"id": "u"}]}]},
          "streamSettings": {"network": "tcp"}}
    prof_a = xray_json.build_standalone_cdn_profile(
        "СВОБОДА", ob, "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/android")
    assert "geoip:ru" in json.dumps(prof_a)
    prof_w = xray_json.build_standalone_cdn_profile(
        "СВОБОДА", ob, "generic", happ_routing=dict(_GEO_HR), user_agent="v2raytun/windows")
    assert "geoip:" not in json.dumps(prof_w)


# ═════════ эксперименты на debug-ключах (пер-ключ debug_config) ═════════

def test_sanitize_debug_config():
    S = xray_json.sanitize_debug_config
    assert S(None) == {}
    assert S("") == {}
    assert S("не json") == {}
    assert S(123) == {}
    # dict и JSON-строка дают одно и то же; container_override отфильтрован по whitelist
    raw = {"disable_geo_strip": 1, "container_override": {"log": {"loglevel": "debug"},
                                                          "outbounds": [{"x": 1}]}}
    out = S(raw)
    assert out["disable_geo_strip"] is True
    assert out["container_override"] == {"log": {"loglevel": "debug"}}   # outbounds выкинут
    assert xray_json.sanitize_debug_config(json.dumps(raw)) == out        # str == dict
    # container_override как JSON-строка внутри поля — тоже парсится
    out2 = S({"container_override": '{"policy": {"levels": {}}, "dns": 1}'})
    assert out2 == {"container_override": {"policy": {"levels": {}}}}
    # пустой/мусорный override → ключ не появляется
    assert S({"container_override": "не json"}) == {}
    assert S({"container_override": {"dns": 1}}) == {}                    # нет whitelist-ключей
    # no_cache + device_limit (debug v2)
    assert S({"no_cache": 1})["no_cache"] is True
    assert S({"no_cache": 0})["no_cache"] is False
    assert S({"device_limit": "4"})["device_limit"] == 4
    assert S({"device_limit": 99})["device_limit"] == 6                   # кламп до 6
    assert S({"device_limit": -3})["device_limit"] == 0                   # кламп до 0
    assert S({"device_limit": "мусор"})["device_limit"] == 0
    assert "device_limit" not in S({"no_cache": True})                    # ключа нет → не появляется


def test_debug_no_cache():
    N = xray_json.debug_no_cache
    assert N(None) is False                 # не debug → из кэша
    assert N({}) is False                   # debug без no_cache → из кэша (как обычный)
    assert N({"no_cache": True}) is True
    assert N({"no_cache": False}) is False


def test_debug_device_limit():
    L = xray_json.debug_device_limit
    assert L(None) == 0
    assert L({}) == 0                        # безлимит по умолчанию
    assert L({"device_limit": 3}) == 3
    assert L({"device_limit": 10}) == 6      # кламп
    assert L({"device_limit": 0}) == 0


def test_debug_keep_geo():
    K = xray_json.debug_keep_geo
    assert K(None, True) is False          # не debug-ключ → гео режем, флаг не важен
    assert K(None, False) is False
    assert K({}, True) is True             # нет пер-ключ значения → глобальный дефолт
    assert K({}, False) is False
    assert K({"disable_geo_strip": True}, False) is True    # пер-ключ важнее глобали
    assert K({"disable_geo_strip": False}, True) is False   # пер-ключ выкл перебивает глоб вкл


def test_debug_container_override():
    assert xray_json.debug_container_override(None) == {}
    assert xray_json.debug_container_override({}) == {}
    assert xray_json.debug_container_override({"disable_geo_strip": True}) == {}
    co = {"log": {"loglevel": "debug"}}
    assert xray_json.debug_container_override({"container_override": co}) == co


def test_keep_geo_keeps_geo_on_desktop():
    """keep_geo=True → desktop-vanilla получает гео ЦЕЛИКОМ (эксперимент debug-ключа:
    полный Xray-конфиг для проверки ядра на v2raytun)."""
    body = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR),
        user_agent="v2raytun/windows", keep_geo=True))
    assert "geoip:ru" in body and "geosite:category-ru" in body


def test_keep_geo_false_strips_on_desktop(monkeypatch):
    """keep_geo=False (деф., обычный клиент) → гео режется как раньше."""
    monkeypatch.setattr(xray_json.config, "SUB_GENERIC_STRIP_GEO", True, raising=False)
    monkeypatch.setattr(xray_json, "load_ru_direct", lambda: None)
    body = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR),
        user_agent="v2raytun/windows"))   # keep_geo по умолчанию False
    assert "geoip:" not in body and "geosite:" not in body


def test_keep_geo_noop_for_mobile():
    """Мобильному vanilla гео и так не режется — keep_geo ничего не меняет."""
    body = json.dumps(xray_json.build_profile(
        "NL", [_VLESS_WS], "generic", happ_routing=dict(_GEO_HR),
        user_agent="v2raytun/android", keep_geo=True))
    assert "geoip:ru" in body


# ── Кнопки карточки подписки по типу клиента (subscription_button_urls) ──
_SUP = "https://t.me/sihasupport_bot"   # бот поддержки
_VPN = "https://t.me/SihaVPN_bot"       # ВПН-бот


def test_sub_buttons_incy_support_to_support_bot():
    """INCY: «Поддержка» (support-url) → бот поддержки; «Канал/Бот» (announce-url)
    → ВПН-бот; баннер → ВПН-бот."""
    b = xray_json.subscription_button_urls("incy", _SUP, _VPN, v2=True)
    assert b["support"] == _SUP
    assert b["announce"] == _VPN
    assert b["banner"] == _VPN


def test_sub_buttons_happ_support_to_support_bot():
    """HAPP: бот-кнопка = support-url → бот поддержки; announce (форк) → ВПН-бот."""
    b = xray_json.subscription_button_urls("happ", _SUP, _VPN, v2=True)
    assert b["support"] == _SUP
    assert b["announce"] == _VPN


def test_sub_buttons_v2raytun_announce_to_support_bot():
    """v2raytun (generic) читает ТОЛЬКО announce-url → его единственная бот-ссылка
    должна вести в бот поддержки."""
    b = xray_json.subscription_button_urls("generic", _SUP, _VPN, v2=True)
    assert b["support"] == _SUP        # generic игнорит, но значение корректное
    assert b["announce"] == _SUP       # ключевое: v2raytun → бот поддержки
    assert b["banner"] == _VPN


def test_sub_buttons_v2_off_legacy():
    """Флаг OFF → всё = legacy_url (прежнее единое поведение, мгновенный откат)."""
    b = xray_json.subscription_button_urls("incy", _SUP, _VPN, v2=False,
                                           legacy_url=_VPN)
    assert b == {"support": _VPN, "announce": _VPN, "banner": _VPN}


# ─────────── порядок routing.rules: домены выше IP (IPOnDemand) ───────────

def _rules_sample():
    from panel import xray_json as xj
    return xj._happ_to_xray_rules({
        "BlockSites": ["domain:ads.example"],
        "BlockIp": ["203.0.113.0/24"],
        "ProxySites": ["domain:rutracker.org"],
        "ProxyIp": ["1.1.1.1/32"],
        "DirectSites": ["domain:ru"],
        "DirectIp": ["geoip:ru"],
    })


def test_routing_rules_domains_before_ips():
    """Все доменные правила — выше всех IP-правил: при IPOnDemand решение по
    имени принимается без единого DNS-запроса."""
    rules = _rules_sample()
    kinds = ["domain" if "domain" in r else "ip" for r in rules]
    assert "ip" in kinds and "domain" in kinds
    assert kinds == sorted(kinds, key=lambda k: 0 if k == "domain" else 1), kinds


def test_routing_rules_proxy_domain_above_direct_domain():
    """ProxySites обязан оставаться выше DirectSites: `domain:ru` иначе
    перехватит `rutracker.org` и сайт утечёт в директ."""
    rules = _rules_sample()
    doms = [r for r in rules if "domain" in r]
    proxy_i = next(i for i, r in enumerate(doms) if r.get("balancerTag"))
    direct_i = next(i for i, r in enumerate(doms) if r.get("outboundTag") == "direct")
    assert proxy_i < direct_i


def test_routing_rules_buckets_keep_order_within_ip_group():
    """Внутри IP-группы порядок корзин прежний: block → proxy → direct."""
    ips = [r for r in _rules_sample() if "ip" in r]
    tags = [r.get("outboundTag") or r.get("balancerTag") for r in ips]
    assert tags.index("block") < tags.index("balancer") < tags.index("direct")


# ───── отдельный routing-набор для контейнеров ОБХОДА (BYPASS_ROUTING_REF) ─────

def test_bypass_routing_config_empty_ref_keeps_global():
    """Пусто → обход идёт на общих правилах (паритет, прод без ключа не трогаем)."""
    from panel import xray_json as xj
    hr = {"DirectSites": ["domain:ru"]}
    assert xj.bypass_routing_config(hr, "") is hr
    assert xj.bypass_routing_config(hr, None) is hr
    assert xj.bypass_routing_config(hr, "   ") is hr


def test_bypass_routing_config_missing_file_falls_back(monkeypatch):
    """Ref задан, но файла нет → тот же общий набор (fail-soft, не пустой routing)."""
    from panel import xray_json as xj
    hr = {"DirectSites": ["domain:ru"]}
    monkeypatch.setattr(xj, "load_routing_config", lambda ref=None: None)
    assert xj.bypass_routing_config(hr, "nosuch") is hr


def test_bypass_routing_config_uses_ref_file(monkeypatch):
    """Ref + файл есть → обход получает ИМЕННО его правила."""
    from panel import xray_json as xj
    glob = {"DirectSites": ["domain:ru", "geosite:category-googleplay"]}
    byp = {"DirectSites": ["domain:ru"]}            # у обхода googleplay НЕ в direct
    monkeypatch.setattr(xj, "load_routing_config",
                        lambda ref=None: byp if ref == "bypass" else glob)
    assert xj.bypass_routing_config(glob, "bypass") == byp


def test_bypass_containers_get_own_routing(monkeypatch):
    """Боевой путь: СВОБОДА собирается по bypass-набору, обычный контейнер — по общему.

    Кейс владельца: `geosite:category-googleplay` в direct у ОБЫЧНЫХ контейнеров,
    но не у обхода (там всё через туннель)."""
    from panel import xray_json as xj
    glob = {**_HAPP_ROUTING, "DirectSites": ["domain:ru", "geosite:category-googleplay"]}
    byp = {**_HAPP_ROUTING, "DirectSites": ["domain:ru"]}
    monkeypatch.setattr(xj, "load_routing_config",
                        lambda ref=None: byp if ref == "bypass" else None)
    monkeypatch.setattr(xj.config, "BYPASS_ROUTING_REF", "bypass", raising=False)

    profs = xj.build_subscription(
        [({"id": 1, "display_name": "Рига"}, [_VLESS_WS])], "happ",
        happ_routing=glob,
        cdn_ctx={"cdn_standalone": True, "uuid": "u-1",
                 "front_domain": "cdn.example.com", "svoboda_name": "СВОБОДА"},
    )
    names = [p.get("remarks") for p in profs]
    assert "СВОБОДА" in names, names

    def _direct_domains(prof):
        for r in prof["routing"]["rules"]:
            if r.get("outboundTag") == "direct" and "domain" in r:
                return r["domain"]
        return []

    normal = next(p for p in profs if p.get("remarks") == "Рига")
    svoboda = next(p for p in profs if p.get("remarks") == "СВОБОДА")
    assert "geosite:category-googleplay" in _direct_domains(normal)
    assert "geosite:category-googleplay" not in _direct_domains(svoboda)


def test_bypass_without_ref_matches_global(monkeypatch):
    """Ключ пуст → у обхода те же direct-домены, что у обычного (паритет)."""
    from panel import xray_json as xj
    glob = {**_HAPP_ROUTING, "DirectSites": ["domain:ru", "geosite:category-googleplay"]}
    monkeypatch.setattr(xj.config, "BYPASS_ROUTING_REF", "", raising=False)
    profs = xj.build_subscription(
        [({"id": 1, "display_name": "Рига"}, [_VLESS_WS])], "happ",
        happ_routing=glob,
        cdn_ctx={"cdn_standalone": True, "uuid": "u-1",
                 "front_domain": "cdn.example.com", "svoboda_name": "СВОБОДА"},
    )
    def _direct_domains(prof):
        for r in prof["routing"]["rules"]:
            if r.get("outboundTag") == "direct" and "domain" in r:
                return r["domain"]
        return []
    svoboda = next(p for p in profs if p.get("remarks") == "СВОБОДА")
    assert "geosite:category-googleplay" in _direct_domains(svoboda)


# ───────── finalmask (TCP mask / обфускация) из ссылки панели, дек-2026 ─────────
# Боевой случай: владелец включил TCP mask (фрагментация tlshello) на WS TLS
# инбаунде — 3x-ui положил её в ссылку как `fm=<json>`, а JSON-подписка про неё
# не знала и отдавала outbound без маски.

_FM_JSON = ('{"tcp":[{"type":"fragment","settings":{"packets":"tlshello",'
            '"lengths":["3-5","6-8","10-20"],"maxSplit":"3-6","delays":["5-15"]}}]}')


def _ws_uri_with_fm(fm: str = _FM_JSON) -> str:
    import urllib.parse as up
    return ("vless://ca8c95f36a77@www.appaz.xyz:443?encryption=none&type=ws&security=tls"
            "&host=www.appaz.xyz&sni=www.appaz.xyz&path=%2Fapi%2Frender%2Fstream"
            "&fp=randomized&fm=" + up.quote(fm))


def test_finalmask_from_qs_pure():
    import urllib.parse as up
    qs = {"fm": [up.quote(_FM_JSON)]}
    fm = xray_json.finalmask_from_qs(qs)
    assert fm["tcp"][0]["type"] == "fragment"
    assert fm["tcp"][0]["settings"]["packets"] == "tlshello"
    # нет / битое / не объект / пустое → None (вывод прежний)
    assert xray_json.finalmask_from_qs({}) is None
    assert xray_json.finalmask_from_qs({"fm": ["{не json"]}) is None
    assert xray_json.finalmask_from_qs({"fm": ['["tcp"]']}) is None
    assert xray_json.finalmask_from_qs({"fm": ["{}"]}) is None


def test_ws_outbound_carries_node_finalmask():
    """Маска, включённая на ноде, доезжает до клиента ВЕРБАТИМ."""
    ob = xray_json.uri_to_outbound(_ws_uri_with_fm(), "LV WS")
    fm = ob["streamSettings"]["finalmask"]
    assert fm == json.loads(_FM_JSON)
    # идентичность подключения не пострадала
    assert ob["streamSettings"]["network"] == "ws"
    assert ob["streamSettings"]["wsSettings"]["path"] == "/api/render/stream"


def test_no_finalmask_without_fm_param():
    """Нода маску не включила → поля в outbound нет (байт-в-байт прежний вывод)."""
    uri = _ws_uri_with_fm().split("&fm=")[0]
    ob = xray_json.uri_to_outbound(uri, "LV WS")
    assert "finalmask" not in ob["streamSettings"]


def test_client_stream_override_keeps_node_finalmask():
    """Правка инбаунда БЕЗ finalmask не теряет маску ноды; СВОЯ маска — важнее."""
    base = {"network": "ws", "security": "tls", "tlsSettings": {"serverName": "n.example"},
            "wsSettings": {"path": "/p"}, "finalmask": {"tcp": [{"type": "fragment"}]}}
    merged = xray_json.merge_client_stream_override(base, {"network": "ws", "security": "tls"})
    assert merged["finalmask"] == base["finalmask"]

    own = {"tcp": [{"type": "fragment", "settings": {"packets": "1-3"}}]}
    merged2 = xray_json.merge_client_stream_override(
        base, {"network": "ws", "security": "tls", "finalmask": own})
    assert merged2["finalmask"] == own


# ─── LastUpdated в профиле маршрутизации (экономия перекачки гео-баз) ───
def test_routing_last_updated_sets_when_absent():
    """Пусто → ставим mtime гео-баз: по нему клиент решает, качать ли базы."""
    from panel.xray_json import routing_with_last_updated
    out = routing_with_last_updated({"DirectSites": ["domain:ru"]}, 1765400000)
    assert out["LastUpdated"] == "1765400000"
    assert out["DirectSites"] == ["domain:ru"]      # остальное не тронуто


def test_routing_last_updated_keeps_owner_value():
    """Владелец задал своё значение в routing.json → НЕ перетираем."""
    from panel.xray_json import routing_with_last_updated
    src = {"LastUpdated": "1700000000"}
    assert routing_with_last_updated(src, 1765400000)["LastUpdated"] == "1700000000"


def test_routing_last_updated_noop_cases():
    """Нет файлов (ts<=0) / не-dict / пусто → тело байт-в-байт прежнее."""
    from panel.xray_json import routing_with_last_updated
    src = {"DirectSites": []}
    assert routing_with_last_updated(src, 0) is src
    assert routing_with_last_updated(src, -5) is src
    assert routing_with_last_updated({}, 123) == {}
    assert routing_with_last_updated(None, 123) is None
    # пустая строка/ноль у владельца = «не задано» → ставим свою метку
    assert routing_with_last_updated({"LastUpdated": ""}, 7)["LastUpdated"] == "7"
    assert routing_with_last_updated({"LastUpdated": "0"}, 7)["LastUpdated"] == "7"


def test_routing_last_updated_does_not_mutate_input():
    """Вход не мутируем — он приходит из кэша разбора routing.json."""
    from panel.xray_json import routing_with_last_updated
    src = {"DirectSites": ["domain:ru"]}
    routing_with_last_updated(src, 123)
    assert "LastUpdated" not in src
