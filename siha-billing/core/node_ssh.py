"""Forced-command protocol from f2f932e. Destinations require explicit host pins."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

from stores import node_runtime as runtime

log = logging.getLogger(__name__)

# ДОЛЖЕН совпадать с whitelist в imperia/deploy/node-agent.sh
WHITELIST_VERBS: frozenset[str] = frozenset(
    {
        "ping",
        "status",
        "fw-status",
        "migrate-sockets",
        "relay-add-origin",
        "relay-del-origin",
        "create-inbound",
        "origin-add-exit",
        "dump-config",
        "restart-xui",
        "make-lifeline",
        "update-agent",
        "sync-from-cdn",  # Фаза 2 шаблонов: перезапись stream_settings from-cdn по node_stream
        "set-sub-proxy",  # Часть 2: location /<SUB_PATH>/ на origin → proxy на мастер (подписка через CDN)
        "set-panel-proxy",  # panel-over-443: location /<proxy_path>/ на 443 → локальная панель 3x-ui (надёжный путь мастер→панель)
        "set-edge-site",  # Эпик доменов/IP: отдельный nginx server-блок edge-домена + серт → proxy на мастер
        "audit-ssh",  # read-only: эффективный sshd -T (passwordauth/root/port) + конкуренты yes
        "harden-ssh",  # реально отключить вход по паролю (нейтрализовать first-wins yes + verify sshd -T)
        "origin-del-exit",  # снять связь origin↔exit (удалить from-cdn инбаунд + to-exit outbound/routing)
        "list-ips",  # read-only: IP ноды для мульти-IP finalize (ips/taken/free/nginx_ip/egress)
        "set-ingress-ip",  # привязать nginx к IP (ВХОД) неинтерактивно (bind-nginx-ip.sh HTTP_IP=<ip>)
        "set-egress-ip",  # единый ВЫХОДНОЙ IP (set-egress-ip.sh EGRESS=<ip>, src у default-route)
        "egress-gw",  # НА БЕКЕ: IPIP-шлюз egress (MASQUERADE + ufw-lockdown)
        "egress-via",  # НА EXIT: egress клиентов → IPIP → бек (connmark + policy-route)
        "install-egress-key",  # положить egress-приватный ключ на EXIT (чтобы exit ходил SSH на беки)
        "egress-setup-bek",  # НА EXIT: прокинуть egress-gw на бек по egress-ключу (мастер→exit→бек)
        "unhide-inbounds",  # сделать все инбаунды видимыми в панели (user_id→админ; баг «id 1 скрыт»)
        "net-stabilize",  # стабилизация сети ноды против «шумных соседей» (пин шлюза + neigh-лимиты + swap)
        "net-stabilize-bek",  # НА EXIT: прогнать net-stabilize на беке по egress-ключу (мастер→exit→бек)
        "update-agent-bek",  # НА EXIT: обновить node-agent на беке — РЕЛЕЙ БАЙТОВ (exit пакует свой deploy/ → recv-agent на беке, без HTTP)
    }
)


class NodeSSHError(Exception):
    """Ошибка построения команды / доступа (не сетевая — те кладём в NodeResult.error)."""


@dataclass
class NodeResult:
    ok: bool
    exit_status: int = -1
    data: dict = field(default_factory=dict)
    error: str | None = None
    stdout: str = ""


def build_command(verb: str, args: list[str] | None = None) -> str:
    """«<verb> <args…>» для SSH_ORIGINAL_COMMAND. Валидирует verb по whitelist и
    запрещает переводы строк / NUL в аргументах (single-line команда, защита от
    инъекции доп. команд)."""
    if verb not in WHITELIST_VERBS:
        raise NodeSSHError(f"verb не в whitelist: {verb!r}")
    parts = [verb]
    for a in args or []:
        s = str(a)
        if any(c in s for c in ("\n", "\r", "\0")):
            raise NodeSSHError("аргумент содержит управляющий символ")
        parts.append(s)
    return " ".join(parts)


def parse_result(stdout: str) -> dict:
    """Последняя непустая строка вывода обёртки — JSON {ok, verb, msg, …}.
    Пусто → {ok:False,'empty output'}; нераспарсиваемо → {ok:False,'unparseable',raw}."""
    line = ""
    for ln in (stdout or "").splitlines():
        if ln.strip():
            line = ln.strip()
    if not line:
        return {"ok": False, "msg": "empty output"}
    try:
        d = json.loads(line)
    except (ValueError, TypeError):
        return {"ok": False, "msg": "unparseable", "raw": line}
    if not isinstance(d, dict):
        return {"ok": False, "msg": "non-object JSON", "raw": line}
    d.setdefault("ok", False)
    return d


_locks: dict[int, asyncio.Lock] = {}


def _lock_for(server_id: int) -> asyncio.Lock:
    lk = _locks.get(server_id)
    if lk is None:
        lk = _locks[server_id] = asyncio.Lock()
    return lk


# Транзиентные (ретраебельные) vs фатальные SSH-ошибки. Имена — чтобы не тянуть
# asyncssh в модуль (ленивый импорт). ConnectionRefused/Reset/Timeout — подклассы OSError.
_FATAL_SSH_ERR_NAMES: frozenset[str] = frozenset(
    {
        "PermissionDenied",
        "KeyImportError",
        "KeyExchangeFailed",
        "NodeSSHError",
    }
)
_TRANSIENT_SSH_ERR_NAMES: frozenset[str] = frozenset(
    {
        "ConnectionLost",
        "DisconnectError",
        "ChannelOpenError",
        "ProtocolError",
    }
)


def _is_transient_ssh_error(exc: BaseException) -> bool:
    """True — сетевой/транзиентный сбой СОЕДИНЕНИЯ (есть смысл ретраить: нода на секунды
    огрызается — рестарт x-ui грузит мелкий VPS, окно недоступности). False — фатальные
    (auth/ключ) и логические. `ConnectionRefusedError`/`ConnectionResetError`/`TimeoutError`
    (в т.ч. от `asyncio.timeout`) — подклассы OSError. Чистая, тестируемая."""
    name = type(exc).__name__
    if name in _FATAL_SSH_ERR_NAMES:
        return False
    if isinstance(exc, OSError):
        return True
    return name in _TRANSIENT_SSH_ERR_NAMES


def _retry_delay(attempt: int, backoff_ms: int) -> float:
    """Линейный backoff перед попыткой №(attempt+1): 1×,2×,3×… от базы (сек)."""
    return max(0.0, int(backoff_ms)) / 1000.0 * (attempt + 1)


import base64
import re
from pathlib import Path


@dataclass(frozen=True)
class Binding:
    """Only provisioning can install a binding. Every endpoint field must still match."""

    origin: str
    host: str
    port: int
    user: str
    profile: str
    key: Path
    known_hosts: Path
    release: str
    backs: frozenset[tuple[str, int]] = frozenset()

    def matches(self, s):
        return (
            self.origin == s.get("origin", "")
            and self.host == (s.get("ssh_host") or s["host"])
            and self.port == (s.get("ssh_port") or 22)
            and self.user == s.get("ssh_user", "imperia-agent")
            and self.profile == s.get("agent_profile", "default")
            and self.key.is_absolute()
            and self.known_hosts.is_absolute()
        )

    async def execute(self, command, timeout):
        import asyncssh

        async with asyncssh.connect(
            self.host,
            port=self.port,
            username=self.user,
            config=None,
            agent_path=None,
            preferred_auth="publickey",
            known_hosts=str(self.known_hosts),
            client_keys=[str(self.key)],
            connect_timeout=5,
        ) as connection:
            result = await connection.run(command, check=False, timeout=timeout)
            data = parse_result(result.stdout)
            ok = result.exit_status == 0 and data.get("ok") is True
            # Neither secrets nor raw SSH responses leave the transport boundary.
            data.pop("raw", None)
            data["msg"] = "OK" if ok else "Агент отклонил действие"
            return NodeResult(ok, result.exit_status, data, None if ok else "agent_failed")


def simulate(ctx, server, verb, args, spec):
    key = abs(server["id"])
    row = ctx.nodes[key]
    state = row["state"]
    data = {"ok": True, "msg": "Имитатор"}
    if verb == "dump-config":
        links = state.get("links", {})
        data.update(
            remarks=[f"Exit | #{i}" for i in links],
            to_exit_addrs=links,
            vision={"remark": "from-origin-vision"} if state.get("vision") else None,
        )
    elif verb in ("status", "list-ips", "fw-status", "ping", "audit-ssh"):
        addresses = runtime.resolve(row["host"]) + [
            d["host"] for d in row["domains"] if d["enabled"]
        ]
        data.update(
            ips=addresses,
            free=addresses,
            nginx_ip=state.get("set-ingress-ip"),
            egress=state.get("set-egress-ip"),
            agent="simulation",
            xui="active",
            **state,
        )
    elif not spec.get("dry_run") and verb != "install-egress-key":
        ctx.dirty.add(key)
        if verb == "create-inbound":
            state["vision"] = True
        elif verb == "origin-add-exit":
            target = ctx.nodes[spec["exit_id"]]
            state.setdefault("links", {})[str(target["id"])] = (
                target["client_host"] or target["host"]
            )
        elif verb == "origin-del-exit":
            state.setdefault("links", {}).pop(str(spec["exit_id"]), None)
        elif verb == "restart-xui":
            state["restarts"] = state.get("restarts", 0) + 1
        elif verb in ("relay-add-origin", "relay-del-origin"):
            ips = set(state.get("relay", []))
            (ips.add if verb == "relay-add-origin" else ips.discard)(args[0])
            state["relay"] = sorted(ips)
        elif verb == "sync-from-cdn":
            state["sync-from-cdn"] = True
        else:
            state[verb] = spec.get("ip", not spec.get("remove"))
    return NodeResult(True, 0, data)


async def run(server, verb, *args, timeout=None):
    ctx = runtime.current.get()
    if not ctx or not server:
        return NodeResult(False, error="isolated")
    cmd = build_command(verb, args)
    spec = {}
    if args and verb not in ("update-agent", "relay-add-origin", "relay-del-origin"):
        spec = json.loads(base64.b64decode(args[0], validate=True))
    if not re.fullmatch(r"[a-zA-Z0-9._+/:= -]+", cmd):
        raise NodeSSHError("Invalid command encoding")
    if ctx.simulated:
        return simulate(ctx, server, verb, args, spec)
    binding = getattr(ctx.operator, "ssh", {}).get(server["id"])
    if not binding or not binding.matches(server):
        return NodeResult(False, error="isolated")
    if verb == "update-agent" and args != (binding.release,):
        return NodeResult(False, error="release_mismatch")
    if verb.endswith("-bek") and (spec["bek_host"], spec["bek_ssh_port"]) not in binding.backs:
        return NodeResult(False, error="isolated")
    async with _lock_for(server["id"]), ctx.gate:
        for attempt in range(3):
            try:
                return await binding.execute(cmd, timeout or runtime.config.NODE_SSH_TIMEOUT)
            except Exception as exc:
                if attempt == 2 or not _is_transient_ssh_error(exc):
                    return NodeResult(False, error="ssh_failed")
                await asyncio.sleep(_retry_delay(attempt, 300))
