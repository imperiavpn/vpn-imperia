"""Pool transport selection for authenticated JSON outbounds. No parsing or synthesis of URI links."""

import copy
from copy import deepcopy
from random import Random

from stores.conn_templates import template_id_from_remark
from stores.pool_overrides import pick_pool_connection, split_pair, split_primary_is_udp


def kind(proxy):
    stream = proxy.get("streamSettings") or {}
    if proxy["protocol"] in ("hysteria", "hysteria2"):
        return "hysteria"
    if proxy["protocol"] == "vless" and stream.get("security") == "reality":
        return "vless-reality"
    network = stream.get("network", "tcp")
    return proxy["protocol"] + "-" + {"raw": "tcp", "splithttp": "xhttp"}.get(network, network)


def merge_client_stream_override(base_ss: dict, override_ss: dict) -> dict:
    """Применить ПОЛНЫЙ клиентский streamSettings-оверрайд инбаунда (`override_ss`,
    то, что владелец правит в карточке инбаунда) поверх вычисленного из ноды
    `base_ss`.

    Оверрайд берётся ВЕРБАТИМ — владелец задаёт клиентские поля как есть
    (fingerprint/alpn/xhttp-keepalive/mux/multiMode/sockopt и т.п.), — НО
    ИДЕНТИЧНОСТЬ подключения всегда берётся из `base_ss`: транспорт (`network`),
    безопасность (`security`) и привязанные к ноде/домену поля (host/serverName/
    path/serviceName + reality-ключи). Иначе правка клиентских полей заморозила бы
    host/путь (рукопожатие рвётся при смене домена инбаунда) или сменила бы
    транспорт в обход ноды. Пустой/битый оверрайд → копия base. Чистая, тест=бой."""
    if not isinstance(override_ss, dict) or not override_ss:
        return copy.deepcopy(base_ss if isinstance(base_ss, dict) else {})
    base = base_ss if isinstance(base_ss, dict) else {}
    res = copy.deepcopy(override_ss)
    network = base.get("network") or res.get("network") or "tcp"
    security = base.get("security") or res.get("security") or "none"
    res["network"] = network
    res["security"] = security

    # Безопасность: serverName / reality-ключи — ВСЕГДА из ноды.
    if security == "tls":
        b = base.get("tlsSettings") or {}
        t = res.get("tlsSettings")
        if not isinstance(t, dict):
            t = {}
            res["tlsSettings"] = t
        # serverName — ИДЕНТИЧНОСТЬ ноды: ВСЕГДА из базы (ни ручная правка, ни превью НЕ
        # переопределяют SNI — иначе заморозит домен и порвёт рукопожатие при его смене).
        if b.get("serverName") is not None:
            t["serverName"] = b["serverName"]
        # fingerprint / alpn — КЛИЕНТСКИЕ: правка владельца важнее; пусто у него → из базы.
        for k in ("fingerprint", "alpn"):
            if not t.get(k) and b.get(k) is not None:
                t[k] = b[k]
    elif security == "reality":
        b = base.get("realitySettings") or {}
        t = res.get("realitySettings")
        if not isinstance(t, dict):
            t = {}
            res["realitySettings"] = t
        for k in ("serverName", "publicKey", "shortId"):
            if b.get(k) is not None:
                t[k] = b[k]
    else:  # security=none → чистим settings безопасности
        res.pop("tlsSettings", None)
        res.pop("realitySettings", None)

    # finalmask — настройка НОДЫ (маска/обфускация): правка владельца важнее, но если
    # он её не задал, маска ноды НЕ теряется (как fingerprint/alpn выше).
    if res.get("finalmask") in (None, {}, []) and base.get("finalmask"):
        res["finalmask"] = copy.deepcopy(base["finalmask"])

    # Транспорт: host / path / serviceName — ВСЕГДА из ноды.
    if network == "ws":
        b = base.get("wsSettings") or {}
        t = res.get("wsSettings")
        if not isinstance(t, dict):
            t = {}
            res["wsSettings"] = t
        if "path" in b:
            t["path"] = b["path"]
        bh = (b.get("headers") or {}).get("Host")
        if bh:
            h = t.get("headers")
            if not isinstance(h, dict):
                h = {}
                t["headers"] = h
            h["Host"] = bh
    elif network == "grpc":
        b = base.get("grpcSettings") or {}
        t = res.get("grpcSettings")
        if not isinstance(t, dict):
            t = {}
            res["grpcSettings"] = t
        if "serviceName" in b:
            t["serviceName"] = b["serviceName"]
    elif network == "xhttp":
        b = base.get("xhttpSettings") or {}
        t = res.get("xhttpSettings")
        if not isinstance(t, dict):
            t = {}
            res["xhttpSettings"] = t
        if "path" in b:
            t["path"] = b["path"]
        if b.get("host"):
            t["host"] = b["host"]
    elif network == "hysteria":
        # Идентичность ноды: auth (пароль) + version в hysteriaSettings и salamander-обфускация
        # (finalmask) — клиент ОБЯЗАН совпадать с нодой, иначе рукопожатие рвётся. serverName
        # форсится в блоке security==tls выше. Клиентское (udpIdleTimeout/fingerprint/
        # allowInsecure и т.п.) — из правки владельца. ⚠️ auth в превью = плейсхолдер-UUID,
        # поэтому форс из ноды КРИТИЧЕН (иначе уйдёт фейковый пароль).
        b = base.get("hysteriaSettings") or {}
        t = res.get("hysteriaSettings")
        if not isinstance(t, dict):
            t = {}
            res["hysteriaSettings"] = t
        for k in ("auth", "version"):
            if b.get(k) is not None:
                t[k] = b[k]
        if base.get("finalmask") is not None:
            res["finalmask"] = copy.deepcopy(base["finalmask"])
        else:
            res.pop("finalmask", None)
    return res


