"""Phase 5 — тесты CDN-обхода в JSON-подписке (panel/xray_json.py).

Проверяем: (1) build_cdn_outbound даёт корректный xhttp+padding+uplinkHTTPMethod
outbound; (2) build_profile с cdn_reserve ставит его ТОЛЬКО в fallbackTag и вне
observatory/selector; (3) build_standalone_cdn_profile (СВОБОДА) — без
observatory/balancer; (4) build_subscription порядок: обычные → АВТО → СВОБОДА;
(5) ПАРИТЕТ: без cdn_ctx/cdn_reserve вывод не меняется.
"""
from core import config
from panel import xray_json

_UUID = "11111111-1111-1111-1111-111111111111"
_URI_REALITY = (
    f"vless://{_UUID}@1.2.3.4:443?type=tcp&security=reality&pbk=abc&sni=a.com&sid=00"
)
_URI_WS = f"vless://{_UUID}@1.2.3.4:8443?type=ws&security=tls&sni=b.com&path=%2Fws"


def _balancer(prof):
    return prof["routing"]["balancers"][0]


# ── build_cdn_outbound ──────────────────────────────────────────────────────
def test_cdn_outbound_shape():
    ob = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")
    assert ob["tag"] == "t"
    assert ob["protocol"] == "vless"
    assert ob["settings"]["vnext"][0]["address"] == "cdn.siha.one"
    ss = ob["streamSettings"]
    assert ss["network"] == "xhttp"
    assert ss["security"] == "tls"
    x = ss["xhttpSettings"]
    assert x["mode"] == "packet-up"
    assert x["uplinkHTTPMethod"] == config.SUB_CDN_UPLINK_METHOD
    assert x["xPaddingKey"] == config.SUB_CDN_PADDING_KEY
    assert x["xPaddingPlacement"] == "queryInHeader"
    assert x["scMaxEachPostBytes"] == config.SUB_CDN_SC_MAX_EACH_POST_BYTES
    assert x["scMinPostsIntervalMs"] == config.SUB_CDN_SC_MIN_POSTS_INTERVAL_MS


def test_cdn_outbound_per_front_uplink_override():
    ob = xray_json.build_cdn_outbound(_UUID, "cdn2.siha.one", tag="t",
                                      uplink_method="GET", path="/x")
    x = ob["streamSettings"]["xhttpSettings"]
    assert x["uplinkHTTPMethod"] == "GET"
    assert x["path"] == "/x"


def test_cdn_outbound_uplink_post_tspu_bypass():
    # ТСПУ глушит OPTIONS-аплоад на LTE → фронт (напр. Selectel) переключаем на POST.
    # POST приходит тремя маршрутами карточки фронта — все три дают uplinkHTTPMethod=POST:
    #   (1) колонка cdn_fronts.uplink_method, (2) params.uplink_method (snake),
    #   (3) params.uplinkHTTPMethod (прямой camelCase-оверрайд — общий с plain-путём).
    col = xray_json.build_cdn_outbound(_UUID, "edge-sel.siha.lat", tag="t",
                                       uplink_method="POST")
    assert col["streamSettings"]["xhttpSettings"]["uplinkHTTPMethod"] == "POST"
    snake = xray_json.build_cdn_outbound(_UUID, "edge-sel.siha.lat", tag="t",
                                         params={"uplink_method": "POST"})
    assert snake["streamSettings"]["xhttpSettings"]["uplinkHTTPMethod"] == "POST"
    camel = xray_json.build_cdn_outbound(_UUID, "edge-sel.siha.lat", tag="t",
                                         params={"uplinkHTTPMethod": "POST"})
    assert camel["streamSettings"]["xhttpSettings"]["uplinkHTTPMethod"] == "POST"


