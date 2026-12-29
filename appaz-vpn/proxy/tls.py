"""TLS ingress for loopback-only 3proxy. No HTTP or credentials are logged."""
import asyncio
import ipaddress
import logging
from pathlib import Path
import signal
import ssl

CERT = Path("/etc/ssl/private/cert.crt")
KEY = Path("/etc/ssl/private/private.key")


def signature():
    return tuple((f.stat().st_ino, f.stat().st_mtime_ns) for f in (CERT, KEY))


def context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(CERT, KEY)
    return ctx


async def copy(src, dst):
    while chunk := await asyncio.wait_for(src.read(65536), 1900):
        dst.write(chunk)
        await asyncio.wait_for(dst.drain(), 60)


async def relay(reader, writer, allowed):
    upstream = None
    tasks = []
    try:
        addr = ipaddress.ip_address(writer.get_extra_info("peername")[0])
        if not any(addr in net for net in allowed):
            return
        remote, upstream = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", 18888), 4)
        tasks = [asyncio.create_task(copy(reader, upstream)), asyncio.create_task(copy(remote, writer))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except OSError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        if upstream:
            upstream.close()
        writer.close()
        await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    allowed = [ipaddress.IPv4Network(x) for x in Path("/etc/3proxy/allowed").read_text().strip().split(",")]
    if not allowed or any(not net.prefixlen for net in allowed):
        raise ValueError("Invalid 3proxy ACL")
    changed = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, changed.set)
    stamp = signature()
    active = context()
    listener = context()

    def select_certificate(sock, name, original):
        sock.context = active

    listener.sni_callback = select_certificate
    server = await asyncio.start_server(lambda r, w: relay(r, w, allowed), "0.0.0.0", 8888,
                                        ssl=listener, ssl_handshake_timeout=8)
    async with server:
        while True:
            try:
                await asyncio.wait_for(changed.wait(), 30)
            except TimeoutError:
                pass
            try:
                current = signature()
                if current != stamp or changed.is_set():
                    active = context()
                    stamp = current
                    logging.info("TLS certificate reloaded")
            except (OSError, ValueError):
                logging.warning("TLS certificate reload deferred, keeping previous context")
            finally:
                changed.clear()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
