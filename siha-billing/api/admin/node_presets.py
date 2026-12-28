"""Admin-only node installation controls."""
import asyncio
import json
import secrets
from pathlib import Path
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from api.admin._common import _is_authed, _need_login_json, config
from core import audit_log
from core.node_cloudflare import Cloudflare, profile
from core.owner import digest
from stores import node_presets as presets, node_tokens

router = APIRouter(prefix="/admin")


async def zones():
    return sorted(await Cloudflare(await asyncio.to_thread(profile, "cloudflare")).zones())


@router.api_route("/api/node-preset", methods=["GET", "POST"])
async def manage(request: Request):
    if not _is_authed(request):
        return _need_login_json()
    try:
        data = await request.json() if request.method == "POST" else {}
        if not isinstance(data, dict):
            raise ValueError("Нужен объект JSON.")
        op = data.get("op")
        if op and request.headers.get("content-type","").split(";")[0] != "application/json":
            raise ValueError("Требуется JSON.")
        if op == "zones":
            return {"zones": await zones()}
        if op == "journal":
            async with request.app.state.db.acquire() as conn:
                return await presets.journal(conn, data.get("page", 1), data.get("size", 20))
        if op == "journal-clear":
            async with request.app.state.db.acquire() as conn:
                count = await presets.clear_journal(conn, data)
                await audit_log.log_action(conn, audit_log.admin_who(request), "node_install.journal_clear",
                                           details={"scope": data["scope"], "count": count})
            return {"deleted": count}
        active = presets.enabled()
        if op == "save":
            p = presets.validate(data.get("preset"))
            for k, kind in (("proxy","install-proxy"),("telegram","install-log"),("cloudflare","cloudflare")):
                if p[k] and kind not in active:
                    raise ValueError("Сначала подключите сервис в Системе — " + kind)
            if p["cloudflare"] and not set(p["zones"]).issubset(await zones()):
                raise ValueError("Перечитайте доступные зоны.")
        async with request.app.state.db.acquire() as conn:
            if op == "save":
                await conn.execute("""INSERT INTO node_preset(id,settings) VALUES(1,$1::jsonb)
                    ON CONFLICT(id) DO UPDATE SET settings=excluded.settings,revision=node_preset.revision+1""",
                                   json.dumps(p))
            if op == "code":
                token = data.get("token")
                if not node_tokens.valid_token(token) or not (Path(config.APPAZ_PUBLISH_DIR_BASE)/token/"bootstrap.sh").is_file():
                    raise ValueError("Сначала опубликуйте токен.")
                if await node_tokens.has_password(conn, token):
                    raise ValueError("Введите пароль токена на VPS. Код не требуется.")
                code = secrets.token_hex(10)
                await conn.execute("""INSERT INTO node_install(token_hash,code_hash,expires)
                    VALUES($1,$2,now()+interval '15 minutes')""", digest(token),digest(code))
                return JSONResponse({"code":code}, headers={"Cache-Control":"no-store"})
            entries = await conn.fetch("""SELECT d.fqdn,d.state,host(i.ip) AS ip FROM node_dns d
                  JOIN node_install i ON i.id=d.install_id ORDER BY i.id DESC LIMIT 100""")
            return dict(preset=await presets.get(conn), defaults=presets.DEFAULT, master=presets.master(),
                        active=list(active), allocations=[dict(r) for r in entries])
    except ValueError as exc:
        return JSONResponse({"msg": str(exc)}, status_code=400)
