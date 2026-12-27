"""Чистые функции stores/conn_templates: маркер шаблона, парс/матч fp-правил, взвешенный
round-robin, валидация инбаунд-блоба. Тест=бой: xray_json/web зовут именно эти функции."""
from stores import conn_templates as ct


# ── template_id_from_remark / make_remark ──
def test_marker_roundtrip():
    rem = ct.make_remark("FI xHTTP", 5)
    assert rem == "FI xHTTP | @tpl5"
    assert ct.template_id_from_remark(rem) == 5


def test_marker_absent():
    assert ct.template_id_from_remark("FI xHTTP") is None
    assert ct.template_id_from_remark("") is None
    assert ct.template_id_from_remark(None) is None


def test_marker_not_confused_with_exit_marker():
    # exit-маркер обхода `| #5` — НЕ шаблон
    assert ct.template_id_from_remark("Нидерланды | #5") is None


# ── parse_fp_rules ──
def test_parse_fp_rules_formats():
    raw = ('[{"os":"android","app":"*","fp":[["chrome",3],["qq",1]]},'
           ' {"os":"ios","app":"happ","fp":["safari"]}]')
    rules = ct.parse_fp_rules(raw)
    assert rules[0] == {"os": "android", "app": "*", "fp": [["chrome", 3], ["qq", 1]]}
    assert rules[1] == {"os": "ios", "app": "happ", "fp": [["safari", 1]]}  # вес по умолчанию 1


def test_parse_fp_rules_garbage_empty():
    assert ct.parse_fp_rules("") == []
    assert ct.parse_fp_rules("не json") == []
    assert ct.parse_fp_rules({"not": "list"}) == []
    assert ct.parse_fp_rules("[1,2,3]") == []    # не dict-элементы


# ── match_fp_rule (конкретное > *) ──
_RULES = ct.parse_fp_rules(
    '[{"os":"android","app":"*","fp":[["chrome",3],["qq",1]]},'
    ' {"os":"ios","app":"happ","fp":[["safari",1]]},'
    ' {"os":"ios","app":"*","fp":[["safari",4],["ios",2]]},'
    ' {"os":"windows","app":"*","fp":[["firefox",5],["edge",3]]}]')


def test_match_specific_os_app_wins():
    # ios+happ → конкретное правило (safari), НЕ ios+*
    assert ct.match_fp_rule(_RULES, "ios", "happ") == [["safari", 1]]


def test_match_os_fallback_app_star():
    assert ct.match_fp_rule(_RULES, "ios", "v2raytun") == [["safari", 4], ["ios", 2]]
    assert ct.match_fp_rule(_RULES, "android", "happ") == [["chrome", 3], ["qq", 1]]
    assert ct.match_fp_rule(_RULES, "windows", "generic") == [["firefox", 5], ["edge", 3]]


def test_match_no_rule():
    assert ct.match_fp_rule(_RULES, "linux", "generic") is None
    assert ct.match_fp_rule([], "ios", "happ") is None


# ── fp_pick (взвешенный round-robin) ──
def test_fp_pick_weighted_rr():
    fp = [["chrome", 3], ["qq", 1]]
    picks = [ct.fp_pick(fp, i) for i in range(8)]
    assert picks == ["chrome", "chrome", "chrome", "qq",
                     "chrome", "chrome", "chrome", "qq"]


def test_fp_pick_single():
    assert ct.fp_pick([["safari", 1]], 0) == "safari"
    assert ct.fp_pick([["safari", 7]], 123) == "safari"


def test_fp_pick_zero_weights_and_empty():
    assert ct.fp_pick([], 0) is None
    assert ct.fp_pick([["chrome", 0], ["qq", 0]], 5) == "chrome"   # все нули → первый


# ── validate_inbound_json ──
def test_validate_inbound_ok():
    ok, err, parsed = ct.validate_inbound_json(
        '{"protocol":"vless","port":10006,"streamSettings":{"network":"xhttp"}}')
    assert ok and err == "" and parsed["protocol"] == "vless"


