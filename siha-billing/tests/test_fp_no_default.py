"""fp НЕ навязывается по умолчанию: нет fingerprint на ноде/мастере → нет fp у клиента.

Раньше билдеры подставляли `fp=chrome` (и reality/tls/hysteria/xhttp в JSON), даже когда
нода настроена без fingerprint. Теперь fp едет ТОЛЬКО если он реально задан в инбаунде/ссылке.
Покрываем ОБА слоя: plain-ссылки (`xray_api.build_*_link`) и JSON-outbound
(`xray_json.uri_to_outbound` → `_stream_settings`). alpn и так условный (ставится только если
задан); функциональный grpc-h2 НЕ трогаем (он не fingerprint). тест=бой."""
import json
import urllib.parse

from panel import xray_api, xray_json


def _q(link: str) -> dict:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(link).query, keep_blank_values=True))


# ═════════════ plain-ссылки (xray_api) ═════════════
def test_vless_tls_no_fingerprint_no_fp_param():
    inb = {"remark": "NL", "streamSettings": json.dumps(
        {"network": "ws", "security": "tls",
         "tlsSettings": {"serverName": "ex.com"}, "wsSettings": {"path": "/"}})}
    q = _q(xray_api.build_vless_link("u", "", "h", 443, inb))
    assert "fp" not in q and q["security"] == "tls"


def test_vless_tls_keeps_node_fingerprint():
    inb = {"remark": "NL", "streamSettings": json.dumps(
        {"network": "ws", "security": "tls",
         "tlsSettings": {"serverName": "ex.com", "fingerprint": "firefox"}})}
    assert _q(xray_api.build_vless_link("u", "", "h", 443, inb))["fp"] == "firefox"


def test_vless_reality_no_fingerprint_no_fp_param():
    inb = {"remark": "R", "streamSettings": json.dumps(
        {"network": "tcp", "security": "reality",
         "realitySettings": {"serverNames": ["a.com"], "shortIds": ["ab"],
                             "settings": {"publicKey": "PK"}}})}  # нет fingerprint
    q = _q(xray_api.build_vless_link("u", "", "h", 8443, inb))
    assert "fp" not in q and q["pbk"] == "PK"


def test_trojan_tls_no_fingerprint_no_fp_param():
    inb = {"remark": "T", "streamSettings": json.dumps(
        {"network": "ws", "security": "tls", "tlsSettings": {"serverName": "ex.com"}})}
    assert "fp" not in _q(xray_api.build_trojan_link("pw", "", "h", 443, inb))


def test_hysteria2_link_has_no_fp():
    inb = {"remark": "HY", "streamSettings": json.dumps(
        {"network": "hysteria", "security": "tls",
         "tlsSettings": {"serverName": "ex.com"}, "hysteriaSettings": {}})}
    assert "fp" not in _q(xray_api.build_hysteria2_link("pw", "", "h", 443, inb))


# ═════════════ JSON-outbound (xray_json.uri_to_outbound) ═════════════
def test_json_vless_tls_no_fp_in_link_no_fingerprint():
    uri = "vless://u@h:443?type=ws&security=tls&sni=ex.com&path=%2F#x"
    ss = xray_json.uri_to_outbound(uri, "t")["streamSettings"]
    assert "fingerprint" not in ss["tlsSettings"]


def test_json_vless_xhttp_tls_no_fp_no_fingerprint():
    uri = "vless://u@h:443?type=xhttp&security=tls&sni=ex.com&path=%2Fp&host=ex.com#x"
    ss = xray_json.uri_to_outbound(uri, "t")["streamSettings"]
    assert "fingerprint" not in ss["tlsSettings"]


def test_json_reality_no_fp_no_fingerprint_but_with_fp_keeps():
    base = "vless://u@h:8443?type=tcp&security=reality&pbk=PK&sni=a.com&sid=ab"
    ss0 = xray_json.uri_to_outbound(base + "#x", "t")["streamSettings"]
    assert "fingerprint" not in ss0["realitySettings"]
    ss1 = xray_json.uri_to_outbound(base + "&fp=safari#x", "t")["streamSettings"]
    assert ss1["realitySettings"]["fingerprint"] == "safari"


def test_json_hysteria_no_fp_no_fingerprint():
    ss = xray_json.uri_to_outbound("hysteria2://p@h:443/?sni=ex.com&insecure=1#x",
                                   "t")["streamSettings"]
    assert "fingerprint" not in ss["tlsSettings"]


def test_json_grpc_h2_still_added_without_fingerprint():
    # grpc h2 — функциональный (не fingerprint): остаётся, но fp НЕ добавляем.
    uri = "vless://u@h:443?type=grpc&security=tls&sni=ex.com&serviceName=s#x"
    ss = xray_json.uri_to_outbound(uri, "t")["streamSettings"]
    assert ss["tlsSettings"]["alpn"] == ["h2"]
    assert "fingerprint" not in ss["tlsSettings"]
