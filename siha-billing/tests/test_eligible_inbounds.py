"""Чистые тесты фильтра клиентских inbound'ов (panel.xray_api):
- `_is_bridge_relay_inbound` — распознаёт МОСТОВОЙ Vision-релей ПО МАРКЕРУ В REMARK
  (не по протоколу!), чтобы будущий КЛИЕНТСКИЙ vless+tcp+tls без маркера не спрятать;
- `_eligible_inbounds` — исключает мостовой релей, оставляет клиентские каналы;
- `_bridge_client_payload` — форсирует flow=vision и снимает IP-лимит.
БД/сеть не нужны (функции чистые)."""
import json

from panel import xray_api as x


def _ss(d: dict) -> str:
    """streamSettings как JSON-строка — так их отдаёт 3x-ui inbounds/list."""
    return json.dumps(d)


# Клиентские каналы (маркеров моста в remark НЕТ):
WS = {"protocol": "vless", "enable": True, "port": 10000, "remark": "NL WS",
      "streamSettings": _ss({"network": "ws", "security": "tls"})}
GRPC = {"protocol": "vless", "enable": True, "port": 2053, "remark": "NL GRPC",
        "streamSettings": _ss({"network": "grpc", "security": "tls"})}
REALITY = {"protocol": "vless", "enable": True, "port": 8443, "remark": "NL VLESS",
           "streamSettings": _ss({"network": "tcp", "security": "reality",
                                  "realitySettings": {"dest": "cdn.example:443"}})}
HYSTERIA = {"protocol": "hysteria2", "enable": True, "port": 443, "remark": "NL HY",
            "streamSettings": _ss({"network": "tcp", "security": "tls"})}
# ⚠️ КЛЮЧЕВОЙ КЕЙС (просьба юзера): клиентский vless+tcp+tls, но БЕЗ маркера —
# по сигнатуре round-1 его бы спрятали; по имени (round-2) — остаётся клиенту.
CLIENT_TLS = {"protocol": "vless", "enable": True, "port": 9443, "remark": "NL VLESS TLS",
              "streamSettings": _ss({"network": "tcp", "security": "tls"})}

# Мостовые релеи — по МАРКЕРУ в remark (обе конвенции):
BRIDGE_MAKE = {"protocol": "vless", "enable": True, "port": 10443, "remark": "from-origin-vision",
               "streamSettings": _ss({"network": "tcp", "security": "tls"})}
BRIDGE_P2G = {"protocol": "vless", "enable": True, "port": 10443, "remark": "origin-exit",
              "streamSettings": _ss({"network": "tcp", "security": "tls"})}
# Lifeline-инбаунд — по МАРКЕРУ в remark ('lifeline'), WS за nginx (security=none):
LIFELINE = {"protocol": "vless", "enable": True, "port": 10007, "remark": "lifeline",
            "streamSettings": _ss({"network": "ws", "security": "none"})}


def test_is_bridge_relay_inbound_by_remark_marker():
    assert x._is_bridge_relay_inbound(BRIDGE_MAKE) is True     # from-origin-vision
    assert x._is_bridge_relay_inbound(BRIDGE_P2G) is True      # origin-exit
    # клиентские каналы — маркеров нет → НЕ мост:
    assert x._is_bridge_relay_inbound(WS) is False
    assert x._is_bridge_relay_inbound(GRPC) is False
    assert x._is_bridge_relay_inbound(REALITY) is False
    assert x._is_bridge_relay_inbound(HYSTERIA) is False
    # ⚠️ клиентский vless+tcp+tls БЕЗ маркера — НЕ прячем (в этом смысл правки):
    assert x._is_bridge_relay_inbound(CLIENT_TLS) is False


def test_is_bridge_relay_inbound_marker_is_case_insensitive_substring():
    inb = {"protocol": "vless", "port": 10443, "remark": "🇳🇱 From-Origin-Vision (#3)"}
    assert x._is_bridge_relay_inbound(inb) is True


def test_eligible_inbounds_excludes_bridge_keeps_clients_incl_tls():
    eligible = x._eligible_inbounds(
        [WS, GRPC, REALITY, HYSTERIA, CLIENT_TLS, BRIDGE_MAKE, BRIDGE_P2G], tariff="")
    ports = {i["port"] for i in eligible}
    assert ports == {10000, 2053, 8443, 443, 9443}   # все клиентские, включая vless+tcp+tls
    assert 10443 not in ports                          # мостовые релеи исключены


def test_eligible_inbounds_still_drops_disabled():
    off = dict(WS, enable=False)
    eligible = x._eligible_inbounds([off, GRPC, BRIDGE_MAKE], tariff="")
    assert {i["port"] for i in eligible} == {2053}   # WS выключен, BRIDGE — мост


def test_is_lifeline_inbound_by_remark_marker():
    assert x._is_lifeline_inbound(LIFELINE) is True
    assert x._is_lifeline_inbound(dict(LIFELINE, remark="🛟 Lifeline TG")) is True  # case-insens substring
    # клиентские каналы, мост и клиентский WS — НЕ lifeline (маркера нет):
    assert x._is_lifeline_inbound(WS) is False
    assert x._is_lifeline_inbound(CLIENT_TLS) is False
    assert x._is_lifeline_inbound(BRIDGE_MAKE) is False


def test_eligible_inbounds_excludes_lifeline():
    eligible = x._eligible_inbounds([WS, GRPC, LIFELINE, BRIDGE_MAKE], tariff="")
    ports = {i["port"] for i in eligible}
    assert ports == {10000, 2053}     # обычные клиентские каналы
    assert 10007 not in ports          # lifeline исключён (общий UUID + серверный block)
    assert 10443 not in ports          # мостовой релей исключён