def test_validate_inbound_bad():
    assert ct.validate_inbound_json("")[0] is False
    assert ct.validate_inbound_json("не json")[0] is False
    assert ct.validate_inbound_json('{"port":443}')[0] is False        # нет protocol
    assert ct.validate_inbound_json('{"protocol":"vless"}')[0] is False  # нет port
    assert ct.validate_inbound_json('{"protocol":"vless","port":99999}')[0] is False


# ── apply_fp_per_device (serve-time подмена fp поверх кэша) ──
import base64 as _b64
import json as _json


def _enc(s):
    return _b64.b64encode(s.encode()).decode()


def test_build_remark_flag_prefix():
    # флаг-эмодзи ставится перед именем КАЖДОГО подключения
    assert ct.build_remark("xHTTP", 5, "🇳🇱", "NL") == "🇳🇱 xHTTP | @tpl5"
    assert ct.build_remark("xHTTP", 7, "🇱🇻", "LV") == "🇱🇻 xHTTP | @tpl7"
    # [flag-tag] → КОД страны (NL/LV) + эмодзи
    assert ct.build_remark("[flag-tag] xHTTP", 5, "🇳🇱", "NL") == "🇳🇱 NL xHTTP | @tpl5"
    assert ct.build_remark("[flag-tag] xHTTP", 7, "🇱🇻", "LV") == "🇱🇻 LV xHTTP | @tpl7"
    # пустой код (не-флаг, напр. 📄 СВОБОДА) → [flag-tag] убирается, эмодзи остаётся
    assert ct.build_remark("[flag-tag] xHTTP", 5, "📄", "") == "📄 xHTTP | @tpl5"
    # нет флага → как раньше (без префикса), плейсхолдер убирается
    assert ct.build_remark("xHTTP", 5, "", "") == "xHTTP | @tpl5"
    assert ct.build_remark("[flag-tag] xHTTP", 5, "", "") == "xHTTP | @tpl5"


def test_build_inbound_add_payload_uses_flag():
    spec = {"protocol": "vless", "port": 10006, "settings": {}, "streamSettings": {}}
    p = ct.build_inbound_add_payload(spec, "xHTTP", 5, "🇳🇱", "NL")
    assert p["remark"] == "🇳🇱 xHTTP | @tpl5"
    # без флага — прежнее поведение (маркер @tpl)
    assert ct.build_inbound_add_payload(spec, "xHTTP", 5)["remark"] == "xHTTP | @tpl5"


def test_apply_fp_plain_per_template_and_leave():
    links = ("vless://u@h:443?type=xhttp&fp=chrome#FI%20xHTTP%20%7C%20%40tpl5\n"
             "vless://u@h:443?type=ws&fp=chrome#Other")
    out = ct.apply_fp_per_device(_enc(links), "plain",
                                 lambda tid: "firefox" if tid == 5 else None)
    dec = _b64.b64decode(out).decode().split("\n")
    assert "fp=firefox" in dec[0]      # @tpl5 → подменён
    assert "fp=chrome" in dec[1]       # нет маркера + pick None → не тронут


def test_apply_fp_plain_global_fallback():
    out = ct.apply_fp_per_device(_enc("vless://u@h:443?type=ws&fp=chrome#NoMarker"),
                                 "plain", lambda tid: "safari")
    assert "fp=safari" in _b64.b64decode(out).decode()


def test_apply_fp_json_per_template():
    data = {"outbounds": [
        {"tag": "FI | @tpl5", "streamSettings": {"tlsSettings": {"fingerprint": "chrome"}}},
        {"tag": "plain", "streamSettings": {"tlsSettings": {"fingerprint": "chrome"}}}]}
    out = ct.apply_fp_per_device(_json.dumps(data), "json",
                                 lambda tid: "edge" if tid == 5 else None)
    d = _json.loads(out)
    assert d["outbounds"][0]["streamSettings"]["tlsSettings"]["fingerprint"] == "edge"
    assert d["outbounds"][1]["streamSettings"]["tlsSettings"]["fingerprint"] == "chrome"


