"""Private, read-only service profiles. Only the broker opens the owner directory.

Linux SO_PEERCRED and the systemd cgroup determine the projection. No client
chooses a role, file or integration. No plaintext credentials are written.
"""
import asyncio
import contextvars
import hashlib
import json
import logging
import os
from pathlib import Path
import socket
import struct
import time
from contextlib import contextmanager

log = logging.getLogger(__name__)
SOCKET = "/run/imperia-integrations/services.sock"
FIELDS = {
    "bot": ("BOT_TOKEN",),
    "rapira": (),
    "turnstile": ("TURNSTILE_SITE","TURNSTILE_SECRET"),
    "resend": ("SMTP_FROM", "RESEND_API_KEY"),
    "google": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
    "lava": ("LAVA_SHOP_ID", "LAVA_SECRET_KEY", "LAVA_WEBHOOK_SECRET"),
    "platega": ("PLATEGA_MERCHANT_ID", "PLATEGA_API_KEY"),
    "install-proxy": ("PROXY_LOGIN", "PROXY_PASSWORD"),
}
KEYS = {key for fields in FIELDS.values() for key in fields}
ROLES = {
    "imperia-client.service": tuple(FIELDS),
    "imperia-bot.service": ("bot", "lava", "platega", "install-proxy"),
    "imperia-notices.service": ("bot", "install-proxy", "rapira"),
    "imperia-billing.service": ("lava", "platega", "install-proxy"),
}
_current = {}
_last = 0.0
_context = contextvars.ContextVar("runtime_services", default=None)


def managed():
    return os.environ.get("IMPERIA_RUNTIME_SERVICES") == "1"


def snapshot():
    pinned = _context.get()
    if pinned is not None:
        return pinned
    if managed() and time.monotonic() - _last > 12:
        return {}
    return _current


@contextmanager
def pin():
    token = _context.set(snapshot())
    try:
        yield
    finally:
        _context.reset(token)


def setting(name):
    for profile in snapshot().values():
        if name in profile["values"]:
            return profile["values"][name]
    return ""


def profile(kind):
    return snapshot().get(kind, {})


def load_profiles(previous):
    from core import owner, service_creds, service_routes
    with owner.db() as c:
        c.execute("BEGIN")
        rows = [(r["kind"], r["data"], service_routes.route(r["kind"], c))
                for r in c.execute("SELECT kind,data FROM integrations WHERE enabled=1")
                if r["kind"] in FIELDS]
        rapira = service_routes.route("rapira", c)
    result = {"rapira": dict(values={}, route=rapira, revision="")}
    if not any(k=="turnstile" for k,_,_ in rows):
        result["turnstile"]=dict(disabled=True,values={},revision="")
    for kind, blob, route in rows:
        try:
            rev = hashlib.sha256(blob).hexdigest()
            cached = previous.get(kind)
            if cached and cached["revision"] == rev:
                values = cached["values"]
            else:
                record = json.loads(blob)
                if record["version"] != 2:
                    raise ValueError("Unexpected profile version")
                values = {}
                for key in FIELDS[kind]:
                    if key in ("SMTP_FROM", "PROXY_LOGIN","TURNSTILE_SITE"):
                        value = record["values"][key]
                    else:
                        value = service_creds.read(kind, key, record["credentials"][key])
                    if not isinstance(value, str) or not value:
                        raise ValueError("Missing profile field")
                    values[key] = value
            result[kind] = dict(values=values, route=route, revision=rev)
        except Exception as exc:
            log.error("Unavailable integration kind=%s error=%s", kind, type(exc).__name__)
    return result


def project(profiles, unit):
    return {k: profiles[k] for k in ROLES[unit] if k in profiles}


def peer_unit(sock):
    pid, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid() or pid <= 0:
        raise PermissionError()
    groups = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
    for unit in ROLES:
        if f"0::/system.slice/{unit}" in groups:
            return unit
    raise PermissionError()


async def serve():
    profiles = await asyncio.to_thread(load_profiles, {})
    updated = time.monotonic()

    async def accept(reader, writer):
        try:
            async with asyncio.timeout(2):
                unit = await asyncio.to_thread(peer_unit, writer.get_extra_info("socket"))
                if time.monotonic() - updated > 10:
                    raise TimeoutError()
                writer.write(json.dumps(project(profiles, unit)).encode() + b"\n")
                await writer.drain()
        except Exception as exc:
            log.warning("Profile request rejected (%s)", type(exc).__name__)
        finally:
            writer.close()

    os.umask(0o077)
    async with await asyncio.start_unix_server(accept, SOCKET) as server:
        log.info("Integration service ready")
        while True:
            await asyncio.sleep(1)
            try:
                profiles = await asyncio.to_thread(load_profiles, profiles)
                updated = time.monotonic()
            except Exception as exc:
                log.error("Profile refresh failed (%s)", type(exc).__name__)


async def refresh():
    global _current, _last
    async with asyncio.timeout(3):
        reader, writer = await asyncio.open_unix_connection(SOCKET)
        try:
            sock = writer.get_extra_info("socket")
            if struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
                raise PermissionError()
            data = json.loads(await reader.readline())
            if not isinstance(data, dict) or not data.keys() <= FIELDS.keys():
                raise ValueError("Invalid service set")
            _current, _last = data, time.monotonic()
        finally:
            writer.close()


async def follow():
    while True:
        await asyncio.sleep(1)
        try:
            await refresh()
        except Exception as exc:
            log.error("Cannot refresh service settings (%s)", type(exc).__name__)


async def start():
    if not managed():
        return None
    if os.getenv("IMPERIA_OWNER_DIR"):
        raise RuntimeError("The client must not have owner access")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    await refresh()
    return asyncio.create_task(follow())


async def stop(task):
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())
