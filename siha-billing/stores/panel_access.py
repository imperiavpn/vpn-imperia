"""3x-ui web access is separate from API authentication and server caches."""
import json
import re

from core import crypto

SCHEMA = """
CREATE TABLE IF NOT EXISTS server_panel_access (
    server_id integer PRIMARY KEY REFERENCES servers(id) ON DELETE CASCADE,
    host text NOT NULL, base_path text NOT NULL, domain text NOT NULL,
    login text NOT NULL, secret text NOT NULL CHECK (secret LIKE 'f1:%')
);
"""


def prepare(data):
    password = data["panel_password"]
    domain = (data.get("client_host") or data["host"]).lower()
    path = data["base_path"]
    if (not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in domain.split(".")) or len(domain) > 253
            or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", path)):
        raise ValueError("invalid panel address")
    # crypto.encrypt normally allows pass-through. Never permit that for web passwords.
    plain = json.dumps([domain, path, data["login"], password])
    secret = crypto.encrypt(plain)
    if not secret or not secret.startswith("f1:") or crypto.decrypt(secret) != plain:
        raise RuntimeError("panel encryption unavailable")
    return data["host"], path, domain, data["login"], secret


async def save(conn, server_id, prepared):
    await conn.execute("""
        INSERT INTO server_panel_access(server_id,host,base_path,domain,login,secret)
        VALUES($1,$2,$3,$4,$5,$6)
        ON CONFLICT(server_id) DO UPDATE SET host=excluded.host,base_path=excluded.base_path,
            domain=excluded.domain,login=excluded.login,secret=excluded.secret
    """, server_id, *prepared)


_JOIN = """ FROM server_panel_access p JOIN servers s ON s.id=p.server_id
             AND s.host=p.host AND s.base_path=p.base_path """


async def available(conn):
    return {r["server_id"] for r in await conn.fetch("SELECT p.server_id" + _JOIN)}


async def metadata(conn):
    rows = await conn.fetch("SELECT p.server_id,p.login,p.domain,p.base_path" + _JOIN)
    return {r["server_id"]: {"login": r["login"], "url": f"https://{r['domain']}/{r['base_path']}/"}
            for r in rows}


async def current(conn, server_id):
    row = await conn.fetchrow("SELECT s.name,p.login,p.domain,p.base_path,p.xmin::text AS revision" +
                              _JOIN + "WHERE p.server_id=$1", server_id)
    if row:
        return dict(name=row["name"], login=row["login"], revision=row["revision"],
                    url=f"https://{row['domain']}/{row['base_path']}/")


async def reveal(conn, server_id, revision=None):
    row = await conn.fetchrow("SELECT p.login,p.domain,p.base_path,p.secret,p.xmin::text AS revision" + _JOIN +
                              "WHERE p.server_id=$1", server_id)
    if not row or (revision is not None and revision != row["revision"]) or not row["secret"].startswith("f1:"):
        return None
    plain = crypto.decrypt(row["secret"])
    if not plain:
        return None
    domain, path, login, password = json.loads(plain)
    if (domain, path, login) == (row["domain"], row["base_path"], row["login"]):
        return password
    return None