def test_apply_fp_failsoft_and_noop():
    assert ct.apply_fp_per_device("not base64 !!!", "plain", lambda t: "x") == "not base64 !!!"
    assert ct.apply_fp_per_device("{bad json", "json", lambda t: "x") == "{bad json"
    assert ct.apply_fp_per_device("", "plain", lambda t: "x") == ""
    body = _enc("vless://u@h:443?fp=chrome#x")
    assert ct.apply_fp_per_device(body, "plain", lambda t: None) == body  # pick None → без изменений


# ── os_from_ua ──
def test_os_from_ua():
    assert ct.os_from_ua("v2raytun/android 1.2") == "android"
    assert ct.os_from_ua("Happ/1.0 (Linux; Android 14)") == "android"   # android до linux
    assert ct.os_from_ua("INCY/iPhone; CPU iPhone OS 17 like Mac OS X") == "ios"  # ios до macos
    assert ct.os_from_ua("v2raytun/ios") == "ios"
    assert ct.os_from_ua("v2rayTun/Windows 10") == "windows"
    assert ct.os_from_ua("Hiddify/macOS 14") == "macos"
    assert ct.os_from_ua("something/Linux x86_64") == "linux"
    assert ct.os_from_ua("") == "*"
    assert ct.os_from_ua("curl/8.0") == "*"


# ── template_ids_in_body ──
def test_template_ids_in_body_plain():
    links = ("vless://u@h:443?type=xhttp#FI%20%7C%20%40tpl5\n"
             "vless://u@h:443?type=ws#NoMarker\n"
             "trojan://p@h:443#DE%20%7C%20%40tpl7")
    assert ct.template_ids_in_body(_enc(links), "plain") == {5, 0, 7}


def test_template_ids_in_body_json():
    data = {"outbounds": [
        {"tag": "FI | @tpl5", "streamSettings": {"tlsSettings": {}}},
        {"tag": "plain", "streamSettings": {"tlsSettings": {}}},
        {"tag": "direct"}]}   # без streamSettings → не считаем
    assert ct.template_ids_in_body(_json.dumps(data), "json") == {5, 0}


def test_template_ids_in_body_failsoft():
    assert ct.template_ids_in_body("not b64 !!!", "plain") == set()
    assert ct.template_ids_in_body("{bad", "json") == set()
    assert ct.template_ids_in_body("", "plain") == set()


def test_apply_fp_json_only_replaces_existing_nonempty_fp():
    # fp ставим ТОЛЬКО там, где он уже непустой; пустой/нет fingerprint и security=none — не трогаем
    data = {"outbounds": [
        {"tag": "A | @tpl5", "streamSettings": {"realitySettings": {"fingerprint": "chrome"}}},  # есть fp → заменить
        {"tag": "B | @tpl5", "streamSettings": {"realitySettings": {}}},          # нет fp → НЕ добавляем
        {"tag": "C | @tpl5", "streamSettings": {"tlsSettings": {"fingerprint": ""}}},  # пустой fp → НЕ трогаем
        {"tag": "D | @tpl5", "streamSettings": {"network": "tcp"}}]}               # нет tls/reality → не трогаем
    out = ct.apply_fp_per_device(_json.dumps(data), "json", lambda tid: "edge")
    d = _json.loads(out)
    assert d["outbounds"][0]["streamSettings"]["realitySettings"]["fingerprint"] == "edge"
    assert "fingerprint" not in d["outbounds"][1]["streamSettings"]["realitySettings"]
    assert d["outbounds"][2]["streamSettings"]["tlsSettings"]["fingerprint"] == ""
    assert "fingerprint" not in d["outbounds"][3]["streamSettings"]