def test_cdn_outbound_client_side_params_alpn_sockopt():
    # Клиентские поля (совпадение с origin-инбаундом НЕ требуется) задаются в params:
    #   alpn → tlsSettings.alpn, sockopt → streamSettings.sockopt.
    ob = xray_json.build_cdn_outbound(
        _UUID, "edge-sel.siha.lat", tag="t",
        params={"alpn": ["h2", "http/1.1"],
                "sockopt": {"tcpKeepAliveInterval": 15, "tcpNoDelay": True}})
    ss = ob["streamSettings"]
    assert ss["tlsSettings"]["alpn"] == ["h2", "http/1.1"]
    assert ss["sockopt"] == {"tcpKeepAliveInterval": 15, "tcpNoDelay": True}
    # без params — ни alpn, ни sockopt (паритет со старым выводом)
    bare = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")
    assert "alpn" not in bare["streamSettings"]["tlsSettings"]
    assert "sockopt" not in bare["streamSettings"]


def test_cdn_outbound_fingerprint_global_opt_in(monkeypatch):
    # Фингерпринт задаётся ТОЛЬКО глобально (SUB_CDN_FINGERPRINT) — тогда в tlsSettings.
    monkeypatch.setattr(config, "SUB_CDN_FINGERPRINT", "chrome")
    tls = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="cdn-svoboda")[
        "streamSettings"]["tlsSettings"]
    assert tls["serverName"] == "cdn.siha.one"
    assert tls["fingerprint"] == "chrome"


def test_cdn_outbound_fingerprint_per_front_over_global(monkeypatch):
    # Пер-фронт fingerprint ВЕРНУЛИ (по запросу): params.fingerprint важнее
    # глобального SUB_CDN_FINGERPRINT. ⚠️ Значит и старый qq в params снова
    # применится — это осознанный ввод в UI (см. build_cdn_outbound).
    monkeypatch.setattr(config, "SUB_CDN_FINGERPRINT", "chrome")
    tls = xray_json.build_cdn_outbound(
        _UUID, "cdn.siha.one", tag="cdn-svoboda", params={"fingerprint": "firefox"})[
        "streamSettings"]["tlsSettings"]
    assert tls["fingerprint"] == "firefox"        # фронт перекрыл глобальный
    # без params.fingerprint → берётся глобальный
    tls2 = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")[
        "streamSettings"]["tlsSettings"]
    assert tls2["fingerprint"] == "chrome"
    # оба пусто → поля нет
    monkeypatch.setattr(config, "SUB_CDN_FINGERPRINT", "")
    tls3 = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")[
        "streamSettings"]["tlsSettings"]
    assert "fingerprint" not in tls3


def test_cdn_outbound_packet_up_placement_params():
    # placement/схема packet-up из params (нода их не задаёт → клиент решает).
    ob = xray_json.build_cdn_outbound(
        _UUID, "edge-sel.siha.lat", tag="t",
        params={"uplinkDataPlacement": "body", "sessionIDPlacement": "cookie",
                "seqPlacement": "cookie", "xPaddingPlacement": "query"})
    x = ob["streamSettings"]["xhttpSettings"]
    assert x["uplinkDataPlacement"] == "body"
    assert x["sessionIDPlacement"] == "cookie"
    assert x["seqPlacement"] == "cookie"
    assert x["xPaddingPlacement"] == "query"
    # без params — этих полей нет (паритет; нода/клиент на дефолтах)
    bare = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")[
        "streamSettings"]["xhttpSettings"]
    assert "uplinkDataPlacement" not in bare and "sessionIDPlacement" not in bare


