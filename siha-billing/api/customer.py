"""Client-only boundary. No UID, HWID, settled amount or staff capability accepted."""
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from core import config, mail
from stores import checkout, customer, customer_auth as auth, promo_store, raffle_fraud, trial_store
from stores.pricing import Invalid

router=APIRouter(prefix="/api")
SESSION="imperia_session"
BROWSER="imperia_browser"


def integer(v):
    if type(v) is not int or not 1<=v<=9223372036854775807:
        raise Invalid("Обновите данные и повторите выбор.")
    return v


def cookie(response,name,value,preview,ttl):
    response.set_cookie(name,value,httponly=True,secure=not preview,samesite="lax",max_age=ttl,path="/")


def public_order(order,preview):
    record=dict(order)
    record.pop("error_code",None)
    if preview and record.get("payment_url"):
        record["payment_url"]="/payment/success?order="+str(record["id"])
    return record


@router.post("/{op}")
async def commands(op:str,request:Request):
    try:
        return await dispatch(op,request)
    except (Invalid,promo_store.PromoError,trial_store.TrialError) as exc:
        return JSONResponse({"error":str(exc)},status_code=409)
    except (KeyError,ValidationError,ValueError,OverflowError):
        return JSONResponse({"error":"Проверьте заполненные поля."},status_code=422)
    except mail.MailError:
        return JSONResponse({"error":"Письмо не отправлено. Повторите позже."},status_code=503)


async def dispatch(op,request):
    state=request.app.state
    pool=state.db
    preview=state.preview
    data=await request.json()
    if not isinstance(data,dict):
        raise Invalid("Проверьте формат запроса.")
    browser=request.cookies.get(BROWSER,"")
    session_token=request.cookies.get(SESSION,"")
    if op in ("signin","verify"):
        if not browser or len(browser)>96:
            raise Invalid("Разрешите cookie и перезагрузите страницу.")
        if op=="signin":
            channel=data["channel"]
            email=data.get("email","")
            subject=email.strip().lower() if channel=="email" else browser
            if not state.auth_budget.take(auth.browser_hash(subject),8,300):
                return JSONResponse({"error":"Превышен лимит запросов. Повторите позже."},429)
            return await auth.begin(pool,browser,channel,email,data.get("ref",""),preview=preview)
        token=await auth.complete(pool,browser,UUID(data["id"]),data["code"].strip())
        if not token:
            raise Invalid("Неверный код. После пяти попыток потребуется новый.")
        if session_token:
            await auth.logout(pool,session_token)
        response=JSONResponse({"ok":True})
        cookie(response,SESSION,token,preview,14*86400)
        return response

    uid=await auth.session(pool,session_token)
    if uid is None:
        return JSONResponse({"error":"Войдите в личный кабинет."},401)
    if op=="logout":
        await auth.logout(pool,session_token)
        response=JSONResponse({"ok":True})
        response.delete_cookie(SESSION)
        return response
    if op=="me":
        view=await customer.cabinet(pool,uid)
        if preview:
            preview.present_devices(view)
        return view
    if op=="order":
        return public_order(await checkout.read(pool,uid,UUID(data["id"])),preview)
    if op=="preview-pay" and preview:
        return await preview.pay(pool,uid,UUID(data["id"]))
    if op=="preview-device" and preview:
        return await preview.device(pool,uid,integer(data["sid"]))
    if op in ("attach","attach-verify"):
        if op=="attach":
            if not state.auth_budget.take(("attach",uid),4,300):
                raise Invalid("Слишком много попыток. Попробуйте позже.")
            return await auth.begin(pool,browser,"email",data["email"],"",preview=preview,attach=uid)
        token=await auth.complete(pool,browser,UUID(data["id"]),data["code"].strip(),uid)
        if not token:
            raise Invalid("Проверьте код.")
        response=JSONResponse({"ok":True})
        cookie(response,SESSION,token,preview,14*86400)
        return response
    if op=="merge":
        if data.get("id"):
            data["id"]=UUID(data["id"])
        result=await auth.merge(pool,uid,session_token,data["step"],data,preview=preview)
        if result is None:
            raise Invalid("Неверный код. После пяти попыток потребуется новый.")
        if result.get("done"):
            response=JSONResponse(result)
            response.delete_cookie(SESSION)
            return response
        return result
    if op=="purchase":
        p=checkout.Purchase.model_validate(data["intent"])
        result=await customer.purchase(pool,uid,p,data["stamp"],sender=preview.invoice if preview else None)
        return public_order(result,preview)
    sid=integer(data["sid"]) if data.get("sid") is not None else None
    if op=="connection":
        base=preview.base if preview else config.CABINET_BASE_URL
        return await customer.connection(pool,uid,sid,state.guard,base,data.get("app"),data.get("platform"),
                                         not preview and data.get("encrypted") is True)
    async with pool.acquire(timeout=3) as c:
        if op=="history":
            return await customer.history(c,uid,(await c.fetchval(
                "SELECT created_at FROM orders WHERE user_id=$1 AND id=$2",uid,UUID(data["before"])),UUID(data["before"])))
        if op=="referrals":
            return await customer.referrals(c,uid,integer(data["before"]))
        if op=="limits":
            return await customer.limits(c,uid,integer(sid))
        if op=="quote":
            return await customer.quote(c,uid,checkout.Purchase.model_validate(data["intent"]))
        if op=="trial":
            return await customer.free_trial(c,uid)
        if op=="promo":
            return await customer.promo(c,uid,data["code"],sid)
        if op=="schedule":
            if data.get("tier") is not None:
                integer(data["tier"])
            return await customer.schedule(c,uid,integer(sid),data)
        if op=="phone":
            async with c.transaction():
                return await raffle_fraud.save_phone(c,uid,data["phone"],f"user:{uid}")
        if op=="device":
            result=await customer.device(c,uid,integer(sid),data["action"],data)
        else:
            return JSONResponse({"error":"Действие не найдено."},404)
    if "version" in result:
        await state.guard.expose(sid,result["version"])
    return result