def test_apply_fp_json_hysteria_not_touched_counter_not_advanced():
    # hysteria (нет fingerprint) НЕ получает fp и НЕ двигает round-robin: vless-сосед получает
    # первую позицию глобального правила, а не вторую.
    rules = {0: ct.parse_fp_rules('[{"os":"android","app":"*","fp":[["chrome",1],["qq",1]]}]')}
    data = {"outbounds": [
        {"tag": "HY", "protocol": "hysteria2",
         "streamSettings": {"network": "hysteria", "hysteriaSettings": {"password": "x"}}},
        {"tag": "WS", "streamSettings": {"tlsSettings": {"fingerprint": "chrome"}}}]}
    pick = ct.fp_sequencer(rules, "android", "happ")
    d = _json.loads(ct.apply_fp_per_device(_json.dumps(data), "json", pick))
    assert "fingerprint" not in d["outbounds"][0]["streamSettings"].get("hysteriaSettings", {})
    assert d["outbounds"][1]["streamSettings"]["tlsSettings"]["fingerprint"] == "chrome"  # поз.0, не qq
    assert pick.consumed == {0: 1}   # сдвинулся ровно на 1 (hysteria не считается)


def test_apply_fp_plain_hysteria_link_not_touched():
    # hysteria-ссылка (нет fp в query) не трогается и не двигает счётчик → vless получает поз.0
    links = ("hysteria2://p@h:443?insecure=1#HY%20%7C%20%40tpl5\n"
             "vless://u@h:443?type=ws&security=tls&fp=chrome#WS%20%7C%20%40tpl5")
    rules = {5: ct.parse_fp_rules('[{"os":"android","app":"*","fp":[["edge",1],["safari",1]]}]')}
    pick = ct.fp_sequencer(rules, "android", "happ")
    out = ct.apply_fp_per_device(_enc(links), "plain", pick)
    dec = _b64.b64decode(out).decode().split("\n")
    assert "fp=" not in dec[0]          # hysteria — fp не добавлен
    assert "fp=edge" in dec[1]          # vless получил поз.0 (edge), а не safari
    assert pick.consumed == {5: 1}


# ── build_inbound_add_payload (блоб → 3x-ui /inbounds/add) ──
def test_build_inbound_add_payload():
    spec={"protocol":"vless","port":10006,"listen":"","streamSettings":{"network":"xhttp"},
          "sniffing":{"enabled":True}}
    p=ct.build_inbound_add_payload(spec, "FI xHTTP", 5)
    assert p["remark"]=="FI xHTTP | @tpl5"
    assert p["port"]==10006 and p["protocol"]=="vless" and p["enable"] is True
    # settings/stream/sniffing — СТРОКИ (3x-ui так хранит)
    s=_json.loads(p["settings"])
    assert s["clients"]==[] and s["decryption"]=="none"
    assert _json.loads(p["streamSettings"])["network"]=="xhttp"
    assert _json.loads(p["sniffing"])["enabled"] is True


def test_build_inbound_add_payload_stream_settings_snake_and_clients_forced():
    spec={"protocol":"vmess","port":443,"stream_settings":{"network":"ws"},
          "settings":{"clients":[{"id":"x"}]}}
    p=ct.build_inbound_add_payload(spec, "X", 1)
    assert _json.loads(p["streamSettings"])["network"]=="ws"
    assert _json.loads(p["settings"])["clients"]==[]        # клиенты форсируются пустыми
    assert "decryption" not in _json.loads(p["settings"])   # не-vless → без decryption