def test_cdn_outbound_template_stream_verbatim():
    # CDN-шаблон: client_stream отдаётся ВЕРБАТИМ, подставляется только уникальное
    # (адрес/uuid + xhttpSettings.host + tlsSettings.serverName + path per-exit).
    tpl = {
        "network": "xhttp", "security": "tls",
        "tlsSettings": {"alpn": ["h2"], "fingerprint": "chrome", "serverName": "OLD"},
        "sockopt": {"tcpKeepAliveInterval": 15},
        "xhttpSettings": {"mode": "packet-up", "host": "OLD", "path": "/tpl-default",
                          "extra": {"uplinkHTTPMethod": "GET", "xPaddingKey": "q",
                                    "sessionKey": "media_sid", "seqPlacement": "query"}},
    }
    ob = xray_json.build_cdn_outbound(
        _UUID, "edge-sel.siha.lat", tag="cdn-svoboda", path="/exit-1",
        params={"uplink_method": "OPTIONS"},  # params ИГНОРИРУЮТСЯ при шаблоне
        template_stream=tpl)
    ss = ob["streamSettings"]
    x = ss["xhttpSettings"]
    # вербатим: extra/sockopt/alpn/fingerprint сохранены как в шаблоне
    assert x["extra"] == {"uplinkHTTPMethod": "GET", "xPaddingKey": "q",
                          "sessionKey": "media_sid", "seqPlacement": "query"}
    assert ss["sockopt"] == {"tcpKeepAliveInterval": 15}
    assert ss["tlsSettings"]["alpn"] == ["h2"] and ss["tlsSettings"]["fingerprint"] == "chrome"
    # уникальное подставлено per-exit: host/serverName = домен фронта, path = exit
    assert x["host"] == "edge-sel.siha.lat"
    assert ss["tlsSettings"]["serverName"] == "edge-sel.siha.lat"
    assert x["path"] == "/exit-1"
    assert ob["settings"]["vnext"][0]["address"] == "edge-sel.siha.lat"
    assert ob["settings"]["vnext"][0]["users"][0]["id"] == _UUID
    # params при шаблоне не влияют (метод остался GET из шаблона, не OPTIONS)
    assert x["extra"]["uplinkHTTPMethod"] == "GET"
    # исходный шаблон не мутирован (deepcopy)
    assert tpl["xhttpSettings"]["host"] == "OLD" and tpl["tlsSettings"]["serverName"] == "OLD"


def test_cdn_outbound_fingerprint_empty_omitted(monkeypatch):
    # Дефолт (пусто) → поля fingerprint нет — обход как работал годами.
    monkeypatch.setattr(config, "SUB_CDN_FINGERPRINT", "")
    tls = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")[
        "streamSettings"]["tlsSettings"]
    assert "fingerprint" not in tls


def test_cdn_outbound_keepalive_off_by_default(monkeypatch):
    # Дефолт: CDN-канал БЕЗ xmux (как эталонная инструкция обхода без mux).
    monkeypatch.setattr(config, "SUB_CDN_XHTTP_KEEPALIVE", False)
    x = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="t")[
        "streamSettings"]["xhttpSettings"]
    assert "extra" not in x and "scMaxConcurrentPosts" not in x


def test_cdn_outbound_keepalive_opt_in(monkeypatch):
    # Явно включённый SUB_CDN_XHTTP_KEEPALIVE добавляет extra.xmux, не трогая CDN sc*.
    monkeypatch.setattr(config, "SUB_CDN_XHTTP_KEEPALIVE", True)
    x = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="cdn-svoboda")[
        "streamSettings"]["xhttpSettings"]
    assert x["extra"]["xmux"]["hKeepAlivePeriod"] == 30
    assert x["scMaxConcurrentPosts"] == 10
    assert x["scMinPostsIntervalMs"] == config.SUB_CDN_SC_MIN_POSTS_INTERVAL_MS


# ── build_profile: паритет без резерва ──────────────────────────────────────
def test_profile_parity_without_reserve():
    prof = xray_json.build_profile("NL", [_URI_REALITY, _URI_WS], "generic",
                                   happ_routing={})
    bal = _balancer(prof)
    # fallbackTag = первый реальный тег, CDN нигде нет
    assert bal["fallbackTag"] == bal["selector"][0]
    assert all("cdn" not in o["tag"] for o in prof["outbounds"])
    assert prof["burstObservatory"]["pingConfig"]["interval"] == xray_json._OBS_PING["interval"]


# ── build_profile: АВТО-резерв ──────────────────────────────────────────────
def test_profile_with_cdn_reserve():
    cdn = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="cdn-reserve")
    prof = xray_json.build_profile("NL", [_URI_REALITY, _URI_WS], "generic",
                                   happ_routing={}, cdn_reserve=cdn)
    bal = _balancer(prof)
    # CDN — ТОЛЬКО fallbackTag, НЕ в observatory и НЕ в selector
    assert bal["fallbackTag"] == "cdn-reserve"
    assert "cdn-reserve" not in bal["selector"]
    assert "cdn-reserve" not in prof["burstObservatory"]["subjectSelector"]
    # но outbound присутствует
    tags = [o["tag"] for o in prof["outbounds"]]
    assert "cdn-reserve" in tags
    # пинг ускорен
    assert prof["burstObservatory"]["pingConfig"]["interval"] == config.SUB_CDN_OBSERVATORY_INTERVAL


