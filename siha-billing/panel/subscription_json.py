"""Fetch the JSON endpoint of each provisioned 3x-ui client and build fresh Xray profiles."""
import asyncio
from dataclasses import dataclass, field
import json
import logging
import re
from uuid import UUID

import httpx
from panel import pool_json

JSON_PATH = "/json/"
PROBE_URL = "https://test.klac.website/"
MAX_BYTES = 1024 * 1024
MAX_PROXIES = 64
REQUEST_SECONDS = 4.0
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Source:
    """Trusted node inventory and current device credentials, never request parameters."""
    node: str
    label: str
    origin: str
    sub_id: str = field(repr=False)
    client_uuid: UUID = field(repr=False)
    password: str | None = field(default=None, repr=False)
    node_id: int = 0
    profile: dict = field(default_factory=dict,repr=False,hash=False)
    pool: dict = field(default_factory=dict,repr=False,hash=False)
    versions: tuple = ()

    def __post_init__(self):
        url = httpx.URL(self.origin)
        if (url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/"
                or url.fragment or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", self.sub_id)):
            raise ValueError("Invalid 3x-ui subscription endpoint")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.node) or not self.label.strip():
            raise ValueError("Invalid node identity")

    @property
    def url(self) -> str:
        return self.origin.rstrip("/") + JSON_PATH + self.sub_id


def _endpoint_valid(endpoint):
    host, port = endpoint.get("address"), endpoint.get("port")
    return (isinstance(host, str) and 0 < len(host) <= 255 and not re.search(r"[\s/\\@]", host)
            and type(port) is int and 0 < port <= 65535)


def _matches_client(protocol: str, settings: dict, source: Source) -> bool:
    # Depending on panel version, settings can be flat or contain vnext/servers.
    if protocol in ("vless", "vmess"):
        if "servers" in settings:
            return False
        credentials = settings
        if "vnext" in settings:
            servers = settings["vnext"]
            if not isinstance(servers, list) or len(servers) != 1 or "id" in settings:
                return False
            endpoint = servers[0]
            if not isinstance(endpoint, dict) or not _endpoint_valid(endpoint):
                return False
            users = endpoint.get("users")
            if not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict):
                return False
            credentials = users[0]
        elif not _endpoint_valid(settings):
            return False
        return credentials.get("id") == str(source.client_uuid)
    if protocol in ("trojan", "shadowsocks","hysteria","hysteria2") and source.password:
        servers = settings.get("servers", [settings])
        if not isinstance(servers, list) or len(servers) != 1 or not isinstance(servers[0], dict):
            return False
        endpoint = servers[0]
        return _endpoint_valid(endpoint) and (endpoint.get("password") or endpoint.get("auth")) == source.password
    return False


def _reject_constant(_):
    raise ValueError("Invalid JSON number")


def extract_proxies(payload: bytes, source: Source) -> list[dict]:
    """Accept only current-device proxy outbounds. Drop the panel's routing and service config."""
    if len(payload) > MAX_BYTES:
        raise ValueError("Oversized subscription")
    data = json.loads(payload.decode("utf-8-sig"), parse_constant=_reject_constant)
    configs = data if isinstance(data, list) else [data]
    proxies = []
    seen = set()
    for config in configs:
        if not isinstance(config, dict) or not isinstance(config.get("outbounds"), list):
            continue
        for outbound in config["outbounds"]:
            if not isinstance(outbound, dict):
                continue
            tag = outbound.get("tag")
            if not isinstance(tag, str) or not re.fullmatch(r"proxy(?:[-_].+)?", tag):
                continue
            proto, settings = outbound.get("protocol"), outbound.get("settings")
            if not isinstance(settings, dict) or not _matches_client(proto, settings, source):
                continue
            if any(outbound.get(k) is not None and not isinstance(outbound[k], dict)
                   for k in ("streamSettings", "mux")):
                continue
            # A chained proxy or dialer would refer to a tag outside the rebuilt profile.
            sockopt = (outbound.get("streamSettings") or {}).get("sockopt") or {}
            if outbound.get("proxySettings") or not isinstance(sockopt, dict) or sockopt.get("dialerProxy"):
                continue
            clean = {k: outbound[k] for k in ("protocol", "settings", "streamSettings", "mux")
                     if outbound.get(k) is not None}
            canonical = json.dumps(clean, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
            if canonical in seen:
                continue
            if len(proxies) >= MAX_PROXIES:
                raise ValueError("Too many proxy outbounds")
            seen.add(canonical)
            clean["tag"] = f"proxy-{source.node}-{len(proxies) + 1}"
            if source.profile and type(config.get("inboundId")) is int:
                clean["_inbound"]=config["inboundId"]
            proxies.append(clean)
    return pool_json.choose(source,proxies) if source.profile or source.pool else proxies


def _profile(label, proxies, *, auto=False):
    profile = {
        "remarks": label,
        "log": {"loglevel": "warning"},
        "inbounds": [{"tag": "socks", "listen": "127.0.0.1", "port": 10808,
                      "protocol": "socks", "settings": {"udp": True}}],
        "outbounds": proxies,
    }
    # Multiple transports within a manual profile must stay on the selected node.
    if auto or len(proxies) > 1:
        profile["observatory"] = {
            "subjectSelector": ["proxy-"], "probeUrl": PROBE_URL,
            "probeInterval": "1m", "enableConcurrency": True,
        }
        profile["routing"] = {
            "balancers": [{"tag": "best", "selector": ["proxy-"],
                           "strategy": {"type": "leastPing"}}],
            "rules": [{"type": "field", "network": "tcp,udp", "balancerTag": "best"}],
        }
    return profile


async def _fetch(transport, source: Source, gate) -> list[dict]:
    try:
        async with gate, asyncio.timeout(REQUEST_SECONDS):
            # Direct transport avoids redirects, environment proxies, cookies and URL access logs.
            request = httpx.Request("GET", source.url, headers={
                "Accept": "application/json", "Accept-Encoding": "identity",
                "Cache-Control": "no-cache",
            })
            response = await transport.handle_async_request(request)
            try:
                if response.status_code != 200 or response.headers.get("content-encoding", "identity") != "identity":
                    return []
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_BYTES:
                        return []
                    body.extend(chunk)
                return extract_proxies(bytes(body), source)
            finally:
                await response.aclose()
    except (httpx.HTTPError, OSError, TimeoutError, ValueError, RecursionError, TypeError, AttributeError, KeyError) as exc:
        log.warning("JSON subscription skipped for %s (%s)", source.node, type(exc).__name__)
        return []


async def aggregate(sources: list[Source], *, transport: httpx.AsyncBaseTransport | None = None):
    """Fetch every source on every request. Preserve assignment order across concurrent reads."""
    if not sources:
        return []
    if len({s.node for s in sources}) != len(sources):
        raise ValueError("Node IDs must be unique")
    gate = asyncio.Semaphore(8)
    async with transport or httpx.AsyncHTTPTransport(trust_env=False, retries=0) as client:
        groups = await asyncio.gather(*(_fetch(client, s, gate) for s in sources))
    all_proxies = [out for group in groups for out in group]
    if not all_proxies:
        return []
    profiles = [_profile("Автовыбор", all_proxies, auto=True)]
    for source, proxies in zip(sources, groups, strict=True):
        if proxies:
            profiles.append(pool_json.manual(_profile(source.label, proxies),source))
    return profiles