# ── substitute_node_host: домен ЭТОЙ ноды в host/SNI (шаблон несёт домен исходной ноды) ──
def test_substitute_node_host_ws():
    # реальный ws-шаблон: wsSettings.host + externalProxy dest/sni → домен ноды
    ss={"network":"ws","security":"none",
        "wsSettings":{"path":"/p","host":"www.appaz.xyz","headers":{}},
        "externalProxy":[{"forceTls":"tls","dest":"www.appaz.xyz","sni":"www.appaz.xyz","port":443}]}
    out=ct.substitute_node_host(ss,"nl.7cb0.appaz.xyz")
    assert out["wsSettings"]["host"]=="nl.7cb0.appaz.xyz"
    assert out["externalProxy"][0]["dest"]=="nl.7cb0.appaz.xyz"
    assert out["externalProxy"][0]["sni"]=="nl.7cb0.appaz.xyz"


def test_substitute_node_host_hysteria_tls_servername():
    # hysteria: tlsSettings.serverName = SNI (на него жаловался владелец) → домен ноды
    ss={"network":"hysteria","security":"tls",
        "tlsSettings":{"serverName":"appaz.xyz","alpn":["h3"]},
        "hysteriaSettings":{"version":2}}
    assert ct.substitute_node_host(ss,"lv.node.xyz")["tlsSettings"]["serverName"]=="lv.node.xyz"


def test_substitute_node_host_xhttp_and_grpc():
    ss={"network":"xhttp","security":"none","xhttpSettings":{"host":"socket.appaz.xyz","path":"/s"}}
    assert ct.substitute_node_host(ss,"n.xyz")["xhttpSettings"]["host"]=="n.xyz"
    # grpc authority пустой → остаётся пустым (не навязываем значение)
    g={"network":"grpc","security":"none","grpcSettings":{"serviceName":"x","authority":""}}
    assert ct.substitute_node_host(g,"n.xyz")["grpcSettings"]["authority"]==""
    g2={"network":"grpc","security":"none","grpcSettings":{"authority":"www.appaz.xyz"}}
    assert ct.substitute_node_host(g2,"n.xyz")["grpcSettings"]["authority"]=="n.xyz"


def test_substitute_node_host_reality_is_camouflage():
    # reality serverNames/dest = КАМУФЛЯЖ (внешний сайт) → БЕЗ reality_sni не трогаем
    ss={"network":"tcp","security":"reality",
        "realitySettings":{"dest":"www.microsoft.com:443","serverNames":["www.microsoft.com"]}}
    out=ct.substitute_node_host(ss,"n.xyz")
    assert out["realitySettings"]["serverNames"]==["www.microsoft.com"]  # не затёрли
    # явный reality_sni (владелец ввёл вручную) → переопределяем
    out2=ct.substitute_node_host(
        {"security":"reality","realitySettings":{"dest":"a:443","serverNames":["a"]}},
        "n.xyz", reality_sni="store.steampowered.com")
    assert out2["realitySettings"]["serverNames"]==["store.steampowered.com"]
    assert out2["realitySettings"]["dest"]=="store.steampowered.com:443"


def test_substitute_node_host_empty_domain_noop():
    ss={"network":"ws","wsSettings":{"host":"www.appaz.xyz"}}
    assert ct.substitute_node_host(ss,"")["wsSettings"]["host"]=="www.appaz.xyz"


def test_build_inbound_add_payload_node_domain_no_spec_mutation():
    spec={"protocol":"vless","port":10006,
          "streamSettings":{"network":"ws","wsSettings":{"host":"www.appaz.xyz"}}}
    p=ct.build_inbound_add_payload(spec,"W",3,node_domain="nl.node.xyz")
    assert _json.loads(p["streamSettings"])["wsSettings"]["host"]=="nl.node.xyz"
    assert spec["streamSettings"]["wsSettings"]["host"]=="www.appaz.xyz"   # spec НЕ мутирован (deepcopy)


# ── fp_sequencer: round-robin ПЕР-ПОДКЛЮЧЕНИЕ (баг «один fp на всю подписку») ──
_SEQ_RULES = {0: ct.parse_fp_rules(
    '[{"os":"android","app":"*","fp":[["chrome",3],["qq",1],["android",2]]}]')}