# ── СВОБОДА ─────────────────────────────────────────────────────────────────
def test_standalone_svoboda_no_observatory():
    cdn = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="cdn-svoboda")
    prof = xray_json.build_standalone_cdn_profile("СВОБОДА", cdn, "generic",
                                                  happ_routing={})
    assert "burstObservatory" not in prof
    assert "balancers" not in prof["routing"]
    # финальное правило гонит tcp,udp прямо на CDN
    final = prof["routing"]["rules"][-1]
    assert final["outboundTag"] == "cdn-svoboda"
    assert final["network"] == "tcp,udp"
    # первый outbound — сам CDN
    assert prof["outbounds"][0]["tag"] == "cdn-svoboda"
    assert prof["remarks"] == "СВОБОДА"


def test_standalone_svoboda_incy_name_from_tag():
    # INCY берёт имя из tag первого outbound (нет remarks): должно быть
    # человекочитаемое имя, а не служебное "cdn-svoboda".
    cdn = xray_json.build_cdn_outbound(_UUID, "cdn.siha.one", tag="cdn-svoboda")
    prof = xray_json.build_standalone_cdn_profile("СВОБОДА", cdn, "incy",
                                                  happ_routing={})
    assert prof["outbounds"][0]["tag"] == "СВОБОДА"
    assert prof["routing"]["rules"][-1]["outboundTag"] == "СВОБОДА"
    assert "remarks" not in prof  # INCY имя из tag, не из remarks


# ── build_subscription: паритет ─────────────────────────────────────────────
def test_subscription_parity_without_cdn():
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY]),
              ({"display_name": "Латвия"}, [_URI_WS])]
    a = xray_json.build_subscription(groups, "generic", happ_routing={})
    b = xray_json.build_subscription(groups, "generic", happ_routing={}, cdn_ctx=None)
    assert a == b
    assert [p["remarks"] for p in a] == ["Нидерланды", "Латвия"]


# ── build_subscription: пер-пул overrides на «Обычном» пуле (server_overrides) ──
def test_subscription_server_pool_strategy_override():
    """server_overrides[id] с leastPing → classic observatory + strategy leastPing
    у ЭТОГО контейнера; сервер БЕЗ записи == байт-в-байт как без server_overrides
    (глобаль). Так прямые/вне-пула серверы (overrides None) берут глобальные настройки."""
    groups = [({"display_name": "США", "id": 1}, [_URI_REALITY, _URI_WS]),
              ({"display_name": "Латвия", "id": 2}, [_URI_WS, _URI_REALITY])]
    base = xray_json.build_subscription(groups, "generic", happ_routing={})
    out = xray_json.build_subscription(
        groups, "generic", happ_routing={},
        server_overrides={1: {"balancer_strategy": "leastPing"}})
    # США (пул, leastPing) → classic observatory + leastPing, отличается от базы
    assert _balancer(out[0])["strategy"]["type"] == "leastPing"
    assert "observatory" in out[0] and "burstObservatory" not in out[0]
    assert _balancer(out[0]) != _balancer(base[0])
    # Латвия (нет записи) == глобаль (как без server_overrides): leastLoad/burst
    assert out[1] == base[1]
    assert _balancer(out[1])["strategy"]["type"] == "leastLoad"


def test_subscription_server_pool_container_json(monkeypatch):
    """container_json пула применяется к контейнеру «Обычного» пула (при флаге
    SUB_CONTAINER_OVERRIDE_ENABLED); сервер без записи — не трогается (глобаль)."""
    monkeypatch.setattr(config, "SUB_CONTAINER_OVERRIDE_ENABLED", True)
    groups = [({"display_name": "США", "id": 1}, [_URI_REALITY, _URI_WS]),
              ({"display_name": "Латвия", "id": 2}, [_URI_WS, _URI_REALITY])]
    out = xray_json.build_subscription(
        groups, "generic", happ_routing={},
        server_overrides={1: {"container_json": '{"log":{"loglevel":"warning"}}'}})
    assert out[0]["log"]["loglevel"] == "warning"           # США: пер-пул скелет применён
    assert out[1].get("log", {}).get("loglevel") != "warning"  # Латвия: не тронут


