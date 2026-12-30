"""Local owner state. Only the authenticated SSH helper can issue a setup password."""
import hashlib
import ipaddress
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SESSION = 12 * 3600
SETUP = 600
ENTRY_TTL = 300
ENTRY_PREFIX = "IM-"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def db(write=False):
    root = Path(os.environ["IMPERIA_OWNER_DIR"])
    if not root.is_absolute() or root.stat().st_mode & 0o077:
        raise RuntimeError("Нужен закрытый каталог владельца")
    conn = sqlite3.connect(root / "owner.sqlite3", timeout=3)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def initialize():
    with db(True) as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS owner (
          id INTEGER PRIMARY KEY CHECK(id=1), hash BLOB, email TEXT NOT NULL DEFAULT '',
          otp TEXT, first_ip TEXT, expires INTEGER
        );
        INSERT OR IGNORE INTO owner(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS networks (cidr TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS tickets (
          key TEXT PRIMARY KEY, purpose TEXT NOT NULL, ip TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS integrations (
          kind TEXT PRIMARY KEY, enabled INTEGER NOT NULL, data BLOB NOT NULL
        );
        """)
        c.execute("BEGIN IMMEDIATE")
        # Replace the former direct-only CHECK atomically, retaining every service.
        columns = {r["name"] for r in c.execute("PRAGMA table_info(service_routes)")}
        migrate_routes = columns and "confirmed" not in columns
        if migrate_routes:
            c.execute("ALTER TABLE service_routes RENAME TO service_routes_direct_only")
        c.execute("""CREATE TABLE IF NOT EXISTS service_routes (
          kind TEXT PRIMARY KEY, route TEXT NOT NULL CHECK(route IN ('direct','master_proxy')),
          confirmed INTEGER NOT NULL DEFAULT 0 CHECK(confirmed IN (0,1)),
          CHECK(kind <> 'cloudflare' OR route='direct' OR confirmed=1)
        )""")
        if migrate_routes:
            c.execute("""INSERT INTO service_routes(kind,route)
                         SELECT kind,route FROM service_routes_direct_only""")
            c.execute("DROP TABLE service_routes_direct_only")
        if "agent" not in {r["name"] for r in c.execute("PRAGMA table_info(tickets)")}:
            c.execute("ALTER TABLE tickets ADD COLUMN agent TEXT")
            # Existing sessions have no trusted browser identity. Require a fresh login.
            c.execute("DELETE FROM tickets WHERE purpose IN ('session','setup')")


def current(c):
    return c.execute("SELECT * FROM owner").fetchone()


def password_hash():
    with db() as c:
        return current(c)["hash"]


def networks(c):
    return [r[0] for r in c.execute("SELECT cidr FROM networks ORDER BY rowid")]


def covered(ip, entries):
    return any(ipaddress.ip_address(ip) in ipaddress.ip_network(n) for n in entries)


def permitted(c, ip):
    row = current(c)
    if row["hash"]:
        return covered(ip, networks(c))
    return ip == row["first_ip"] and row["expires"] > time.time()


def whitelist(c, ip, value, remove):
    try:
        net = ipaddress.ip_network(value.strip(), strict=True)
    except ValueError:
        raise ValueError("Укажите IPv4, IPv6 или адрес начала подсети с префиксом.") from None
    if net.prefixlen == 0 or net.is_multicast or net.is_loopback or net.is_unspecified:
        raise ValueError("Эту сеть нельзя использовать для входа.")
    value = str(net)
    if remove:
        c.execute("DELETE FROM networks WHERE cidr=?", (value,))
        remaining = networks(c)
        if not covered(ip, remaining):
            raise ValueError("Сначала добавьте правило, которое сохранит доступ с текущего IP.")
        rows = c.execute("SELECT key,ip FROM tickets WHERE purpose='session'").fetchall()
        c.executemany("DELETE FROM tickets WHERE key=?",
                      [(r["key"],) for r in rows if not covered(r["ip"], remaining)])
    else:
        if value in networks(c):
            raise ValueError("Такое правило уже есть.")
        c.execute("INSERT INTO networks VALUES(?)", (value,))


def issue(c, purpose, ip, ttl, *, agent=None):
    if purpose in ("session", "setup") and not agent:
        raise ValueError("Для входа нужен User-Agent.")
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    c.execute("DELETE FROM tickets WHERE expires<=?", (now,))
    c.execute("INSERT INTO tickets(key,purpose,ip,expires,agent) VALUES(?,?,?,?,?)",
              (digest(token), purpose, ip, now + ttl, agent))
    return token


def valid_ticket(c, purpose, token, ip, agent):
    """Check under the same write lock as revocation, including unlisted IPs."""
    if not token:
        return False
    key = digest(token)
    row = c.execute("SELECT ip,agent,expires FROM tickets WHERE key=? AND purpose=?",
                    (key, purpose)).fetchone()
    if not row:
        return False
    if (agent and row["agent"] == agent and row["ip"] == ip and row["expires"] > time.time()
            and ip and permitted(c, ip)):
        return True
    c.execute("DELETE FROM tickets WHERE key=?", (key,))
    return False


def lookup(c, purpose, token, consume=False):
    row = c.execute("SELECT ip FROM tickets WHERE key=? AND purpose=? AND expires>?",
                    (digest(token), purpose, time.time())).fetchone()
    if row and consume:
        c.execute("DELETE FROM tickets WHERE key=?", (digest(token),))
    return row[0] if row else None


def launch(address):
    """Called under the service uid by root over SSH. Never grants whitelist access."""
    ip = str(ipaddress.ip_address(address))
    if not ipaddress.ip_address(ip).is_global:
        raise ValueError("Нужен внешний адрес SSH.")
    with db(True) as c:
        password = ""
        if not current(c)["hash"]:
            password = secrets.token_hex(32)
            c.execute("DELETE FROM tickets WHERE purpose IN ('setup','link','bridge')")
            c.execute("UPDATE owner SET otp=?,first_ip=?,expires=?",
                      (digest(password), ip, int(time.time()) + SETUP))
        elif not permitted(c, ip):
            raise PermissionError("Текущий IP не входит в белый список.")
        return {"link": issue(c, "link", ip, 90), "password": password}


def issue_entry(address):
    """SSH helper only. Replace the owner's networks and invalidate previous entry codes."""
    addr = ipaddress.IPv4Address(address)
    if not addr.is_global or addr.is_multicast or addr.is_reserved:
        raise ValueError("Нужен публичный IPv4.")
    ip = str(addr)
    with db(True) as c:
        if not current(c)["hash"]:
            raise PermissionError("Сначала настройте постоянный пароль владельца.")
        c.execute("DELETE FROM networks")
        c.execute("INSERT INTO networks(cidr) VALUES(?)", (ip + "/32",))
        c.execute("DELETE FROM tickets WHERE ip<>? OR purpose='ssh_entry'", (ip,))
        value = issue(c, "ssh_entry", ip, ENTRY_TTL)
        expires = c.execute("SELECT expires FROM tickets WHERE key=?", (digest(value),)).fetchone()[0]
        return {"ip": ip, "code": ENTRY_PREFIX + value, "expires": expires}


def consume_entry(ip, code):
    """Check address, purpose, expiry and single use under one SQLite write lock."""
    if not code.startswith(ENTRY_PREFIX):
        return False
    with db(True) as c:
        if not current(c)["hash"] or not permitted(c, ip):
            return False
        return c.execute(
            "DELETE FROM tickets WHERE key=? AND purpose='ssh_entry' AND ip=? AND expires>?",
            (digest(code[len(ENTRY_PREFIX):]), ip, time.time()),
        ).rowcount == 1


def begin_setup(ip, password, agent):
    with db(True) as c:
        row = current(c)
        if (row["hash"] or not row["otp"] or not permitted(c, ip)
                or not secrets.compare_digest(row["otp"], digest(password))):
            return None
        c.execute("UPDATE owner SET otp=NULL,expires=?", (int(time.time()) + SETUP,))
        return issue(c, "setup", ip, SETUP, agent=agent)


def finish_setup(ip, ticket, hashed, agent):
    with db(True) as c:
        if (current(c)["hash"] or not permitted(c, ip)
                or not valid_ticket(c, "setup", ticket, ip, agent)):
            raise ValueError("Время настройки истекло. Запустите Open-ImperiaAdmin.cmd снова.")
        c.execute("DELETE FROM tickets WHERE purpose='setup'")
        c.execute("UPDATE owner SET hash=?,first_ip=NULL,otp=NULL,expires=NULL", (hashed,))
        c.execute("INSERT INTO networks VALUES(?)", (str(ipaddress.ip_network(ip)),))
        return issue(c, "session", ip, SESSION, agent=agent)


if __name__ == "__main__":
    import json
    import sys
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--entry":
            print(json.dumps(issue_entry(sys.argv[2])))
        elif len(sys.argv) == 2:
            print(json.dumps(launch(sys.argv[1])))
        else:
            sys.exit("Укажите адрес SSH.")
    except (ValueError, PermissionError) as error:
        sys.exit(str(error))
