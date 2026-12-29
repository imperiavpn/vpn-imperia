"""Small master-side installation service. Bind only to a private socket behind nginx."""
import asyncio
import base64
import json
import ipaddress
import os
import logging
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from core import owner
from core.node_cloudflare import Cloudflare, profile, notify
from stores import node_presets as presets, server_flags, node_tokens

log = logging.getLogger("uvicorn.error")

EVENTS = presets.EVENTS
NO_CACHE = {"Cache-Control":"no-store"}


@asynccontextmanager
async def lifespan(app):
    app.state.db = await asyncpg.create_pool(
        server_settings={"timezone": "UTC"},
        host="127.0.0.1", port=int(os.environ["DB_PORT"]), user=os.environ["DB_USER"],
        database=os.environ["DB_NAME"], min_size=1, max_size=6, command_timeout=15,
        password=(Path(os.environ["CREDENTIALS_DIRECTORY"])/"DB_PASS").read_text().strip())
    try:
        yield
    finally:
        await app.state.db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def seal(key, password):
    pub = serialization.load_pem_public_key(key.encode("ascii"))
    if not isinstance(pub, rsa.RSAPublicKey) or pub.key_size not in (3072,4096):
        raise ValueError("Недопустимый ключ.")
    return base64.b64encode(pub.encrypt(password.encode(), padding.OAEP(
        mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))).decode()


async def flags(conn):
    result = []
    for f in await server_flags.list_flags(conn):
        label = f["label"]
        code = server_flags.flag_code(label)
        if not code and re.fullmatch("[A-Za-z]{2}", label.strip()):
            code = label.strip().upper()
        result.append(dict(id=f["id"],label=label,emoji=server_flags.flag_emoji(label),code=code))
    return result


async def reuse_existing(conn, cf, ident, zid, zone, flag_id, prefix, ip):
    pattern = re.compile(rf"{prefix}([1-9][0-9]*)\.{re.escape(zone)}")
    choices = []
    for record in await cf.addresses(zid, ip):
        fqdn = record["name"].lower()
        match = pattern.fullmatch(fqdn)
        if match:
            choices.append((int(match[1]), fqdn, record["id"]))
    if not choices:
        return None
    _, fqdn, record_id = min(choices)
    # A name has one registry row. Never take it away from a live installation.
    if not record_id:
        raise ValueError("DNS не подтверждён: отсутствует идентификатор записи.")
    # Roll back the transfer on a conflict or a failed DNS-only readback.
    async with conn.transaction():
        row = await conn.fetchrow("""
            INSERT INTO node_dns(install_id,fqdn,zone_id,flag_id,record_id)
            VALUES($1,$2,$3,$4,$5)
            ON CONFLICT(fqdn) DO UPDATE SET install_id=EXCLUDED.install_id,
                flag_id=EXCLUDED.flag_id,record_id=EXCLUDED.record_id,state='pending'
            WHERE node_dns.zone_id=EXCLUDED.zone_id AND EXISTS (
                SELECT 1 FROM node_install i WHERE i.id=node_dns.install_id
                AND (i.finished OR i.expires<=now()))
            RETURNING *""", ident, fqdn, zid, flag_id, record_id)
        if not row:
            raise ValueError("DNS не выделен: имя уже зарезервировано другой установкой или зоной.")
        return await confirm_dns(conn, cf, row, ip)


