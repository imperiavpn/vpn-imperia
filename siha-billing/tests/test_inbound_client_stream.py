"""Клиентская КОНФИГУРАЦИЯ подключения инбаунда (JSON-подписка).

Контракт (тест=бой): владелец правит в админке ПОЛНЫЙ клиентский outbound/
streamSettings инбаунда; правка едет в URI приватным `_sihastream` (b64 JSON) и
применяется ВЕРБАТИМ (`merge_client_stream_override`), НО идентичность ноды
(транспорт/security/host/path/sni/serviceName/reality-ключи) сохраняется. Нет
правки → выдача прежняя (keepalive xhttp на месте). Сохранение извлекает
streamSettings из полного outbound или голого streamSettings
(`_inbound_stream_override`)."""
from __future__ import annotations

import base64
import json

from panel import xray_api, xray_json


def _b64(obj) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(obj, separators=(",", ":")).encode("utf-8")).decode("ascii")


# ─────────── константа параметра синхронизирована между модулями ───────────
def test_sihastream_param_in_sync():
    assert xray_api._SIHASTREAM_PARAM == xray_json._SIHASTREAM_PARAM == "_sihastream"


# ─────────── _decode_sihastream ───────────
def test_decode_roundtrip_and_garbage():
    blob = _b64({"network": "ws", "security": "tls"})
    assert xray_json._decode_sihastream({"_sihastream": [blob]}) == {
        "network": "ws", "security": "tls"}
    assert xray_json._decode_sihastream({}) == {}
    assert xray_json._decode_sihastream({"_sihastream": ["@@notb64@@"]}) == {}


# ─────────── _inbound_stream_override (извлекалка на сохранении/инжекте) ───────────
def test_stream_override_from_full_outbound():
    ob = {"tag": "x", "protocol": "vless",
          "settings": {"vnext": [{"address": "h", "port": 443, "users": [{"id": "u"}]}]},
          "streamSettings": {"network": "grpc", "security": "tls",
                             "grpcSettings": {"serviceName": "svc"}}}
    ss = xray_api._inbound_stream_override(ob)
    assert ss == {"network": "grpc", "security": "tls", "grpcSettings": {"serviceName": "svc"}}


def test_stream_override_from_bare_streamsettings_and_json_string():
    bare = {"network": "ws", "security": "tls", "tlsSettings": {"fingerprint": "chrome"}}
    assert xray_api._inbound_stream_override(bare) == bare
    assert xray_api._inbound_stream_override(json.dumps(bare)) == bare


def test_stream_override_garbage_returns_empty():
    assert xray_api._inbound_stream_override("") == {}
    assert xray_api._inbound_stream_override("   ") == {}
    assert xray_api._inbound_stream_override("}{not json") == {}
    assert xray_api._inbound_stream_override({"foo": 1}) == {}          # нет network/streamSettings
    assert xray_api._inbound_stream_override({"streamSettings": "x"}) == {}   # не dict
    assert xray_api._inbound_stream_override(None) == {}


# ─────────── merge_client_stream_override: вербатим + идентичность ───────────
def test_merge_ws_keeps_node_identity_applies_client_fields():
    base = {"network": "ws", "security": "tls",
            "tlsSettings": {"serverName": "nl.example"},
            "wsSettings": {"path": "/node", "headers": {"Host": "nl.example"}}}
    # владелец «случайно» поменял host/path/sni + задал fingerprint/alpn
    ov = {"network": "ws", "security": "tls",
          "tlsSettings": {"serverName": "EVIL", "fingerprint": "chrome", "alpn": ["h2"]},
          "wsSettings": {"path": "/EVIL", "headers": {"Host": "EVIL"}}}
    res = xray_json.merge_client_stream_override(base, ov)
    # клиентские поля владельца — применены
    assert res["tlsSettings"]["fingerprint"] == "chrome"
    assert res["tlsSettings"]["alpn"] == ["h2"]
    # идентичность ноды — НЕ затёрта
    assert res["tlsSettings"]["serverName"] == "nl.example"
    assert res["wsSettings"]["path"] == "/node"
    assert res["wsSettings"]["headers"]["Host"] == "nl.example"