# ── build_subscription: порядок обычные → АВТО → СВОБОДА ────────────────────
def test_subscription_order_with_reserve_and_svoboda():
    # 2 транспорта на сервер → обычные контейнеры сохраняют observatory/balancer
    # (одиночный outbound теперь идёт без балансировщика — см. test_xray_json).
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY, _URI_WS]),
              ({"display_name": "Латвия"}, [_URI_WS, _URI_REALITY])]
    ctx = {
        "uuid": _UUID, "front_domain": "cdn.siha.one",
        "built_in_reserve": True, "cdn_standalone": True,
        "auto_suffix": " (АВТО)", "svoboda_name": "СВОБОДА",
    }
    out = xray_json.build_subscription(groups, "generic", happ_routing={}, cdn_ctx=ctx)
    assert [p["remarks"] for p in out] == [
        "Нидерланды", "Латвия",
        "Нидерланды (АВТО)", "Латвия (АВТО)",
        "СВОБОДА",
    ]
    # у АВТО-контейнеров fallbackTag = CDN, у обычных — нет
    assert _balancer(out[0])["fallbackTag"] != "cdn-reserve"
    assert _balancer(out[2])["fallbackTag"] == "cdn-reserve"


def test_subscription_reserve_only_no_svoboda():
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY])]
    ctx = {"uuid": _UUID, "front_domain": "cdn.siha.one",
           "built_in_reserve": True, "cdn_standalone": False, "auto_suffix": " (АВТО)"}
    out = xray_json.build_subscription(groups, "generic", happ_routing={}, cdn_ctx=ctx)
    assert [p["remarks"] for p in out] == ["Нидерланды", "Нидерланды (АВТО)"]


def test_subscription_per_exit_path():
    """path_for(server) даёт per-exit путь → выходной IP не меняется при failover."""
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY]),
              ({"display_name": "Латвия", "id": 2}, [_URI_WS])]
    ctx = {"uuid": _UUID, "front_domain": "cdn.siha.one", "built_in_reserve": True,
           "auto_suffix": " (АВТО)",
           "path_for": lambda s: f"/exit-{s['id']}"}
    out = xray_json.build_subscription(groups, "generic", happ_routing={}, cdn_ctx=ctx)
    # порядок: [NL, LV, NL(АВТО), LV(АВТО)] — обычные, затем АВТО
    assert [p["remarks"] for p in out] == [
        "Нидерланды", "Латвия", "Нидерланды (АВТО)", "Латвия (АВТО)"]
    nl_reserve = [o for o in out[2]["outbounds"] if o["tag"] == "cdn-reserve"][0]
    lv_reserve = [o for o in out[3]["outbounds"] if o["tag"] == "cdn-reserve"][0]
    assert nl_reserve["streamSettings"]["xhttpSettings"]["path"] == "/exit-1"
    assert lv_reserve["streamSettings"]["xhttpSettings"]["path"] == "/exit-2"


# ── build_subscription: новая модель — origin-нода → CDN-контейнер ────────────
def test_subscription_origin_as_cdn_container():
    """origin-нода из origin_fronts рендерится как CDN-контейнер по display_name
    (не как обычный контейнер), уходит ВНИЗ, использует params фронта."""
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY]),
              ({"display_name": "🏳️СВОБОДА🏳️", "id": 7}, [_URI_WS])]
    origin_fronts = {7: {"front_id": 2, "front_domain": "cdn2.siha.one",
                         "params": {"path": "/p7", "uplink_method": "GET"}}}
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      origin_fronts=origin_fronts, cdn_uuid=_UUID)
    # порядок: обычные → origin-CDN внизу
    assert [p["remarks"] for p in out] == ["Нидерланды", "🏳️СВОБОДА🏳️"]
    svoboda = out[1]
    # единственный proxy-outbound — CDN через фронт, без observatory/balancer
    assert "burstObservatory" not in svoboda
    cdn = [o for o in svoboda["outbounds"] if o["tag"] == "cdn-origin"][0]
    assert cdn["settings"]["vnext"][0]["address"] == "cdn2.siha.one"
    assert cdn["settings"]["vnext"][0]["users"][0]["id"] == _UUID
    x = cdn["streamSettings"]["xhttpSettings"]
    assert x["path"] == "/p7"            # из params фронта
    assert x["uplinkHTTPMethod"] == "GET"