async def allocate(conn, item, body, p, cf):
    name = body.get("zone")
    if name not in p["zones"] or not p["cloudflare"]:
        raise ValueError("Зона не разрешена.")
    flag = next((f for f in await flags(conn) if f["id"] == body.get("flag")),None)
    if not flag or not re.fullmatch("[A-Z]{2}",flag["code"]) or flag["code"] != body.get("country"):
        raise ValueError("Проверьте флаг страны на мастере.")
    prefix = flag["code"].lower()
    zone = (await cf.zones()).get(name)
    if not zone:
        raise ValueError("Зона недоступна на аккаунте.")
    zid = zone["id"]
    ident, ip = item["id"], str(item["ip"])
    tag = "imperia-" + item["session_hash"][:24]
    # A retry stays bound to its reservation, including after a lost Cloudflare response.
    row = await conn.fetchrow("SELECT * FROM node_dns WHERE install_id=$1", ident)
    if row and (row["zone_id"] != zid or row["flag_id"] != flag["id"]):
        raise ValueError("Для этой установки уже выбрано другое имя.")
    if not row:
        reused = await reuse_existing(conn, cf, ident, zid, name, flag["id"], prefix, ip)
        if reused:
            return reused
        # Commit a fresh reservation before POST so a retry cannot allocate a second name.
        taken = set(await conn.fetchval("SELECT array_agg(fqdn) FROM node_dns") or [])
        probes = 0
        for n in range(1,10001):
            fqdn = f"{prefix}{n}.{name}"
            if fqdn in taken:
                continue
            probes += 1
            if probes > 128:
                raise ValueError("Превышено число проверок имён в зоне.")
            if await cf.records(zid, fqdn):
                continue
            row = await conn.fetchrow("""INSERT INTO node_dns(install_id,fqdn,zone_id,flag_id)
                VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING RETURNING *""",ident,fqdn,zid,flag["id"])
            if row:
                break
        if not row:
            raise ValueError("Свободное имя не найдено.")
    return await confirm_dns(conn, cf, row, ip, tag)


async def confirm_dns(conn, cf, row, ip, tag=None):
    fqdn, ident, zid = row["fqdn"], row["install_id"], row["zone_id"]

    async def read_address():
        # TXT/MX do not affect routing. Never alter a shared or dual-stack address.
        addresses = [r for r in await cf.records(zid, fqdn)
                     if r.get("type") in ("A", "AAAA", "CNAME", "NS")]
        if not addresses:
            return None
        record = addresses[0]
        same_record = (record.get("id") == row["record_id"] if row["record_id"]
                       else record.get("comment") == tag)
        if (len(addresses) != 1 or record.get("type") != "A" or record["name"].lower() != fqdn
                or record.get("content") != ip or not record.get("id")
                or not same_record):
            raise ValueError("DNS не подтверждён или имя занято. Проверьте запись у мастера.")
        return record

    record = await read_address()
    if not record and not row["record_id"]:
        await cf.create(zid, fqdn, ip, tag)
        record = await read_address()
    if record and record.get("proxied") is True:
        await cf.dns_only(zid, record["id"])
        record = await read_address()
    if not record or record.get("proxied") is not False:
        raise ValueError("DNS не подтверждён. Проверьте A-запись и режим DNS only.")
    await conn.execute("UPDATE node_dns SET record_id=$2,state='created' WHERE install_id=$1",
                       ident,record["id"])
    return {"domain": fqdn, "ip": ip}