def test_merge_grpc_identity_servicename_from_node():
    base = {"network": "grpc", "security": "tls",
            "tlsSettings": {"serverName": "lv.example", "alpn": ["h2"]},
            "grpcSettings": {"serviceName": "node-svc"}}
    ov = {"network": "grpc", "security": "tls",
          "tlsSettings": {"fingerprint": "chrome"},
          "grpcSettings": {"serviceName": "EVIL", "multiMode": True}}
    res = xray_json.merge_client_stream_override(base, ov)
    assert res["grpcSettings"]["serviceName"] == "node-svc"   # из ноды
    assert res["grpcSettings"]["multiMode"] is True           # клиентское — применено
    assert res["tlsSettings"]["serverName"] == "lv.example"   # из ноды
    assert res["tlsSettings"]["fingerprint"] == "chrome"


def test_merge_network_security_forced_from_node():
    base = {"network": "xhttp", "security": "tls",
            "tlsSettings": {"serverName": "h"}, "xhttpSettings": {"path": "/n", "host": "h"}}
    ov = {"network": "ws", "security": "none",   # владелец пытается сменить транспорт
          "xhttpSettings": {"path": "/x", "host": "x", "mode": "packet-up"}}
    res = xray_json.merge_client_stream_override(base, ov)
    assert res["network"] == "xhttp" and res["security"] == "tls"   # транспорт/sec из ноды
    assert res["xhttpSettings"]["path"] == "/n" and res["xhttpSettings"]["host"] == "h"
    assert res["xhttpSettings"]["mode"] == "packet-up"              # клиентское — применено


def test_merge_hysteria_keeps_identity_applies_client():
    # hysteria: auth/serverName/обфускация — из ноды; udpIdleTimeout/fingerprint — из правки.
    base = {"network": "hysteria", "security": "tls",
            "tlsSettings": {"serverName": "nl.example", "fingerprint": "chrome"},
            "hysteriaSettings": {"auth": "NODEPASS", "version": 2, "udpIdleTimeout": 60},
            "finalmask": {"udp": [{"type": "salamander", "settings": {"password": "NODEOBFS"}}]}}
    ov = {"network": "hysteria", "security": "tls",
          "tlsSettings": {"serverName": "EVIL", "fingerprint": "firefox"},
          "hysteriaSettings": {"auth": "00000000-0000-0000-0000-000000000000",
                               "version": 2, "udpIdleTimeout": 120},
          "finalmask": {"udp": [{"type": "salamander", "settings": {"password": "EVILOBFS"}}]}}
    res = xray_json.merge_client_stream_override(base, ov)
    # идентичность ноды — НЕ затёрта (auth-плейсхолдер из превью не уходит клиенту)
    assert res["hysteriaSettings"]["auth"] == "NODEPASS"
    assert res["tlsSettings"]["serverName"] == "nl.example"
    assert res["finalmask"]["udp"][0]["settings"]["password"] == "NODEOBFS"
    # клиентские поля владельца — применены
    assert res["hysteriaSettings"]["udpIdleTimeout"] == 120
    assert res["tlsSettings"]["fingerprint"] == "firefox"


def test_uri_to_outbound_hysteria_applies_override():
    ov = {"network": "hysteria", "security": "tls",
          "hysteriaSettings": {"udpIdleTimeout": 150}}
    uri = "hysteria2://NODEPASS@nl.example:443?sni=nl.example&_sihastream=" + _b64(ov)
    ob = xray_json.uri_to_outbound(uri, tag="g")
    assert ob and ob["protocol"] == "hysteria"
    assert ob["settings"]["address"] == "nl.example"                            # нода
    assert ob["streamSettings"]["hysteriaSettings"]["auth"] == "NODEPASS"       # нода (из ссылки)
    assert ob["streamSettings"]["hysteriaSettings"]["udpIdleTimeout"] == 150    # правка применена
    # без правки — дефолт SUB_HYSTERIA_UDP_IDLE_TIMEOUT (120)
    ob2 = xray_json.uri_to_outbound("hysteria2://NODEPASS@nl.example:443?sni=nl.example", tag="g")
    assert ob2["streamSettings"]["hysteriaSettings"]["udpIdleTimeout"] == 120


