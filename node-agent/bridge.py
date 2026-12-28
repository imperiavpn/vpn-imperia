"""VPN Imperia SSH connector. Runs separately from the isolated admin under systemd."""

import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import struct

import asyncssh

SOCKET = Path("/run/imperia-ssh/agent.sock")
KEY = "/etc/imperia-ssh/identity"
LIMIT = 2**21
GATE = asyncio.Semaphore(12)


async def remote(data):
    addr = ipaddress.IPv4Address(data["host"])
    port = data["port"]
    if not addr.is_global or addr.is_multicast or not 1 <= port <= 65535:
        raise ValueError("Invalid address")
    pin = asyncssh.import_public_key(data["pin"])
    command = data["command"]
    if pin.get_algorithm() != "ssh-ed25519" or not re.fullmatch(
        r"[a-z0-9-]+(?: [A-Za-z0-9._+/:= -]+)?", command
    ):
        raise ValueError("Invalid request")
    async with (
        GATE,
        asyncssh.connect(
            str(addr),
            port=port,
            username="root",
            config=None,
            agent_path=None,
            client_keys=[KEY],
            known_hosts=([pin], [], []),
            connect_timeout=7,
            preferred_auth="publickey",
            server_host_key_algs=["ssh-ed25519"],
        ) as connection,
    ):
        async with connection.create_process(
            command, encoding=None, stderr=asyncssh.DEVNULL
        ) as proc:
            proc.stdin.write_eof()
            buf = bytearray()
            while chunk := await proc.stdout.read(65536):
                buf.extend(chunk)
                if len(buf) > LIMIT:
                    raise ValueError("Agent response too large")
            await proc.wait_closed()
            if proc.exit_status != 0:
                raise ValueError("Agent rejected command")
            return bytes(buf)


async def serve(reader, writer):
    try:
        async with asyncio.timeout(100):
            if struct.unpack(
                "3i",
                writer.get_extra_info("socket").getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, 12
                ),
            )[1] != int(os.environ["ADMIN_UID"]):
                return
            req = await reader.readline()
            writer.write(await remote(json.loads(req)))
            await writer.drain()
    except Exception:
        # Never log a request, credentials or arbitrary SSH output.
        pass
    finally:
        writer.close()


async def main():
    SOCKET.unlink(missing_ok=True)
    async with await asyncio.start_unix_server(serve, path=SOCKET, limit=200000) as server:
        SOCKET.chmod(0o660)
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