async def dispatch(conn, op, body, ip):
    token = body.get("token")
    if not isinstance(token,str) or not re.fullmatch("[a-f0-9]{16,64}",token):
        raise PermissionError
    path = Path(os.environ["APPAZ_DEPLOY_DIR"])/token
    if path.is_symlink() or not (path/"bootstrap.sh").is_file():
        raise PermissionError
    fingerprint = owner.digest(token)
    pw = await node_tokens.get_password_hash(conn, token) or ""
    if op == "start":
        if pw:
            proof = body.get("grant")
            if not isinstance(proof,str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", proof):
                raise PermissionError
            code_hash = owner.digest("install:" + pw + ":" + proof)
        else:
            code = body.get("code")
            if not isinstance(code,str) or not re.fullmatch("[a-f0-9]{20}",code):
                raise PermissionError
            code_hash = owner.digest(code)
        session = secrets.token_urlsafe(32)
        settings = presets.snapshot(await presets.get(conn),presets.enabled())
        key = await conn.fetchval("""UPDATE node_install SET session_hash=$1,code_hash=NULL,ip=$2,
              settings=$3::jsonb,expires=now()+interval '2 hours'
              WHERE code_hash=$4 AND token_hash=$5 AND expires>now()
              AND (ip IS NULL OR ip=$2) AND session_hash IS NULL RETURNING id""",
              owner.digest(session+pw),ip,json.dumps(settings),code_hash,fingerprint)
        if not key:
            raise PermissionError
        log.info("install start id=%d method=%s", key, "password" if pw else "code")
        return {"session":session, "ip":ip}
    sid = body.get("session")
    if not isinstance(sid,str) or not sid:
        raise PermissionError
    item = await conn.fetchrow("""SELECT * FROM node_install WHERE token_hash=$1 AND session_hash=$2
         AND expires>now() AND ip=$3 AND NOT finished""", fingerprint,owner.digest(sid+pw),ip)
    if not item:
        raise PermissionError
    p = json.loads(item["settings"])
    key = item["id"]
    if op == "servers":
        return await presets.install_servers(conn,for_bek=body.get('picker')=='bek')
    if op == "preset":
        return {**p, "ip":ip, "flags":await flags(conn)}
    if op == "finish":
        async with conn.transaction():
            if not await conn.fetchval("""UPDATE node_install SET finished=true WHERE id=$1
                    AND NOT finished AND expires>now() RETURNING id""", key):
                raise PermissionError
            await conn.execute("UPDATE node_dns SET state='finished' WHERE install_id=$1 AND record_id IS NOT NULL",key)
        return {"ok":True}
    if op == "event" and body.get("event") == "diagnostic":
        from stores.install_diagnostics import record
        role = body.get("role")
        if role not in ("exit","bridge","bek",None,""):
            raise PermissionError
        return await record(conn, key, role, body)
    current = await presets.get(conn)
    if op in ("zones","dns") and p["cloudflare"] and current["cloudflare"]:
        p["zones"] = [z for z in p["zones"] if z in current["zones"]]
        cf = Cloudflare(await asyncio.to_thread(profile,"cloudflare"), connection=conn)
        if op == "zones":
            return {"zones":sorted(set(await cf.zones()).intersection(p["zones"]))}
        if ip == presets.master() or body.get("ip") != ip:
            raise ValueError("IPv4 ноды не подтверждён.")
        # Serialize DNS discovery and creation across sessions from the same verified IP.
        lock_id = int(ipaddress.IPv4Address(ip))
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1::bigint)",lock_id):
            raise ValueError("Запрос уже выполняется.")
        try:
            async with asyncio.timeout(90):
                return await allocate(conn,item,body,p,cf)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1::bigint)",lock_id)
    if op == "proxy" and p["proxy"] and current["proxy"]:
        account = await asyncio.to_thread(profile,"install-proxy")
        if p["login"] != account["PROXY_LOGIN"]:
            raise ValueError("Профиль 3proxy изменён.")
        encrypted = seal(body["key"], account["PROXY_PASSWORD"])
        if await conn.fetchval("""UPDATE node_install SET proxy_used=true WHERE id=$1 AND NOT proxy_used
                AND NOT finished RETURNING id""", key):
            return {"wrapped":encrypted}
    if op == "telegram":
        role = body.get("role")
        if role not in ("exit", "bridge", "bek") or not p["telegram"] or not current["telegram"]:
            raise PermissionError
        fallback = f"relay-failed-{role}" in item["events"]
        direct = role == "exit" and p.get("telegram_direct") and current["telegram_direct"]
        if not (fallback or direct):
            raise PermissionError
        account = await asyncio.to_thread(profile,"install-log")
        payload = json.dumps({"token":account["INSTALL_BOT_TOKEN"], "chat":account["INSTALL_CHAT_ID"]})
        encrypted = seal(body["key"], payload)
        # One delivery per authenticated installation. No bot secrets in the snapshot.
        sent = await conn.fetchval("""UPDATE node_install SET events=array_append(events,'direct-exit')
                   WHERE id=$1 AND NOT finished AND expires>now() AND NOT ('direct-exit'=ANY(events))
                   AND ($2::boolean OR NOT ('relay'=ANY(events))) RETURNING id""",key,fallback)
        if not sent:
            raise PermissionError
        log.info("install telegram id=%d role=%s mode=%s", key, role, "fallback" if fallback else "direct")
        return {"wrapped":encrypted}
    if op == "event":
        event = body.get("event")
        role = body.get("role")
        if not isinstance(event, str) or event not in EVENTS or role not in ("exit","bridge","bek",None,""):
            raise PermissionError
        # The journal is independent of notification delivery and accepts no free-form text.
        await conn.execute("""INSERT INTO node_install_stage(install_id,stage,role) VALUES($1,$2,$3)
            ON CONFLICT(install_id,stage) DO UPDATE SET role=excluded.role
            WHERE node_install_stage.role IS NULL AND excluded.role IS NOT NULL""", key, event, role or None)
        if body.get("journal_only") is True or not p["telegram"] or not current["telegram"]:
            return {"ok": True}
        if p.get("telegram_direct") and role == "exit":
            raise PermissionError  # no master fallback in direct mode
        if not await conn.fetchval(
                """UPDATE node_install SET events=array_append(
                    CASE WHEN 'relay'=ANY(events) THEN events ELSE array_append(events,'relay') END,
                    $2::text) WHERE id=$1
                   AND NOT ($2=ANY(events)) AND NOT ('direct-exit'=ANY(events)) AND NOT finished RETURNING id""",key,event):
            return {"ok":True}
        domain = await conn.fetchval("SELECT fqdn FROM node_dns WHERE install_id=$1",key)
        try:
            account = await asyncio.to_thread(profile,"install-log")
        except ValueError:
            log.warning("install event id=%d stage=%s result=profile_unavailable", key, event)
            return {"ok":True,"warning":"Профиль Telegram недоступен. Установка продолжается."}
        try:
            await notify(account, f"VPN Imperia · {ip} {domain or ''}\n{EVENTS[event]}")
        except ValueError:
            log.warning("install event id=%d stage=%s result=telegram_unavailable", key, event)
            if role:
                await conn.execute("""UPDATE node_install SET events=array_append(events,$2::text)
                    WHERE id=$1 AND NOT finished AND NOT ($2=ANY(events))""", key, f"relay-failed-{role}")
            return {"ok":True,"fallback":bool(role),
                    "warning":"Мастер не смог отправить уведомление в Telegram. Установка продолжается."}
        return {"ok":True}
    raise PermissionError


