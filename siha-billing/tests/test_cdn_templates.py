"""CDN-шаблоны обхода (пара-блоб): чистый парс + резолв client_stream."""
from stores import cdn_templates as ct


def test_parse_templates_ok_and_junk():
    raw = '{"a": {"client_stream": {"network": "xhttp"}}, "b": {"note": "x"}}'
    out = ct.parse_templates(raw)
    assert set(out) == {"a", "b"}
    # мусор/пусто → {}
    assert ct.parse_templates("") == {}
    assert ct.parse_templates("не json") == {}
    assert ct.parse_templates("[1,2,3]") == {}     # массив, не объект
    assert ct.parse_templates(None) == {}
    # значения-не-объекты отбрасываются, пустые имена — тоже
    assert ct.parse_templates('{"a": 5, "": {"x": 1}, "ok": {}}') == {"ok": {}}
    # принимает уже распарсенный dict
    assert ct.parse_templates({"n": {"client_stream": {}}}) == {"n": {"client_stream": {}}}


def test_client_stream_resolve():
    tpls = {"yandex": {"client_stream": {"network": "xhttp", "security": "tls",
                                         "xhttpSettings": {"mode": "packet-up"}}},
            "empty": {"note": "no client"},
            "blank": {"client_stream": {}}}
    cs = ct.client_stream(tpls, "yandex")
    assert cs and cs["xhttpSettings"]["mode"] == "packet-up"
    # нет шаблона / нет client_stream / пустой / пустое имя → None
    assert ct.client_stream(tpls, "empty") is None
    assert ct.client_stream(tpls, "blank") is None
    assert ct.client_stream(tpls, "нет-такого") is None
    assert ct.client_stream(tpls, "") is None
    assert ct.client_stream(tpls, None) is None
    assert ct.client_stream({}, "yandex") is None


def test_node_stream_resolve():
    tpls = {"yandex": {"client_stream": {"network": "xhttp"},
                       "node_stream": {"network": "xhttp",
                                       "xhttpSettings": {"mode": "packet-up",
                                                         "path": "/etalon"}}},
            "client-only": {"client_stream": {"network": "xhttp"}},
            "blank-node": {"node_stream": {}}}
    ns = ct.node_stream(tpls, "yandex")
    assert ns and ns["xhttpSettings"]["mode"] == "packet-up"
    # нет node_stream / пустой / нет шаблона / пустое имя → None (синкать нечего)
    assert ct.node_stream(tpls, "client-only") is None
    assert ct.node_stream(tpls, "blank-node") is None
    assert ct.node_stream(tpls, "нет-такого") is None
    assert ct.node_stream(tpls, "") is None
    assert ct.node_stream(tpls, None) is None
    assert ct.node_stream({}, "yandex") is None
    # client_stream и node_stream — независимые части одной записи
    assert ct.client_stream(tpls, "client-only") is not None
    assert ct.node_stream(tpls, "client-only") is None