def apply_node(proxy, settings):
    endpoint = proxy["settings"]
    endpoint = (endpoint.get("vnext") or endpoint.get("servers") or [endpoint])[0]
    domain = settings.get("client_host")
    override = next(
        (
            r
            for r in settings.get("inbounds", [])
            if r.get("protocol") == proxy["protocol"]
            and r.get("network") == proxy.get("streamSettings", {}).get("network", "tcp")
            and (
                r.get("id") == proxy.get("_inbound")
                if proxy.get("_inbound")
                else r.get("panel_port") in (None, endpoint["port"])
            )
        ),
        {},
    )
    if settings.get("is_origin"):
        # Only linked paths may leave a bridge. A panel inbound ID need not equal the exit ID.
        path = proxy.get("streamSettings", {}).get("xhttpSettings", {}).get("path")
        if path not in {f"/exit-{k}" for k in settings.get("active_exits", [])}:
            return False
    if not override.get("enabled", True):
        return False
    if override.get("domain"):
        domain = override["domain"]
    if domain:
        endpoint["address"] = domain
    if override.get("port"):
        endpoint["port"] = override["port"]
    tid = str(
        override.get("template_id")
        or template_id_from_remark(override.get("remark"))
        or (settings.get("bridge_template") if settings.get("is_origin") else None)
        or 0
    )
    tpl = settings.get("templates", {}).get(tid, {}).get("stream")
    mode = override.get("client_stream_mode")
    custom = override.get("client_stream")
    choice = {"manual": custom, "template": tpl, "default": None}.get(mode, custom or tpl)
    base = proxy.get("streamSettings") or {}
    if (
        choice
        and choice is custom
        and choice.get("network") not in (None, base.get("network", "tcp"))
    ):
        choice = None
    stream = merge_client_stream_override(base, choice)
    for key, value in override.get("url_params", {}).items():
        if key in {"sni", "fp", "alpn"}:
            security = stream.get("security", "tls")
            stream.setdefault(security + "Settings", {})[
                {"sni": "serverName", "fp": "fingerprint"}.get(key, key)
            ] = value
        if key in {"path", "host", "mode", "serviceName"}:
            stream.setdefault(stream.get("network", "tcp") + "Settings", {})[key] = value
    if override.get("port_hop"):
        stream.setdefault("finalmask", {}).setdefault("quicParams", {})["udpHop"] = {
            "ports": override["port_hop"],
            "interval": override.get("hop_interval") or "30s",
        }
    if settings.get("is_origin"):
        stream["network"] = "xhttp"
        stream.setdefault("xhttpSettings", {})["path"] = path
    fps = settings.get("fingerprints", {})
    fp = fps.get(tid) or fps.get("0")
    security = stream.get("security")
    if fp and security in {"tls", "reality"}:
        stream.setdefault(security + "Settings", {})["fingerprint"] = fp
    if stream:
        proxy["streamSettings"] = stream
    return True


