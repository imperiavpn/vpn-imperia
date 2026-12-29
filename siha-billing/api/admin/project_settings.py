"""Owner-only editing of the five project publications."""
import asyncio
import json
import logging
import os
from fastapi import APIRouter,Request
from fastapi.responses import JSONResponse

from api.admin._common import _is_authed, _need_login_json
from core import audit_log, owner
from stores import payments, project_settings as project

router=APIRouter(prefix="/admin/api/project",tags=["admin"])
log=logging.getLogger(__name__)

def profiles():
    with owner.db() as c:
        return [r[0] for r in c.execute("""SELECT kind FROM integrations WHERE enabled
            AND kind IN ('bot','support','resend','smtp','unisender','platega','lava')""")]

async def extra(pool,section,state,request):
    if section=="project":
        affected=await pool.fetchval("SELECT count(*) FROM node_tokens WHERE coalesce(base_url,'')=''",timeout=3)
        enabled=await asyncio.to_thread(profiles) if os.environ.get("IMPERIA_OWNER_DIR") else []
        return dict(affected=affected,enabled=enabled,methods=sum(
                    1 for m in state["payments"]["data"]["methods"] if m["enabled"] and m["provider"] in enabled),
                    apps=len(state["apps"]["data"]["apps"]))
    if section=="payments":
        return {"codes":payments.PROVIDER_CODES}
    if section=="howto":
        from bot import bot_content as bc
        apps=state["apps"]["data"]
        return {"platforms":list(apps["os_layout"]),"apps":list(apps["apps"]),
                "blocks":bc.HOWTO_BLOCKS,"messages":list(bc.DEFAULT_MESSAGES)}
    if section=="landing":
        try:
            plans=await project.catalog(pool)
        except Exception as exc:
            log.error("project plan catalog failed: %s",type(exc).__name__)
            return dict(plans=[],catalog_error="Не удалось загрузить тарифы. Обновите список перед сохранением.")
        return dict(plans=list(plans.values()),app_titles=[a["title"] for a in state["apps"]["data"]["apps"].values()])
    return {}

@router.api_route("/{section}",methods=["GET","POST"])
async def edit(request:Request,section:str):
    if not _is_authed(request):
        return _need_login_json()
    def fail(msg,code):
        return JSONResponse({"status":"error","msg":msg},status_code=code,headers={"Cache-Control":"no-store"})
    if section not in project.SECTIONS:
        return fail("Неизвестный раздел.",404)
    pool=request.app.state.db
    try:
        async with asyncio.timeout(12):
            if request.method=="POST":
                raw=await request.body()
                if len(raw)>2_000_000:
                    return fail("Размер формы превышает 2 МБ.",413)
                body=json.loads(raw)
                if not isinstance(body,dict):
                    return fail("Ожидается объект.",422)
                if body.get("preview") is True:
                    state=await project.read(pool)
                    data=await asyncio.to_thread(project.normalize,section,body.get("data"),
                        {k:v["data"] for k,v in state.items()},
                        await project.catalog(pool) if section=="landing" else {})
                    return dict(status="ok",preview=project.render(data,data if section=="project" else state["project"]["data"]))
                row=await project.save(pool,section,body,audit_log.admin_who(request))
                return dict(status="ok",**row)
            state=await project.read(pool)
            project.install(state)
            return dict(status="ok",**state[section],**await extra(pool,section,state,request))
    except project.Conflict as exc:
        return fail(str(exc),409)
    except project.Invalid as exc:
        return fail(str(exc),422)
    except (json.JSONDecodeError,UnicodeDecodeError):
        return fail("Проверьте формат запроса.",400)
    except Exception as exc:
        log.error("project operation section=%s action=%s failed=%s",section,request.method,type(exc).__name__)
        return fail("Не удалось подтвердить операцию. Обновите данные и проверьте журнал.",503)