def test_merge_empty_override_is_base_copy():
    base = {"network": "ws", "security": "tls", "wsSettings": {"path": "/p"}}
    res = xray_json.merge_client_stream_override(base, {})
    assert res == base and res is not base


# ─────────── wire _stream_settings: нет правки → keepalive; правка → вербатим ───────────
def test_stream_settings_xhttp_keepalive_without_override():
    qs = {"type": ["xhttp"], "security": ["tls"], "path": ["/api/x"], "host": ["h"], "sni": ["h"]}
    ss = xray_json._stream_settings(dict(qs), "h")
    # keepalive-блок xhttp на месте (packet-up + xmux) — прежняя выдача
    assert ss["xhttpSettings"]["mode"] == "packet-up"
    assert ss["xhttpSettings"]["extra"]["xmux"]["hKeepAlivePeriod"] == 30
    assert ss["xhttpSettings"]["path"] == "/api/x"


def test_stream_settings_applies_override_verbatim_and_no_leak():
    base_qs = {"type": ["ws"], "security": ["tls"], "path": ["/p"], "host": ["H"], "sni": ["h"]}
    ov = {"network": "ws", "security": "tls",
          "tlsSettings": {"serverName": "EVIL", "fingerprint": "firefox"},
          "wsSettings": {"path": "/EVIL"}}
    qs = dict(base_qs)
    qs["_sihastream"] = [_b64(ov)]
    ss = xray_json._stream_settings(qs, "h")
    assert ss["tlsSettings"]["fingerprint"] == "firefox"      # правка применена
    assert ss["tlsSettings"]["serverName"] == "h"             # идентичность ноды (sni)
    assert ss["wsSettings"]["path"] == "/p"                   # путь ноды
    assert "_sihastream" not in json.dumps(ss)                # не протекает в конфиг


# ─── SUB_JSON_XHTTP_FROM_LINK: JSON берёт xhttp `extra` из ноды (панельной ссылки) ───
_NODE_EXTRA = {"mode": "packet-up", "scMaxEachPostBytes": "65536",
               "xPaddingBytes": "100-1000",
               "xmux": {"maxConnections": "2", "cMaxReuseTimes": 0}}


def _xhttp_qs(**extra_q):
    qs = {"type": ["xhttp"], "security": ["tls"], "path": ["/api/sync/state"],
          "host": ["h"], "sni": ["h"]}
    qs.update({k: [v] for k, v in extra_q.items()})
    return qs


