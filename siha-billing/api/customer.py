"""Client-only boundary. No UID, HWID, settled amount or staff capability accepted."""
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from core import config, mail, turnstile
from stores import google_oidc as google, account_merge, legal, auth_policy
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
    except auth_policy.Wait as exc:
        return JSONResponse({"error":str(exc),"retry_after":exc.seconds,"already_sent":exc.already_sent},status_code=429,
                            headers={"Retry-After":str(exc.seconds),"Cache-Control":"no-store"})
    except legal.ConsentRequired as exc:
        return JSONResponse({"error":str(exc),"registration":True,"pending":exc.pending},status_code=422)
    except checkout.MethodForbidden as exc:
        return JSONResponse({"error":str(exc)},status_code=403)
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
    session_token,mini=auth.token_from(request)
    ip=auth_policy.client_ip(request)
    channel = "mini" if mini else "site"
    if op=="mini":
        if not state.auth_budget.take(("mini",request.client.host),30,60):
            return JSONResponse({"error":"Повторите вход позже."},429)
        return {"session":await auth.launch(pool,data["init"],preview.mini_key if preview else config.BOT_TOKEN)}
    if mini:
        browser=session_token
    if op.startswith("google-"):
        if not google.enabled() or preview or not browser:
            raise Invalid("Вход через Google не подключён.")
        if not state.auth_budget.take(("google",auth.browser_hash(browser)),20,300):
            raise Invalid("Слишком много попыток. Попробуйте позже.")
        uid=await auth.session(pool,session_token,mini)
        binding=account_merge.proof("client",session_token) if uid else auth.browser_hash(browser)
        if op=="google-start":
            if bool(uid)!=(data.get("attach") is True) or mini and not uid:
                raise Invalid("Обновите страницу.")
            return await google.begin(pool,binding,uid,mini)
        if op=="google-authorize" and not mini:
            return await google.authorize(pool,data["key"],browser)
        if op=="google-callback" and not mini:
            result=await google.callback(pool,data["state"],data["code"],browser,binding)
        elif op=="google-finish" and not mini and not uid:
            result=await google.finish(pool,UUID(data["id"]),binding,data["code"].strip(),
                                       accepted=data.get("accepted") is True)
        elif op=="google-finish" and mini and uid:
            result=await google.finish(pool,UUID(data["id"]),binding,data["code"].strip())
        else:
            raise Invalid("Начните вход заново.")
        if result.get("invalid"):
            raise Invalid("Проверьте код подтверждения Google.")
        if result.get("session"):
            response=JSONResponse({"ok":True})
            cookie(response,SESSION,result["session"],preview,14*86400)
            return response
        return result
    if op in ("signin","verify") and not mini:
        if not browser or len(browser)>96:
            raise Invalid("Разрешите cookie и перезагрузите страницу.")
        if op=="signin":
            channel=data["channel"]
            email=data.get("email","")
            if channel=="password":
                if not isinstance(email,str):
                    raise Invalid("Проверьте адрес электронной почты.")
                subject=auth.address(email)
                if (not state.auth_budget.take(("password-ip",ip),24,300) or
                        not state.auth_budget.take(("password-email",auth.browser_hash(subject)),6,300)):
                    return JSONResponse({"error":"Слишком много попыток. Попробуйте позже или получите код на почту."},429)
                await turnstile.verify(data,ip,"password")
                token=await auth.password_login(pool,subject,data.get("password"))
                if session_token:
                    await auth.logout(pool,session_token)
                response=JSONResponse({"ok":True})
                cookie(response,SESSION,token,preview,14*86400)
                return response
            if channel!="email" and not state.auth_budget.take(auth.browser_hash(browser),8,300):
                return JSONResponse({"error":"Превышен лимит запросов. Повторите позже."},429)
            if channel=="email":
                if data.get("register") is True:
                    if data.get("accepted") is not True:
                        raise legal.ConsentRequired()
                    auth.password_input(data.get("password"))
                await turnstile.verify(data,ip,"mail")
            return await auth.begin(pool,browser,channel,email,data.get("ref",""),preview=preview,ip=ip)
        rid=UUID(data["id"])
        if turnstile.client_config() and not await pool.fetchval("""SELECT 1 FROM telegram_login_requests
            WHERE id=$1 AND browser_hash=$2 AND email IS NULL AND telegram_id IS NOT NULL""",
            rid,auth.browser_hash(browser),timeout=3):
            await turnstile.verify(data,ip,"confirm")
        token=await auth.complete(pool,browser,rid,data["code"].strip(),
                                  accepted=data.get("accepted") is True,password=data.get("password"))
        if not token:
            raise Invalid("Неверный код. После пяти попыток потребуется новый.")
        if session_token:
            await auth.logout(pool,session_token)
        response=JSONResponse({"ok":True})
        cookie(response,SESSION,token,preview,14*86400)
        return response

    uid=await auth.session(pool,session_token,mini)
    if uid is None:
        return JSONResponse({"error":"Войдите в личный кабинет."},401)
    if op=="set-password":
        if not state.auth_budget.take(("set-password",uid),5,300):
            return JSONResponse({"error":"Попробуйте изменить пароль через несколько минут."},429)
        return await auth.set_password(pool,uid,session_token,mini,data.get("password"))
    if op=="session-count":
        return {"others":await auth.other_sessions(pool,uid,session_token)}
    if op=="logout-others":
        return await auth.revoke_others(pool,uid,session_token,mini)
    if op=="logout" and mini:
        return JSONResponse({"error":"В Telegram выход не требуется."},403)
    if op=="logout":
        await auth.logout(pool,session_token)
        response=JSONResponse({"ok":True})
        response.delete_cookie(SESSION)
        return response
    if op=="me":
        if data.get("section")=="draws":
            async with pool.acquire(timeout=3) as c:
                if data.get("action")=="read":
                    return await customer.acknowledge_win(c,uid,integer(data["draw_id"]),data["numbers"])
                if "draw_id" in data:
                    return await customer.draw_page(c,uid,only=integer(data["draw_id"]))
                return await customer.draw_page(c,uid,integer(data["before"]))
        view=await customer.cabinet(pool,uid)
        if preview:
            preview.present_devices(view)
        return view
    if op=="order":
        return public_order(await checkout.read(pool,uid,UUID(data["id"]),channel=channel),preview)
    if op=="preview-pay" and preview:
        return await preview.pay(pool,uid,UUID(data["id"]))
    if op=="preview-device" and preview:
        return await preview.device(pool,uid,integer(data["sid"]))
    if op in ("attach","attach-verify"):
        if op=="attach":
            await turnstile.verify(data,ip,"mail")
            return await auth.begin(pool,browser,"email",data["email"],"",preview=preview,attach=uid,ip=ip)
        token=await auth.complete(pool,browser,UUID(data["id"]),data["code"].strip(),uid,
                                  mini=mini,keep_token=session_token)
        if not token:
            raise Invalid("Проверьте код.")
        return {"ok":True}
    if op=="merge":
        if data.get("id"):
            data["id"]=UUID(data["id"])
        if data.get("step")=="begin" and not state.auth_budget.take(("merge-lookup",uid),12,300):
            raise Invalid("Слишком много проверок адреса. Повторите через несколько минут.")
        if data.get("step")=="begin" and turnstile.client_config() and await pool.fetchval(
                "SELECT tg_id IS NOT NULL AND email IS NULL AND google_id IS NULL FROM users WHERE user_id=$1",uid,timeout=3):
            await turnstile.verify(data,ip,"mail")
        result=await auth.merge(pool,uid,session_token,data["step"],data,preview=preview,mini=mini,ip=ip)
        if result is None:
            raise Invalid("Неверный код. После пяти попыток потребуется новый.")
        if result.get("done") and not mini:
            response=JSONResponse(result)
            response.delete_cookie(SESSION)
            return response
        return result
    if op=="purchase":
        p=checkout.Purchase.model_validate(data["intent"])
        sender = preview.invoice if preview else None
        result=await customer.purchase(pool,uid,p,data.get("stamp"),channel=channel,sender=sender)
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
            return await customer.quote(c,uid,checkout.Purchase.model_validate(data["intent"]),channel=channel)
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