def choose(source, proxies):
    settings = source.pool
    candidates = [p for p in proxies if apply_node(p, source.profile)]
    for p in candidates:
        p.pop("_inbound", None)
    if not candidates or settings.get("pool_kind", "server") == "server":
        return candidates
    connections = [c for c in settings.get("connections", []) if c.get("enabled", True)]
    selected = pick_pool_connection(connections, source.node_id, Random(source.client_uuid.int))
    if not selected:
        return []
    udp, tcp = split_pair(selected)

    def match(name):
        return next((p for p in candidates if not name or kind(p) == name), None)

    first, second = match(udp), match(tcp)
    if settings.get("pool_kind") == "split":
        if not first or not second:
            return []
        if first is second:
            return [first]
        return (
            [first, second]
            if split_primary_is_udp(udp, tcp, settings.get("split_primary", ""))
            else [second, first]
        )
    return [first] if first else []


def merge(base, patch):
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            merge(base[key], val)
        else:
            base[key] = deepcopy(val)


def manual(profile, source):
    pool = source.pool
    if not pool:
        return profile
    for key, val in pool.get("container_json", {}).items():
        if key in {"dns", "log", "policy", "stats", "metrics", "remarks"}:
            merge(profile, {key: val})
        if key == "sniffing" and isinstance(val, dict):
            profile["inbounds"][0]["sniffing"] = deepcopy(val)
        if (
            key == "inbounds"
            and isinstance(val, list)
            and val
            and isinstance(val[0], dict)
            and "sniffing" in val[0]
        ):
            profile["inbounds"][0]["sniffing"] = deepcopy(val[0]["sniffing"])
    proxies = profile["outbounds"]
    if pool.get("pool_kind") != "server":
        picked = pick_pool_connection(
            [c for c in pool.get("connections", []) if c.get("enabled", True)],
            source.node_id,
            Random(source.client_uuid.int),
        )
        if picked and picked.get("display_name"):
            profile["remarks"] = picked["display_name"]
    if pool.get("inbound_protocol") in {"http", "socks", "mixed"}:
        profile["inbounds"][0]["protocol"] = pool["inbound_protocol"]
        if pool["inbound_protocol"] == "http":
            profile["inbounds"][0]["settings"].pop("udp", None)
    for field, name in (
        ("policy_uplink_only", "uplinkOnly"),
        ("policy_downlink_only", "downlinkOnly"),
    ):
        if pool.get(field) is not None:
            profile.setdefault("policy", {}).setdefault("levels", {}).setdefault("0", {})[name] = (
                pool[field]
            )
    if pool.get("pool_kind") == "split" and len(proxies) == 2:
        conn = pick_pool_connection(
            [c for c in pool.get("connections", []) if c.get("enabled", True)],
            source.node_id,
            Random(source.client_uuid.int),
        )
        udp_first = split_primary_is_udp(*split_pair(conn), pool.get("split_primary", ""))
        rules = [
            {"type": "field", "network": net, "outboundTag": proxy["tag"]}
            for net, proxy in zip(
                ("udp", "tcp") if udp_first else ("tcp", "udp"), proxies, strict=True
            )
        ]
        profile["routing"] = {"rules": rules}
        profile.pop("observatory", None)
    elif "observatory" in profile:
        if pool.get("balancer_strategy"):
            profile["routing"]["balancers"][0]["strategy"]["type"] = pool["balancer_strategy"]
        if pool.get("observatory_interval"):
            profile["observatory"]["probeInterval"] = pool["observatory_interval"]
        if pool.get("observatory_timeout"):
            profile["observatory"]["probeTimeout"] = pool["observatory_timeout"]
    extra = pool.get("routing", {}).get("rules")
    if isinstance(extra, list) and extra:
        profile.setdefault("routing", {}).setdefault("rules", [])[:0] = extra
    return profile