def test_subscription_origin_parity_without_fronts():
    """origin_fronts=None → полный паритет с обычной JSON (origin-нода как обычный
    контейнер), flag-off инвариант."""
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY])]
    a = xray_json.build_subscription(groups, "generic", happ_routing={})
    b = xray_json.build_subscription(groups, "generic", happ_routing={},
                                     origin_fronts=None, cdn_uuid=None)
    assert a == b


def test_cdn_outbound_params_override():
    """params override меняет механизм обхода (sc*/padding) без хардкода в коде."""
    ob = xray_json.build_cdn_outbound(
        _UUID, "cdn.siha.one", tag="t",
        params={"path": "/z", "xPaddingKey": "kk", "scMaxBufferedPosts": 99})
    x = ob["streamSettings"]["xhttpSettings"]
    assert x["path"] == "/z"
    assert x["xPaddingKey"] == "kk"
    assert x["scMaxBufferedPosts"] == 99


# ── Маркеры | only / | double в remark инбаундов ─────────────────────────────
def _uri(remark, path="/ws"):
    from urllib.parse import quote
    return (f"vless://{_UUID}@1.2.3.4:8443?type=ws&security=none&path={path}"
            f"#{quote(remark)}")


def test_marker_only_and_double():
    uris = [
        _uri("Нидерланды"),            # обычный → в контейнер
        _uri("Проводной | only"),      # только отдельным простым
        _uri("Запасной | double"),     # и в контейнер, и отдельным
    ]
    groups = [({"display_name": "Нидерланды", "id": 1}, uris)]
    out = xray_json.build_subscription(groups, "generic", happ_routing={})
    remarks = [p.get("remarks") for p in out]
    # обычный контейнер + два отдельных простых (Проводной, Запасной)
    assert "Нидерланды" in remarks
    assert "Проводной" in remarks
    assert "Запасной" in remarks
    # «Проводной | only» НЕ попал в основной контейнер (там 2 outbound: normal+double)
    nl = next(p for p in out if p.get("remarks") == "Нидерланды")
    proxy_tags = [o["tag"] for o in nl["outbounds"]
                  if o.get("protocol") == "vless" and o["tag"] not in ("direct", "block")]
    assert len(proxy_tags) == 2   # Нидерланды(normal) + Запасной(double)
    # отдельные простые — без observatory/balancer
    prov = next(p for p in out if p.get("remarks") == "Проводной")
    assert "burstObservatory" not in prov


def test_marker_all_only_no_container():
    # если все инбаунды сервера '| only' — обычного контейнера нет
    uris = [_uri("Проводной | only")]
    groups = [({"display_name": "Нидерланды", "id": 1}, uris)]
    out = xray_json.build_subscription(groups, "generic", happ_routing={})
    assert [p.get("remarks") for p in out] == ["Проводной"]


# ── build_subscription: per-exit модель (bypass_ctx по маркерам origin | #id) ─
def test_bypass_ctx_per_exit_auto_and_svoboda():
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY]),
              ({"display_name": "Латвия", "id": 2}, [_URI_WS])]
    bctx = {
        "uuid": _UUID, "front_domain": "cdn.siha.one",
        "front_params": {"path": "/ignored", "uplink_method": "OPTIONS"},
        # только Латвия (id 2) имеет origin-вход → дублируется
        "auto_exits": {2: {"path": "/lv"}},
        "svoboda": {"name": "🏳️СВОБОДА🏳️", "path": "/lv"},
        "auto_suffix": " (АВТО)",
        "auto_suffix_by_server": {2: " 🏳️LV"},
    }
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      bypass_ctx=bctx)
    remarks = [p["remarks"] for p in out]
    # NL и LV обычные, LV с per-node приставкой, затем СВОБОДА; NL дубля НЕ имеет
    assert remarks == ["Нидерланды", "Латвия", "Латвия 🏳️LV", "🏳️СВОБОДА🏳️"]
    # АВТО-дубль LV: fallback через конкретный origin-вход (path=/lv)
    auto = next(p for p in out if p["remarks"] == "Латвия 🏳️LV")
    cdn = [o for o in auto["outbounds"] if o["tag"] == "cdn-reserve"][0]
    assert cdn["streamSettings"]["xhttpSettings"]["path"] == "/lv"
    assert _balancer(auto)["fallbackTag"] == "cdn-reserve"
    # СВОБОДА — простой контейнер через /lv
    sv = next(p for p in out if p["remarks"] == "🏳️СВОБОДА🏳️")
    assert "burstObservatory" not in sv
    sv_cdn = sv["outbounds"][0]
    assert sv_cdn["streamSettings"]["xhttpSettings"]["path"] == "/lv"