def test_fp_sequencer_advances_per_connection():
    pick = ct.fp_sequencer(_SEQ_RULES, "android", "happ")
    got = [pick(None) for _ in range(7)]
    # веса chrome:3,qq:1,android:2 → позиции 0,1,2=chrome, 3=qq, 4,5=android, 6=chrome(wrap)
    assert got == ["chrome", "chrome", "chrome", "qq", "android", "android", "chrome"]


def test_fp_sequencer_no_rule_returns_none_and_no_advance():
    pick = ct.fp_sequencer(_SEQ_RULES, "ios", "happ")   # нет правила ios → None, счётчик стоит
    assert pick(None) is None and pick(None) is None


def test_fp_sequencer_template_has_own_counter():
    rules = {
        0: ct.parse_fp_rules('[{"os":"android","app":"*","fp":[["chrome",3],["qq",1]]}]'),
        5: ct.parse_fp_rules('[{"os":"android","app":"*","fp":[["safari",1]]}]'),
    }
    pick = ct.fp_sequencer(rules, "android", "happ")
    # шаблон 5 — свой счётчик (всегда safari), глобальный (None) — свой chrome-поток
    assert pick(5) == "safari"
    assert pick(None) == "chrome"
    assert pick(5) == "safari"
    assert pick(None) == "chrome"
    assert pick(None) == "chrome"
    assert pick(None) == "qq"        # 4-й глобальный → qq (глоб-счётчик не сбит шаблоном)


def test_fp_sequencer_marked_without_template_rules_uses_global():
    pick = ct.fp_sequencer(_SEQ_RULES, "android", "happ")   # ключа 7 нет → глобальный (0)
    assert [pick(7), pick(None), pick(7)] == ["chrome", "chrome", "chrome"]  # общий счётчик


def test_fp_sequencer_end_to_end_json_two_containers():
    # НЛ (ws/xhttp/grpc) + США (3 outbound'а), все с tls → по весам chrome×3, qq, android×2
    def _c(name, tags):
        return {"remark": name, "outbounds": [
            {"tag": t, "streamSettings": {"tlsSettings": {"fingerprint": "x"}}} for t in tags]}
    body = _json.dumps([_c("Нидерланды", ["ws", "xhttp", "grpc"]),
                        _c("США", ["ws", "xhttp", "grpc"])])
    pick = ct.fp_sequencer(_SEQ_RULES, "android", "happ")
    out = _json.loads(ct.apply_fp_per_device(body, "json", pick))
    nl = [o["streamSettings"]["tlsSettings"]["fingerprint"] for o in out[0]["outbounds"]]
    us = [o["streamSettings"]["tlsSettings"]["fingerprint"] for o in out[1]["outbounds"]]
    assert nl == ["chrome", "chrome", "chrome"]
    assert us == ["qq", "android", "android"]


# ── fp_sequencer: РОЛЛИНГ между запросами (start-смещение + consumed) ──
def test_fp_sequencer_start_offset_shifts_sequence():
    # start=3 → начинаем round-robin с позиции 3: qq, android, android, chrome(wrap), ...
    pick = ct.fp_sequencer(_SEQ_RULES, "android", "happ", lambda _k: 3)
    got = [pick(None) for _ in range(4)]
    assert got == ["qq", "android", "android", "chrome"]


def test_fp_sequencer_consumed_counts_fp_bearing_connections():
    pick = ct.fp_sequencer(_SEQ_RULES, "android", "happ")
    pick(None); pick(None); pick(7); pick(None)   # 7 нет в правилах → глоб (ключ 0)  # noqa: E702
    assert pick.consumed == {0: 4}        # 4 подключения прошли через глобальный счётчик
    # нет совпавшего правила (os=ios) → None, счётчик НЕ двигается → consumed пуст
    p2 = ct.fp_sequencer(_SEQ_RULES, "ios", "happ")
    p2(None); p2(None)                                                        # noqa: E702
    assert p2.consumed == {}