def test_stream_settings_xhttp_from_link_uses_node_extra(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_FROM_LINK", True)
    qs = _xhttp_qs(mode="packet-up", extra=json.dumps(_NODE_EXTRA, separators=(",", ":")))
    ss = xray_json._stream_settings(dict(qs), "h")
    xs = ss["xhttpSettings"]
    # extra из ссылки (ноды), НЕ скелет: maxConnections "2" (скелет держит "4")
    assert xs["extra"] == _NODE_EXTRA
    assert xs["extra"]["xmux"]["maxConnections"] == "2"
    assert xs["extra"]["scMaxEachPostBytes"] == "65536"       # тип сохранён (строка)
    assert xs["mode"] == "packet-up"
    assert xs["path"] == "/api/sync/state"                    # идентичность ноды


def test_stream_settings_xhttp_from_link_off_keeps_skeleton(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_FROM_LINK", False)
    qs = _xhttp_qs(extra=json.dumps(_NODE_EXTRA))
    ss = xray_json._stream_settings(dict(qs), "h")
    # флаг OFF → скелет (maxConnections "4"), ссылку НЕ читаем → паритет
    assert ss["xhttpSettings"]["extra"]["xmux"]["maxConnections"] == "4"


def test_stream_settings_xhttp_from_link_no_extra_falls_back(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_FROM_LINK", True)
    qs = _xhttp_qs()                                          # нет extra в ссылке
    ss = xray_json._stream_settings(dict(qs), "h")
    assert ss["xhttpSettings"]["extra"]["xmux"]["maxConnections"] == "4"   # фолбэк на скелет


def test_stream_settings_xhttp_from_link_override_still_wins(monkeypatch):
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_KEEPALIVE", True)
    monkeypatch.setattr(xray_json.config, "SUB_JSON_XHTTP_FROM_LINK", True)
    ov = {"network": "xhttp", "security": "tls",
          "xhttpSettings": {"mode": "stream-up", "extra": {"xmux": {"maxConnections": "8"}}}}
    qs = _xhttp_qs(extra=json.dumps(_NODE_EXTRA), _sihastream=_b64(ov))
    ss = xray_json._stream_settings(dict(qs), "h")
    # правка владельца (_sihastream) поверх node-extra → её xhttpSettings вербатим
    assert ss["xhttpSettings"]["extra"]["xmux"]["maxConnections"] == "8"
    assert ss["xhttpSettings"]["path"] == "/api/sync/state"   # идентичность ноды сохранена


# ─────────── render_inbound_client_outbound (админ-показ конфигурации) ───────────
def _ws_inbound():
    return {"id": 10, "port": 443, "remark": "🇳🇱 NL WS", "protocol": "vless",
            "streamSettings": {"network": "ws", "security": "tls",
                               "tlsSettings": {"serverName": "nl.example"},
                               "wsSettings": {"path": "/api/render/stream",
                                              "headers": {"Host": "nl.example"}}}}


def test_render_outbound_default_populated():
    server = {"id": 1, "host": "1.2.3.4", "client_host": "nl.example"}
    ob = xray_api.render_inbound_client_outbound(server, _ws_inbound(), {}, with_override=False)
    assert ob and ob["protocol"] == "vless"
    assert ob["streamSettings"]["network"] == "ws"
    assert ob["streamSettings"]["wsSettings"]["path"] == "/api/render/stream"
    # секрет не раскрыт — плейсхолдер
    assert ob["settings"]["vnext"][0]["users"][0]["id"] == xray_api._PREVIEW_SECRET_LABEL


def test_render_outbound_with_override_applied_identity_kept():
    server = {"id": 1, "host": "1.2.3.4", "client_host": "nl.example"}
    overrides = {(1, 10): {"client_stream_json": json.dumps({
        "network": "ws", "security": "tls",
        "tlsSettings": {"fingerprint": "firefox"}, "wsSettings": {}})}}
    ob = xray_api.render_inbound_client_outbound(server, _ws_inbound(), overrides, with_override=True)
    ss = ob["streamSettings"]
    assert ss["tlsSettings"]["fingerprint"] == "firefox"          # правка видна
    assert ss["tlsSettings"]["serverName"] == "nl.example"        # идентичность ноды
    assert ss["wsSettings"]["path"] == "/api/render/stream"       # путь ноды


def test_render_outbound_unsupported_protocol_is_none():
    server = {"id": 1, "host": "1.2.3.4", "client_host": "h"}
    inbound = {"id": 11, "port": 10808, "remark": "socks", "protocol": "socks",
               "streamSettings": {"network": "tcp"}}
    assert xray_api.render_inbound_client_outbound(server, inbound, {}) is None


# ─────────── client_stream_url_patch: правка инбаунда → query PLAIN-ссылки ───────────
# Эталон — реальная панельная ссылка US xHTTP (owner): extra ВЕРБАТИМ, типы значащие.
_REF_XHTTP_EXTRA = {
    "mode": "packet-up",
    "scMaxEachPostBytes": "65536",          # строка — значащая (НЕ число)
    "uplinkHTTPMethod": "GET",
    "xPaddingBytes": "100-1000",
    "xmux": {
        "cMaxReuseTimes": 0,                # 0 — значащий int
        "hKeepAlivePeriod": 30,
        "hMaxRequestTimes": "600-900",
        "hMaxReusableSecs": "1800-3000",
        "maxConcurrency": "",               # "" — значащая пустая строка
        "maxConnections": "2",
    },
}


def test_url_patch_xhttp_extra_verbatim_types_preserved():
    ov = {"network": "xhttp", "security": "tls",
          "tlsSettings": {"fingerprint": "randomized"},
          "xhttpSettings": {"path": "/api/sync/state", "host": "api-usa.appaz.xyz",
                            "mode": "packet-up", "extra": _REF_XHTTP_EXTRA}}
    patch = xray_json.client_stream_url_patch("xhttp", "tls", ov)
    assert patch["mode"] == "packet-up"
    assert patch["fp"] == "randomized"
    # extra — JSON ВЕРБАТИМ, типы сохранены (строки в кавычках, 0 — int, "" — пустая строка)
    assert json.loads(patch["extra"]) == _REF_XHTTP_EXTRA
    assert '"scMaxEachPostBytes":"65536"' in patch["extra"]   # осталась строкой
    assert '"cMaxReuseTimes":0' in patch["extra"]             # остался числом
    assert '"maxConcurrency":""' in patch["extra"]            # осталась пустой строкой
    # host/path/sni (идентичность ноды) — НЕ в патче (берутся из панельной ссылки)
    assert "host" not in patch and "path" not in patch and "sni" not in patch


def test_url_patch_tls_fingerprint_and_alpn():
    ov = {"network": "ws", "security": "tls",
          "tlsSettings": {"serverName": "EVIL", "fingerprint": "firefox", "alpn": ["h2", "http/1.1"]}}
    patch = xray_json.client_stream_url_patch("ws", "tls", ov)
    assert patch == {"fp": "firefox", "alpn": "h2,http/1.1"}   # serverName (нода) НЕ эмитим


def test_url_patch_reality_fp_and_spx():
    ov = {"network": "tcp", "security": "reality",
          "realitySettings": {"fingerprint": "chrome", "spiderX": "/x", "publicKey": "PK"}}
    patch = xray_json.client_stream_url_patch("tcp", "reality", ov)
    assert patch == {"fp": "chrome", "spx": "/x"}             # publicKey (нода) НЕ эмитим


def test_url_patch_empty_override_is_empty():
    assert xray_json.client_stream_url_patch("xhttp", "tls", {}) == {}
    assert xray_json.client_stream_url_patch("xhttp", "tls", None) == {}


def test_url_patch_xhttp_without_extra_omits_extra():
    # Правка поменяла только mode — панельное `extra` должно сохраниться (его не эмитим).
    ov = {"network": "xhttp", "security": "tls", "xhttpSettings": {"mode": "stream-up"}}
    patch = xray_json.client_stream_url_patch("xhttp", "tls", ov)
    assert patch == {"mode": "stream-up"}
    assert "extra" not in patch


def test_url_patch_wrong_transport_object_ignored():
    # network=xhttp, но правка несёт только ws-поля → ничего xhttp-специфичного не эмитим.
    ov = {"network": "ws", "security": "none", "wsSettings": {"path": "/x"}}
    assert xray_json.client_stream_url_patch("xhttp", "none", ov) == {}


# ─── БОЕВОЙ путь: _apply_override_to_urls применяет правку к PLAIN vless-ссылке ───
# (тестируемый путь = боевой: тот же, что /sub refresh в get_client_links_from_all_servers)
_REF_US_XHTTP = (
    "vless://a538d477-a1e1-4faa-9a87-97d1b511ac17@api-usa.appaz.xyz:443?"
    "encryption=none&extra=%7B%22mode%22%3A%22packet-up%22%2C%22scMaxEachPostBytes%22"
    "%3A%2265536%22%2C%22uplinkHTTPMethod%22%3A%22GET%22%2C%22xPaddingBytes%22%3A%22"
    "100-1000%22%2C%22xmux%22%3A%7B%22maxConnections%22%3A%222%22%7D%7D&fp=randomized"
    "&host=api-usa.appaz.xyz&mode=packet-up&path=%2Fapi%2Fsync%2Fstate&security=tls"
    "&sni=api-usa.appaz.xyz&type=xhttp&x_padding_bytes=100-1000#US")


def _us_server_inbound_index():
    server = {"id": 2, "host": "api-usa.appaz.xyz", "client_host": "api-usa.appaz.xyz"}
    inbound = {"id": 4, "port": 443, "protocol": "vless", "remark": "US xHTTP",
               "streamSettings": json.dumps({"network": "xhttp", "security": "none",
                   "xhttpSettings": {"path": "/api/sync/state", "host": "api-usa.appaz.xyz"}})}
    return server, xray_api._index_inbounds([inbound])


def _query_of(url: str) -> dict:
    import urllib.parse as _u
    return dict(_u.parse_qsl(_u.urlparse(url).query, keep_blank_values=True))


def test_plain_overlay_no_override_unchanged():
    server, by_key = _us_server_inbound_index()
    # Нет правки → plain-ссылка байт-в-байт прежняя, даже при plain_client_stream=True.
    assert xray_api._apply_override_to_urls(
        _REF_US_XHTTP, server, by_key, {}, plain_client_stream=True) == [_REF_US_XHTTP]


def test_plain_overlay_applies_edit_keeps_identity_flag_gated():
    server, by_key = _us_server_inbound_index()
    # Owner в админке поменял uplinkHTTPMethod GET→POST (внутри extra) + fp → chrome.
    ov_ss = {"network": "xhttp", "security": "tls",
             "tlsSettings": {"fingerprint": "chrome"},
             "xhttpSettings": {"path": "/api/sync/state", "host": "api-usa.appaz.xyz",
                 "mode": "packet-up",
                 "extra": {"mode": "packet-up", "scMaxEachPostBytes": "65536",
                           "uplinkHTTPMethod": "POST", "xPaddingBytes": "100-1000",
                           "xmux": {"maxConnections": "2"}}}}
    omap = {(2, 4): {"client_stream_json": json.dumps(ov_ss)}}

    # Флаг OFF → ссылка не меняется (паритет с прежним поведением).
    assert xray_api._apply_override_to_urls(
        _REF_US_XHTTP, server, by_key, omap, plain_client_stream=False) == [_REF_US_XHTTP]

    # Флаг ON → правка применена, идентичность ноды сохранена.
    out = xray_api._apply_override_to_urls(
        _REF_US_XHTTP, server, by_key, omap, plain_client_stream=True)
    assert len(out) == 1
    q = _query_of(out[0])
    assert q["fp"] == "chrome"                          # клиентское поле владельца
    extra = json.loads(q["extra"])
    assert extra["uplinkHTTPMethod"] == "POST"          # правка внутри extra применена
    assert extra["scMaxEachPostBytes"] == "65536"       # тип сохранён (строка)
    # идентичность ноды — из панельной ссылки, НЕ тронута
    assert q["host"] == "api-usa.appaz.xyz" and q["path"] == "/api/sync/state"
    assert q["sni"] == "api-usa.appaz.xyz" and q["type"] == "xhttp" and q["security"] == "tls"


# ─────────── _override_transport_matches (привязка правки к типу транспорта) ───────────
def _inb(network, security="tls"):
    return {"streamSettings": {"network": network, "security": security}}


def test_override_matches_same_transport():
    ov = {"network": "xhttp", "security": "none"}
    assert xray_api._override_transport_matches(ov, _inb("xhttp", "none")) is True


def test_override_skips_different_network():
    # правка для xhttp НЕ налезает на hysteria (сменили ноду в карточке)
    ov = {"network": "xhttp", "security": "none"}
    assert xray_api._override_transport_matches(ov, _inb("hysteria", "tls")) is False


def test_override_same_network_diff_security_still_applies():
    # ШТАТНОЕ расхождение security (xHTTP/WS за nginx: нода=none, клиент=tls) — по security
    # НЕ режем, важен только network. Совпал network → применяем.
    ov = {"network": "xhttp", "security": "tls"}
    assert xray_api._override_transport_matches(ov, _inb("xhttp", "none")) is True


def test_override_blank_live_streamsettings_applies():
    # живой инбаунд без распарсенного streamSettings → не режем (как раньше)
    ov = {"network": "ws", "security": "tls"}
    assert xray_api._override_transport_matches(ov, {}) is True


def test_override_legacy_no_network_applies():
    # легаси-правка без network → применяем как раньше (обратная совместимость)
    assert xray_api._override_transport_matches({"security": "tls"}, _inb("ws")) is True


def test_override_streamsettings_as_json_string():
    # streamSettings пришёл JSON-строкой (старый формат панели) — тоже парсим
    ov = {"network": "grpc", "security": "none"}
    inb = {"streamSettings": json.dumps({"network": "grpc", "security": "none"})}
    assert xray_api._override_transport_matches(ov, inb) is True
    inb2 = {"streamSettings": json.dumps({"network": "ws", "security": "tls"})}
    assert xray_api._override_transport_matches(ov, inb2) is False
