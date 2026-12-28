"""Strict contracts for the operator's registry. No user-supplied commands or SSH keys."""

import ipaddress
import json
import re
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator

from core.cabinet import Input, RecordID

Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Text = Annotated[str, Field(max_length=255, pattern=r"^[^\x00-\x1f]*$")]
Host = Annotated[str, Field(max_length=253)]


def validate_host(value):
    value = value.strip().lower()
    if not value:
        return ""
    try:
        ip = ipaddress.IPv4Address(value)
    except ValueError:
        if not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value
        ) or value.endswith((".localhost", ".local", ".internal")):
            raise ValueError("Invalid host") from None
    else:
        if not ip.is_global or ip.is_multicast:
            raise ValueError("Public IP required")
    return value


def bounded(value):
    payload = json.dumps(value, allow_nan=False)
    if len(payload) > 131072 or "\\u0000" in payload:
        raise ValueError("Invalid JSON")
    return value


class Domain(Input):
    host: Host = Field(min_length=1)
    port: Port | None = None
    label: Text = ""
    enabled: bool = True
    _host = field_validator("host")(validate_host)


class Inbound(Input):
    id: RecordID
    remark: Text = ""
    protocol: Text = "vless"
    network: Text = "tcp"
    domain: Host = ""
    port: Port | None = None
    url_params: dict = Field(default_factory=dict)
    client_stream_mode: Literal["", "template", "manual", "default"] = ""
    template_id: RecordID | None = None
    security: Text = ""
    panel_port: Port | None = None
    client_stream: dict = Field(default_factory=dict)
    port_hop: Text = ""
    hop_interval: Text = ""
    enabled: bool = True
    _host = field_validator("domain")(validate_host)

    @field_validator("client_stream")
    @classmethod
    def safe_stream(cls, value):
        from stores.conn_templates import client_only

        if "streamSettings" in value or "protocol" in value:
            if "streamSettings" not in value:
                raise ValueError("Missing client stream")
            value = value["streamSettings"]
        return client_only(value)


class Profile(Input):
    display_name: Text = ""
    scheme: Literal["https", "http"] = "https"
    host: Host = ""
    port: Port = 2053
    client_host: Host = ""
    base_path: str = Field(default="", max_length=255, pattern=r"^[/a-zA-Z0-9_-]*$")
    auth_type: Literal["login", "token"] = "login"
    login: Text = "admin"
    password: SecretStr | None = Field(default=None, max_length=4096)
    api_token: SecretStr | None = Field(default=None, max_length=4096)
    clear_credentials: bool = False
    is_origin: bool = False
    auto_suffix: Text = ""
    ssh_host: Host = ""
    ssh_port: Port | None = None
    ssh_user: str = Field(default="imperia-agent", pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    agent_profile: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    bek_name: Text = ""
    bek_host: Host = ""
    bek_ssh_port: Port | None = None
    via_exit: bool = True
    front_ip: Host = ""
    front_domain: Host = ""
    all_exits: bool = True
    domains: list[Domain] = Field(default_factory=list, max_length=256)
    inbounds: list[Inbound] = Field(default_factory=list, max_length=512)
    _hosts = field_validator(
        "host", "client_host", "ssh_host", "bek_host", "front_ip", "front_domain"
    )(validate_host)

    def public(self):
        return bounded(self.model_dump(exclude={"password", "api_token", "clear_credentials"}))

    @model_validator(mode="after")
    def consistent(self):
        if self.is_origin and self.bek_host:
            raise ValueError("Back belongs to an exit")
        if self.bek_host and self.bek_host in {self.host, self.ssh_host}:
            raise ValueError("Back must be distinct")
        if (
            self.api_token
            and self.auth_type != "token"
            or self.password
            and self.auth_type != "login"
        ):
            raise ValueError("Unexpected credential")
        if len({r.id for r in self.inbounds}) != len(self.inbounds):
            raise ValueError("Duplicate inbound")
        if len({(d.host, d.port) for d in self.domains}) != len(self.domains) or any(
            not d.host for d in self.domains
        ):
            raise ValueError("Invalid domains")
        return self


class Connection(Input):
    server_id: RecordID
    conn_type: Text
    conn_type2: Text = ""
    display_name: Text = ""
    sort_order: int = Field(default=0, ge=-100000, le=100000)
    enabled: bool = True


class PoolSettings(Input):
    description: Text = ""
    pool_kind: Literal["server", "connection", "split", "lifeline"] = "server"
    lifeline_enabled: bool = Field(default=False, strict=True)
    routing_ref: Text = ""
    balancer_strategy: Literal["", "leastPing", "leastLoad", "roundRobin", "random"] = ""
    observatory_interval: Text = ""
    observatory_interval_happ: Text = ""
    observatory_timeout: Text = ""
    policy_uplink_only: int | None = Field(default=None, ge=0, le=86400)
    policy_downlink_only: int | None = Field(default=None, ge=0, le=86400)
    inbound_protocol: Literal["", "mixed", "socks", "http"] = ""
    container_json: dict = Field(default_factory=dict)
    sort_order: int = Field(default=0, ge=-100000, le=100000)
    split_primary: Text = ""
    connections: list[Connection] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def validate_pool(self):
        from stores.pool_overrides import valid_conn_type

        if (
            self.split_primary
            and self.split_primary not in {"tcp", "udp"}
            and not valid_conn_type(self.split_primary)
        ):
            raise ValueError("Invalid split primary")
        if self.lifeline_enabled and self.pool_kind != "lifeline":
            raise ValueError("Lifeline must be isolated")
        for c in self.connections:
            if self.pool_kind == "lifeline" and c.conn_type not in {"", "vless-ws"}:
                raise ValueError("Use the dedicated WebSocket listener")
            if (
                not valid_conn_type(c.conn_type)
                or self.pool_kind == "split"
                and not valid_conn_type(c.conn_type2)
            ):
                raise ValueError("Unknown connection type")
        bounded(self.model_dump())
        return self