def test_fp_sequencer_rolling_across_requests_like_web():
    # Имитация _apply_fp_to_body: _fp_rr держит базу пер-(key,os,app); каждый «запрос»
    # стартует с неё и продвигает на consumed → следующий запрос вращает раскладку дальше.
    rr: dict = {}
    os_, app_ = "android", "happ"

    def one_request(n):
        pick = ct.fp_sequencer(_SEQ_RULES, os_, app_, lambda k: rr.get((k, os_, app_), 0))
        got = [pick(None) for _ in range(n)]
        for key, cnt in pick.consumed.items():
            if cnt:
                rr[(key, os_, app_)] = rr.get((key, os_, app_), 0) + cnt
        return got

    # запрос 1 (6 подключений): 0..5
    assert one_request(6) == ["chrome", "chrome", "chrome", "qq", "android", "android"]
    # запрос 2 (3 подключения): продолжает с позиции 6 → 6,7,8 = chrome, chrome, chrome? нет:
    #   6%6=0 chrome,7%6=1 chrome,8%6=2 chrome — но база сдвинулась ровно на 6 (=суммарный вес),
    #   значит wrap к тем же. Проверяем именно сдвиг базы:
    assert rr[(0, os_, app_)] == 6
    # запрос 2 на 4 подключения со старта 6: позиции 6,7,8,9 → chrome,chrome,chrome,qq
    assert one_request(4) == ["chrome", "chrome", "chrome", "qq"]
    assert rr[(0, os_, app_)] == 10
    # запрос 3 со старта 10: позиции 10,11,12,13 → 10%6=4 android,11%6=5 android,0 chrome,1 chrome
    assert one_request(4) == ["android", "android", "chrome", "chrome"]


def test_conn_display_name():
    assert ct.conn_display_name("[flag-tag] xHTTP", "NL") == "NL xHTTP"
    assert ct.conn_display_name("xHTTP", "NL") == "xHTTP"          # нет плейсхолдера → как есть
    assert ct.conn_display_name("  A   B  ", "") == "A B"          # схлоп пробелов
    assert ct.conn_display_name("[flag-tag] GAMING", "") == "GAMING"   # пустой код → убираем тег


def test_substitute_node_host_sets_externalproxy_remark():
    # conn_remark → externalProxy[].remark (перетирает протухший из шаблона)
    ss = {"network": "ws", "security": "none",
          "wsSettings": {"host": "www.appaz.xyz"},
          "externalProxy": [{"dest": "www.appaz.xyz", "sni": "www.appaz.xyz", "remark": "US-xHTTP"}]}
    out = ct.substitute_node_host(ss, "nl.node.xyz", conn_remark="NL xHTTP")
    assert out["externalProxy"][0]["remark"] == "NL xHTTP"        # перетёрт
    assert out["externalProxy"][0]["dest"] == "nl.node.xyz"       # host тоже подставлен
    # remark ставится ДАЖЕ без node_domain (host не трогаем, remark — да)
    ss2 = {"network": "ws", "externalProxy": [{"remark": "old"}]}
    out2 = ct.substitute_node_host(ss2, "", conn_remark="NL xHTTP")
    assert out2["externalProxy"][0]["remark"] == "NL xHTTP"
    # conn_remark=None → externalProxy.remark не трогаем
    ss3 = {"network": "ws", "externalProxy": [{"remark": "keep"}]}
    assert ct.substitute_node_host(ss3, "n.xyz")["externalProxy"][0]["remark"] == "keep"


def test_build_inbound_add_payload_externalproxy_remark():
    spec = {"protocol": "vless", "port": 10006, "streamSettings": {
        "network": "ws", "externalProxy": [{"remark": "US-xHTTP", "dest": "www.appaz.xyz"}]}}
    p = ct.build_inbound_add_payload(spec, "[flag-tag] xHTTP", 2, "🇳🇱", "NL", node_domain="nl.node.xyz")
    assert _json.loads(p["streamSettings"])["externalProxy"][0]["remark"] == "NL xHTTP"


