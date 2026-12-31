"""Owner-only editing of the five project publications."""
import asyncio
import json
import logging
import os
from fastapi import APIRouter,Request
from fastapi.responses import JSONResponse

from api.admin._common import _is_authed, _need_login_json
from core import audit_log, owner, turnstile
from stores.pricing import Invalid as InputError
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
        from stores import auth_policy
        return dict(turnstile=await asyncio.to_thread(turnstile.status),auth_defaults=auth_policy.DEFAULT,affected=affected,enabled=enabled,methods=sum(
                    1 for m in state["payments"]["data"]["methods"] if m["enabled"] and m["provider"] in enabled),
                    apps=len(state["apps"]["data"]["apps"]))
    if section=="payments":
        from stores import star_rates
        return {"codes":payments.PROVIDER_CODES,"rates":await star_rates.status(pool)}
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
    if section=="mail-penalties":
        from stores import auth_policy
        try:
            pool=request.app.state.db
            if request.method=="POST":
                raw=await request.body()
                if len(raw)>2048:
                    return fail("Слишком большой запрос.",413)
                body=json.loads(raw)
                if not isinstance(body,dict) or body.get("action")!="reset":
                    return fail("Проверьте запрос.",422)
                await auth_policy.reset_email(pool,body.get("email"),body.get("revision"),audit_log.admin_who(request))
                return dict(status="ok")
            page=int(request.query_params.get("page","1"))
            return dict(status="ok",**await auth_policy.penalties(pool,page))
        except InputError as exc:
            return fail(str(exc),409)
        except (ValueError,TypeError):
            return fail("Проверьте параметры запроса.",422)
        except Exception as exc:
            log.error("Email penalty operation failed (%s)",type(exc).__name__)
            return fail("Не удалось проверить штрафы. Обновите список.",503)
    if section=="turnstile" and request.method=="POST":
        try:
            async with asyncio.timeout(34):
                raw=await request.body()
                if len(raw)>4096:
                    return fail("Слишком большой запрос.",413)
                body=json.loads(raw)
                if not isinstance(body,dict):
                    return fail("Проверьте запрос.",422)
                result=await turnstile.configure(body)
                await project.audit(request.app.state.db,audit_log.admin_who(request),"turnstile",project.revision(),
                                    [body["action"],"enabled" if result["enabled"] else "disabled"])
                return dict(status="ok",turnstile=result)
        except InputError as exc:
            return fail(str(exc),422)
        except Exception as exc:
            log.error("Turnstile operation failed (%s)",type(exc).__name__)
            return fail("Не удалось подтвердить настройку. Обновите страницу и проверьте виджет в Cloudflare.",503)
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