# ── per-exit origin filter (просьба юзера: не вешать клиента на ВСЕ входы origin) ─
# `_filter_origin_eligible` сужает eligible-инбаунды ORIGIN до нужных exit-входов:
# авто-дубли совпавших exit'ов (exit ∈ assigned) + одна СВОБОДА. Тот же набор, что
# отдаёт /sub. Инбаунд без '| #id' («тест») — исключается.
def _oin(inbound_id: int, remark: str) -> dict:
    return {"protocol": "vless", "enable": True, "id": inbound_id,
            "port": 10000 + inbound_id, "remark": remark,
            "streamSettings": _ss({"network": "xhttp", "security": "tls"})}


def test_filter_origin_eligible_keeps_assigned_plus_svoboda():
    # exit-ноды клиента {1,2,4}; origin: #1..#4 + «тест» без маркера.
    eligible = [
        _oin(11, "from-cdn | #1"),
        _oin(12, "from-cdn | #2"),
        _oin(13, "from-cdn | #3"),
        _oin(14, "from-cdn | #4-6727982_8D30"),   # с 3x-ui суффиксом — тоже #4
        _oin(99, "Проводной"),                      # без | #id → «тест», исключаем
    ]
    kept = {i["id"] for i in x._filter_origin_eligible(eligible, {1, 2, 4})}
    assert kept == {11, 12, 14, 13}   # 1,2,4 (авто) + 3 (СВОБОДА, наименьший не-авто)
    assert 99 not in kept             # тест-инбаунд не провижится


def test_filter_origin_eligible_failsoft_без_маркеров():
    # Ни одного '| #id' — None внутри → возвращаем список КАК ЕСТЬ (не хуже прежнего).
    eligible = [_oin(50, "Проводной"), _oin(51, "Wi-Fi")]
    assert x._filter_origin_eligible(eligible, {1, 2}) is eligible


def test_filter_origin_eligible_no_match_one_svoboda():
    # Ни один assigned не совпал → одна СВОБОДА (наименьший exit), не все входы.
    eligible = [_oin(13, "from-cdn | #3"), _oin(15, "from-cdn | #5")]
    kept = {i["id"] for i in x._filter_origin_eligible(eligible, {99})}
    assert kept == {13}


def test_bridge_client_payload_forces_flow_and_no_ip_limit():
    p = x._bridge_client_payload("BRIDGE-UUID", email="bridge-vision",
                                 flow="xtls-rprx-vision")
    assert p["id"] == "BRIDGE-UUID"
    assert p["email"] == "bridge-vision"
    assert p["flow"] == "xtls-rprx-vision"   # форсирован (авто-детект по Reality дал бы "")
    assert p["limitIp"] == 0                  # мост ходит с origin-IP(ов) — без лимита
    assert p["enable"] is True


# ── реестр (client_traffics/clientStats) vs settings.clients ──────────────────
# Боевой рассинхрон lifeline: клиент был в settings.clients (xray видит), но НЕ в
# реестре clientStats (панель «не видит» → вкладка «Клиенты» пуста, не удаляется).
# add_bridge_client теперь идемпотентен ПО РЕЕСТРУ и чинит settings-only записи.
def _inb(*, stats_emails=(), settings_emails=()):
    return {
        "port": 10007, "protocol": "vless",
        "clientStats": [{"email": e, "uuid": "u"} for e in stats_emails],
        "settings": _ss({"clients": [{"email": e, "id": "u"} for e in settings_emails],
                         "decryption": "none"}),
    }


def test_has_email_in_registry_only_reads_clientstats():
    assert x._has_email_in_registry(_inb(stats_emails=["lifeline"]), "lifeline") is True
    # в settings есть, в реестре нет → реестр False (это и есть боевой рассинхрон)
    assert x._has_email_in_registry(_inb(settings_emails=["lifeline"]), "lifeline") is False
    assert x._has_email_in_registry(_inb(), "lifeline") is False


def test_has_email_in_settings_only_reads_settings_clients():
    assert x._has_email_in_settings(_inb(settings_emails=["lifeline"]), "lifeline") is True
    # в реестре есть, в settings нет → settings False
    assert x._has_email_in_settings(_inb(stats_emails=["lifeline"]), "lifeline") is False
    assert x._has_email_in_settings(_inb(), "lifeline") is False


def test_registry_vs_settings_distinguish_broken_state():
    broken = _inb(settings_emails=["lifeline"])          # settings-only (нет реестра)
    healthy = _inb(stats_emails=["lifeline"], settings_emails=["lifeline"])
    # add_bridge_client: здоров (в реестре) → skip; битый (только settings) → чинит
    assert x._has_email_in_registry(healthy, "lifeline") is True
    assert x._has_email_in_registry(broken, "lifeline") is False
    assert x._has_email_in_settings(broken, "lifeline") is True


def test_inbound_path_extracts_xhttp_ws():
    """_inbound_path: путь из xhttp/ws streamSettings (для карты {path: inbound_id}
    origin — тест-фронт по пути). Нет пути / не те транспорты → пусто."""
    assert x._inbound_path({"streamSettings": _ss(
        {"network": "xhttp", "xhttpSettings": {"path": "/api-test-tm"}})}) == "/api-test-tm"
    assert x._inbound_path({"streamSettings": _ss(
        {"network": "ws", "wsSettings": {"path": "/exit-7"}})}) == "/exit-7"
    assert x._inbound_path({"streamSettings": _ss({"network": "tcp"})}) == ""
    assert x._inbound_path({}) == ""