@app.post("/api/node/install/{op}")
async def install(op: str, request: Request):
    try:
        ip = presets.address(request.headers["x-real-ip"])
        body = await request.json()
        if not isinstance(body,dict):
            raise PermissionError
        async with app.state.db.acquire(timeout=8) as conn:
            result = await dispatch(conn,op,body,ip)
        return JSONResponse(result,headers=NO_CACHE)
    except PermissionError:
        log.warning("install request rejected status=403")
        return JSONResponse({"error":"Доступ запрещён или сеанс истёк."},403,headers=NO_CACHE)
    except ValueError as exc:
        # Never reflect malformed keys, payloads, headers or database errors.
        detail = str(exc)
        safe = detail.startswith(("Cloudflare HTTP","Зона ","Для этой","Проверьте флаг","DNS не","IPv4 ноды",
                                  "Сервис выключен","Профиль 3proxy","Нет корректного","Нет доступных","Лимит Cloudflare"))
        return JSONResponse({"error":detail if safe else "Проверьте запрос и настройки мастера."},400,headers=NO_CACHE)
    except Exception as exc:
        log.warning("install request failed class=%s", type(exc).__name__)
        return JSONResponse({"error":"Сбой этапа установки. Проверьте доступность сервисов."},503,headers=NO_CACHE)
