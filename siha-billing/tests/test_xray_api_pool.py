"""Пулы v2 — соло-провижн: классификатор инбаунда + фильтр по conn_type.
conftest выставляет тестовые секреты → panel.xray_api импортируется."""
from __future__ import annotations

from panel import xray_api as x


def _inb(iid, proto, network=None, security=None, remark=""):
    ss = {}
    if network is not None:
        ss["network"] = network
    if security is not None:
        ss["security"] = security
    import json
    return {"id": iid, "protocol": proto, "remark": remark,
            "streamSettings": json.dumps(ss)}


def test_conn_type_of_inbound():
    assert x._conn_type_of_inbound(_inb(1, "vless", "ws", "tls")) == "vless-ws"
    assert x._conn_type_of_inbound(_inb(2, "vless", "grpc", "tls")) == "vless-grpc"
    assert x._conn_type_of_inbound(_inb(3, "vless", "tcp", "reality")) == "vless-reality"
    assert x._conn_type_of_inbound(_inb(4, "vless", "xhttp", "tls")) == "vless-xhttp"
    assert x._conn_type_of_inbound(_inb(5, "hysteria2", None, None)) == "hysteria"
    assert x._conn_type_of_inbound(_inb(6, "vless", "tcp", "tls")) == "vless-tcp"


def test_inbound_is_pool_marked():
    assert x._inbound_is_pool_marked(_inb(1, "vless", "xhttp", "tls", "Gemini | pool"))
    assert not x._inbound_is_pool_marked(_inb(2, "vless", "ws", "tls", "Нидерланды"))


def test_filter_eligible_by_conn_prefers_pool_marked():
    ws_normal = _inb(1, "vless", "ws", "tls", "NL WS")
    ws_pool = _inb(2, "vless", "ws", "tls", "Gemini | pool")
    hy = _inb(3, "hysteria2", None, None, "NL HY")
    elig = [ws_normal, ws_pool, hy]
    # тип ws + есть pool-меченый → берём ТОЛЬКО его (соло-провижн одного подключения)
    out = x._filter_eligible_by_conn(elig, {"vless-ws"})
    assert out == [ws_pool]
    # тип hysteria без pool-метки → берём совпавший обычный
    assert x._filter_eligible_by_conn(elig, {"hysteria"}) == [hy]
    # нет совпадений → пусто (пул не отдаётся)
    assert x._filter_eligible_by_conn(elig, {"vless-reality"}) == []
    # пустой набор типов → без фильтра (все)
    assert x._filter_eligible_by_conn(elig, set()) == elig