def test_bypass_ctx_no_match_only_svoboda():
    # ни один assigned не совпал с origin-входами → дублей нет, только СВОБОДА
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY])]
    bctx = {"uuid": _UUID, "front_domain": "cdn.siha.one",
            "auto_exits": {}, "svoboda": {"name": "СВОБОДА", "path": "/x"}}
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      bypass_ctx=bctx)
    assert [p["remarks"] for p in out] == ["Нидерланды", "СВОБОДА"]


def test_bypass_ctx_auto_without_svoboda():
    # Разведённые флаги (built_in_reserve on + cdn_standalone off): web.py кладёт
    # auto_exits, но svoboda=None. Должен быть АВТО-дубль и НИ ОДНОЙ СВОБОДЫ —
    # регресс на баг «АВТО без СВОБОДА не создаётся».
    groups = [({"display_name": "Латвия", "id": 2}, [_URI_WS])]
    bctx = {"uuid": _UUID, "front_domain": "cdn.siha.one",
            "auto_exits": {2: {"path": "/lv"}}, "svoboda": None,
            "auto_suffix": " (АВТО)"}
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      bypass_ctx=bctx)
    assert [p["remarks"] for p in out] == ["Латвия", "Латвия (АВТО)"]
    auto = next(p for p in out if p["remarks"] == "Латвия (АВТО)")
    assert _balancer(auto)["fallbackTag"] == "cdn-reserve"


def test_bypass_ctx_testing_containers():
    # Тестируемые фронты → отдельные контейнеры «Тестирование» в самом низу; у
    # каждого свой фронт+механизм, path = общий exit-вход (как у СВОБОДЫ).
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY])]
    bctx = {
        "uuid": _UUID, "front_domain": "cdn.siha.one",
        "auto_exits": {}, "svoboda": {"name": "СВОБОДА", "path": "/x"},
        "testing": [
            {"name": "Тестирование-1", "front_domain": "edge-sel.siha.lat",
             "front_params": {"uplink_method": "POST", "path": "/ignored"}, "path": "/x"},
            {"name": "Тестирование-2", "front_domain": "tw.siha.one",
             "front_params": {}, "path": "/x"},
        ],
    }
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      bypass_ctx=bctx)
    assert [p["remarks"] for p in out] == [
        "Нидерланды", "СВОБОДА", "Тестирование-1", "Тестирование-2"]
    t1 = next(p for p in out if p["remarks"] == "Тестирование-1")
    assert "burstObservatory" not in t1                      # standalone
    t1_cdn = t1["outbounds"][0]
    assert t1_cdn["settings"]["vnext"][0]["address"] == "edge-sel.siha.lat"
    x = t1_cdn["streamSettings"]["xhttpSettings"]
    assert x["uplinkHTTPMethod"] == "POST"                    # свой механизм фронта
    assert x["path"] == "/x"                                  # общий exit-вход, не front_params.path


# ── decoy выключен по умолчанию (SUB_JSON_DECOY_REALITY дефолт False) ─────────
def test_decoy_off_by_default_for_forks():
    # Без monkeypatch: дефолт флага = False → у форк-клиентов нет лишнего
    # (фейкового) outbound'а, кол-во proxy-аутбаундов = числу реальных URI.
    for kind in ("incy", "happ"):
        prof = xray_json.build_profile("NL", [_URI_REALITY, _URI_WS], kind,
                                       happ_routing={})
        proxies = [o for o in prof["outbounds"]
                   if o.get("protocol") in ("vless", "trojan", "hysteria")]
        assert len(proxies) == 2, kind          # без decoy — ровно 2 реальных
        assert xray_json._DECOY_UUID not in str(prof)   # синтет. decoy отсутствует


