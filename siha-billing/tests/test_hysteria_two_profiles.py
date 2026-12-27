"""Hysteria2 с port hopping → ДВА профиля в подписке.

Провод режет высокие UDP-порты (нужен прямой :443), мобила режет UDP-443
(нужен хоппинг). Один статичный конфиг не покрывает оба, поэтому для
Hysteria2-инбаунда с настроенным `port_hop` подписка отдаёт две ссылки:
  • «(443)»  — без `fm.udpHop` (прямой порт, для проводного);
  • «(hop)»  — c `fm.quicParams.udpHop` (хоппинг, для мобильного).

obfs (salamander) остаётся в query-параметрах у обоих. Не-Hysteria и
Hysteria без hopping НЕ раздваиваются.
"""
from __future__ import annotations

import urllib.parse as u

from panel import xray_api as x

_SERVER = {"id": 1, "name": "NL", "host": "stream.nl.appaz.xyz",
           "client_host": "stream.nl.appaz.xyz"}
_HY_INBOUND = {
    "id": 5, "port": 443, "protocol": "hysteria", "remark": "NL-2 HYSTERIA",
    "streamSettings": '{"network":"hysteria","security":"tls",'
                      '"hysteriaSettings":{"version":2}}',
    "settings": '{"clients":[]}',
}
_HY_URL = ("hysteria2://pass123@1.2.3.4:443/?sni=nl.appaz.xyz&alpn=h3"
           "&obfs=salamander&obfs-password=pwd123#NL-2%20HYSTERIA")


def _q(url: str) -> dict:
    return dict(u.parse_qsl(u.urlparse(url).query, keep_blank_values=True))


def _frag(url: str) -> str:
    return u.unquote(u.urlparse(url).fragment)


def test_hysteria_with_hopping_yields_two_profiles():
    by_key = x._index_inbounds([_HY_INBOUND])
    ovmap = {(1, 5): {"host": "stream.nl.appaz.xyz",
                      "port_hop": {"ports": "20000-30000", "interval": "30"}}}
    out = x._apply_override_to_urls(_HY_URL, _SERVER, by_key, ovmap)

    assert len(out) == 2, out
    direct, hop = out

    # Оба — на реальный хост:443, оба несут obfs.
    for link in (direct, hop):
        p = u.urlparse(link)
        assert p.hostname == "stream.nl.appaz.xyz" and p.port == 443
        assert _q(link).get("obfs") == "salamander"

    # Прямой — без udpHop; хоппинг — с udpHop.
    assert "udpHop" not in (_q(direct).get("fm") or "")
    assert "udpHop" in _q(hop).get("fm", "")

    # Ярлыки различимы.
    assert _frag(direct).endswith("(443)")
    assert _frag(hop).endswith("(hop)")


def test_hysteria_without_hopping_single_link():
    by_key = x._index_inbounds([_HY_INBOUND])
    ovmap = {(1, 5): {"host": "stream.nl.appaz.xyz"}}   # без port_hop
    out = x._apply_override_to_urls(_HY_URL, _SERVER, by_key, ovmap)
    assert len(out) == 1
    assert "fm=" not in out[0] or "udpHop" not in _q(out[0]).get("fm", "")
    assert _frag(out[0]) == "NL-2 HYSTERIA"       # ярлык не тронут


def test_non_hysteria_not_split_even_with_port_hop():
    vinb = {
        "id": 2, "port": 443, "protocol": "vless", "remark": "WS",
        "streamSettings": '{"network":"ws","security":"tls",'
                          '"wsSettings":{"path":"/api/render/stream"}}',
        "settings": '{"clients":[]}',
    }
    by_key = x._index_inbounds([vinb])
    ovmap = {(1, 2): {"host": "nl.appaz.xyz",
                      "port_hop": {"ports": "20000-30000"}}}
    out = x._apply_override_to_urls(
        "vless://uuid@1.2.3.4:443?type=ws&security=tls#WS", _SERVER, by_key, ovmap)
    assert len(out) == 1


def test_legacy_build_links_splits_hysteria():
    ov = {"port_hop": {"ports": "20000-30000", "interval": "30"}}
    overrides = {(1, 5): {"host": "stream.nl.appaz.xyz", **ov}}
    links = x._build_links("uuid-1", "6727982_6564", _SERVER,
                           [_HY_INBOUND], overrides)
    hy = [lk for lk in links if lk.startswith("hysteria2://")]
    assert len(hy) == 2
    assert any(_frag(lk).endswith("(443)") for lk in hy)
    assert any(_frag(lk).endswith("(hop)") for lk in hy)