def test_build_inbound_add_payload_passthrough_reset_and_strip():
    # доп-поля блоба (сброс трафика форка, total/expiryTime) ДОЛЕТАЮТ; панель-генерируемые срезаны
    spec = {"protocol": "vless", "port": 10006, "total": 107374182400, "expiryTime": 123,
            "reset": 5, "resetDay": 1,                       # inbound-level «Сброс трафика» (форк)
            "id": 99, "clientStats": [{"x": 1}], "tag": "inbound-10006", "userId": 7,
            "streamSettings": {"network": "ws"}, "sniffing": {"enabled": True}}
    p = ct.build_inbound_add_payload(spec, "X", 3)
    assert p["reset"] == 5 and p["resetDay"] == 1                # pass-through поля сброса
    assert p["total"] == 107374182400 and p["expiryTime"] == 123  # лимит/срок из шаблона
    assert "id" not in p and "clientStats" not in p and "tag" not in p and "userId" not in p
    assert p["up"] == 0 and p["down"] == 0 and p["enable"] is True
    assert _json.loads(p["settings"])["clients"] == []
    assert _json.loads(p["streamSettings"])["network"] == "ws"
    # allocate (объект) → строка
    p2 = ct.build_inbound_add_payload({"protocol": "vmess", "port": 1, "allocate": {"strategy": "always"}}, "Y", 1)
    assert _json.loads(p2["allocate"])["strategy"] == "always"


# ── Правка подключения в шаблоне (по @tpl): resolve_client_stream / validate ──
def test_resolve_client_stream_modes():
    tcs, ics = '{"network":"ws"}', '{"network":"grpc"}'
    # manual → своя правка (игнор шаблона)
    assert ct.resolve_client_stream("manual", ics, tcs, True) == ics
    assert ct.resolve_client_stream("manual", None, tcs, True) is None
    # template → правка шаблона, но ТОЛЬКО при @tpl
    assert ct.resolve_client_stream("template", ics, tcs, True) == tcs
    assert ct.resolve_client_stream("template", ics, tcs, False) is None
    # default → нода-дефолт, игнор обоих
    assert ct.resolve_client_stream("default", ics, tcs, True) is None


def test_resolve_client_stream_legacy_null_mode():
    tcs, ics = '{"network":"ws"}', '{"network":"grpc"}'
    # NULL/легаси: своя правка приоритетнее шаблона
    assert ct.resolve_client_stream(None, ics, tcs, True) == ics
    # нет своей → наследуем шаблон при @tpl
    assert ct.resolve_client_stream(None, None, tcs, True) == tcs
    # нет @tpl → шаблон не наследуется
    assert ct.resolve_client_stream(None, None, tcs, False) is None
    # ни своей, ни шаблона → дефолт
    assert ct.resolve_client_stream("", "", "", True) is None


def test_resolve_two_inbounds_different_templates_unambiguous():
    # Два инбаунда ОДНОГО транспорта, но РАЗНЫХ шаблонов → каждый свою правку (по @tpl)
    a = ct.resolve_client_stream("template", None, '{"a":1}', True)
    b = ct.resolve_client_stream("template", None, '{"b":2}', True)
    assert a == '{"a":1}' and b == '{"b":2}' and a != b


def test_validate_client_stream_json():
    ok, err, norm = ct.validate_client_stream_json('{"network":"ws", "security":"tls"}')
    assert ok and not err and '"network":"ws"' in norm
    assert ct.validate_client_stream_json("")[0] is True          # пусто = сброс
    assert ct.validate_client_stream_json(None)[0] is True
    assert ct.validate_client_stream_json("не json")[0] is False  # битый JSON
    assert ct.validate_client_stream_json("[1,2]")[0] is False    # не объект