# ── build_subscription: connection-пул (pool_profiles) ───────────────────────
def test_subscription_pool_profiles_after_normals():
    """Зоны: основные пулы/серверы (зона 1, normals) идут ПЕРЕД пулами подключений
    (зона 2, pool_profiles) — без ручного sort_order."""
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY]),
              ({"display_name": "Латвия"}, [_URI_WS])]
    pool = xray_json.build_connection_profile(
        "Пул Для Игр", _URI_WS, "generic", happ_routing={})
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      pool_profiles=[pool])
    assert [p["remarks"] for p in out] == [
        "Нидерланды", "Латвия", "Пул Для Игр"]
    # у пул-контейнера НЕТ балансировщика (одно подключение, без АВТО/observatory)
    pool_prof = next(p for p in out if p["remarks"] == "Пул Для Игр")
    assert "balancers" not in pool_prof["routing"]


def test_subscription_pool_profiles_with_bypass_svoboda_at_bottom():
    """Зоны: обычный сервер (зона 1) → пул подключений (зона 2) → обход-СВОБОДА
    (зона 4) всё равно в самом низу."""
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_REALITY])]
    bctx = {"uuid": _UUID, "front_domain": "cdn.siha.one",
            "auto_exits": {}, "svoboda": {"name": "СВОБОДА", "path": "/x"}}
    pool = xray_json.build_connection_profile(
        "Пул Для Игр", _URI_WS, "generic", happ_routing={})
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      bypass_ctx=bctx, pool_profiles=[pool])
    assert [p["remarks"] for p in out] == [
        "Нидерланды", "Пул Для Игр", "СВОБОДА"]


def test_subscription_pool_profiles_parity_when_empty():
    """Паритет (flag-off): pool_profiles None/[] → вывод байт-в-байт как без него."""
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY])]
    a = xray_json.build_subscription(groups, "generic", happ_routing={})
    b = xray_json.build_subscription(groups, "generic", happ_routing={},
                                    pool_profiles=None)
    c = xray_json.build_subscription(groups, "generic", happ_routing={},
                                    pool_profiles=[])
    assert a == b == c


# ── build_subscription: | pool исключает подключение из обычных контейнеров ────
def test_subscription_pool_marked_excluded_from_normal():
    """URI с `| pool` не попадает ни в контейнер сервера, ни отдельным простым —
    только через пул подключений (pool_profiles)."""
    import urllib.parse as _up
    pool_uri = (f"vless://{_UUID}@1.2.3.4:443?type=xhttp&security=tls#"
                + _up.quote("Gemini xHTTP | pool"))
    groups = [({"display_name": "Нидерланды", "id": 1}, [_URI_WS, pool_uri])]
    out = xray_json.build_subscription(groups, "generic", happ_routing={})
    # один обычный контейнер «Нидерланды», спец-подключения нет отдельной записью
    assert [p["remarks"] for p in out] == ["Нидерланды"]
    # в аутбаундах контейнера нет xhttp Gemini (только WS)
    proxies = [o for o in out[0]["outbounds"]
               if o.get("protocol") == "vless"]
    assert all(o["streamSettings"]["network"] != "xhttp" for o in proxies)


def test_subscription_multiple_pool_profiles_order_preserved():
    """Несколько пул-контейнеров (зона 2) идут в переданном порядке, все ПОСЛЕ
    обычных серверов (зона 1)."""
    groups = [({"display_name": "Нидерланды"}, [_URI_REALITY])]
    p1 = xray_json.build_connection_profile("Игры", _URI_WS, "generic", happ_routing={})
    p2 = xray_json.build_connection_profile("Gemini", _URI_REALITY, "generic", happ_routing={})
    out = xray_json.build_subscription(groups, "generic", happ_routing={},
                                      pool_profiles=[p1, p2])
    assert [p["remarks"] for p in out] == ["Нидерланды", "Игры", "Gemini"]
