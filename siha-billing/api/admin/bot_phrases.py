"""Owner-only controls for the bot's text router."""
import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from api.admin._common import _is_authed, _need_login_json, audit_log
from stores import bot_phrases as phrases

router=APIRouter(prefix="/admin/api/bot",tags=["admin"])
log=logging.getLogger(__name__)


class Change(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    op: Literal["add","assign","delete"]
    row_id: int|None=Field(default=None,ge=1,le=2**63-1)
    expected: phrases.Action|None=None
    action: phrases.Action|None=None
    phrase: str|None=Field(default=None,max_length=64)


@router.api_route("/phrases",methods=["GET","POST"])
async def manage(request:Request,section:Literal["unknown","rules"]="unknown",
                 page:int=Query(1,ge=1,le=1000000)):
    if not _is_authed(request):
        return _need_login_json()
    try:
        async with asyncio.timeout(7):
            change=None
            if request.method=="POST":
                raw=await request.body()
                if len(raw)>2048:
                    return JSONResponse({"status":"error","msg":"Слишком большой запрос."},413)
                change=Change.model_validate_json(raw)
            async with request.app.state.db.acquire(timeout=3) as c:
                if change:
                    await phrases.change(c,audit_log.admin_who(request),**change.model_dump())
                    return {"status":"ok"}
                result=await phrases.listing(c,section,page)
                return {"status":"ok",**result}
    except ValidationError:
        return JSONResponse({"status":"error","msg":"Проверьте фразу и команду."},422)
    except ValueError as exc:
        return JSONResponse({"status":"error","msg":str(exc)},400)
    except Exception as exc:
        log.error("Phrase editor failed: %s",type(exc).__name__)
        return JSONResponse({"status":"error","msg":"Не удалось обработать запрос. Обновите список."},503)
