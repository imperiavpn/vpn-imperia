"""Only the owner can provision a widget. Clients receive the verifier key via the broker."""
import asyncio
import logging
import os
import re

import httpx

from core import config, runtime_services
from stores import project_settings
from stores.pricing import Invalid

log=logging.getLogger(__name__)
VERIFY="https://challenges.cloudflare.com/turnstile/v0/siteverify"
KEY=re.compile(r"[A-Za-z0-9_-]{12,256}")
RIGHT="Для создания виджета нужно право Account → Turnstile → Edit. Проверьте также Account ID и IP-фильтр токена или введите ключи вручную."
lock=asyncio.Lock()


def client_config():
    record=runtime_services.profile("turnstile")
    if record.get("disabled") or (not record and not runtime_services.managed()):
        return {}
    values=record.get("values",{})
    if not values.get("TURNSTILE_SECRET") or not values.get("TURNSTILE_SITE"):
        raise Invalid("Проверка Cloudflare временно недоступна. Повторите позже.")
    return values


def public_key():
    try:
        return client_config().get("TURNSTILE_SITE","")
    except Invalid:
        return None  # The verification endpoint still fails closed.


async def verify(data,ip,action,*,transport=None):
    cfg=client_config()
    if not cfg:
        return
    token=data.get("cf-turnstile-response")
    if not isinstance(token,str) or not 1<=len(token)<=2048:
        raise Invalid("Подтвердите, что вы человек.")
    try:
        async with httpx.AsyncClient(transport=transport,trust_env=False,timeout=7,follow_redirects=False) as client:
            response=await client.post(VERIFY,data={"secret":cfg["TURNSTILE_SECRET"],"response":token,"remoteip":ip})
            response.raise_for_status()
            result=response.json()
    except (ValueError,httpx.HTTPError) as exc:
        log.warning("Siteverify unavailable (%s)",type(exc).__name__)
        raise Invalid("Cloudflare не ответил. Повторите проверку позже.") from None
    if (not isinstance(result,dict) or result.get("success") is not True or
            result.get("hostname")!=config.MAIN_DOMAIN or result.get("action")!=action):
        raise Invalid("Проверка Cloudflare не пройдена или устарела. Пройдите её ещё раз.")


def status():
    from core import owner,services
    result=dict(enabled=False,sitekey="",has_secret=False,domain=config.MAIN_DOMAIN)
    if os.getenv("IMPERIA_OWNER_DIR"):
        with owner.db() as c:
            row=c.execute("SELECT * FROM integrations WHERE kind='turnstile'").fetchone()
            if row:
                record=services.metadata(row)
                result.update(enabled=bool(row["enabled"]),sitekey=record["values"]["TURNSTILE_SITE"],
                              has_secret=bool(record["credentials"].get("TURNSTILE_SECRET")))
    return result


ACCOUNT=re.compile(r"[a-fA-F0-9]{32}")
LOOKUP="Не удалось однозначно определить аккаунт Cloudflare. Укажите Account ID в Интеграциях."
NO_SECRET="Виджет проекта уже есть, но Cloudflare не вернул доступный секрет. Введите Site Key и Secret Key вручную. Дубликат не создан."


def _profile():
    # The DNS adapter requires an account ID. Widget discovery can also use token-only profiles.
    from core import owner,services
    with owner.db() as c:
        row=c.execute("SELECT * FROM integrations WHERE kind='cloudflare' AND enabled=1").fetchone()
        if not row:
            raise Invalid("Включите сервис Cloudflare API в Интеграциях.")
        data=services.decode(row)
    token=data.get("CF_INSTALL_TOKEN","")
    account=(data.get("CF_ACCOUNT_ID") or "").strip().lower()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{20,512}",token):
        raise Invalid("Проверьте токен Cloudflare API в Интеграциях.")
    if account and not ACCOUNT.fullmatch(account):
        raise Invalid(LOOKUP)
    return dict(CF_INSTALL_TOKEN=token,CF_ACCOUNT_ID=account)


def _root(host):
    # The Beget host has libpsl and its local public suffix list. No downloads.
    import ctypes
    try:
        lib=ctypes.CDLL("libpsl.so.5")
        lib.psl_builtin.restype=ctypes.c_void_p
        lib.psl_registrable_domain.argtypes=(ctypes.c_void_p,ctypes.c_char_p)
        lib.psl_registrable_domain.restype=ctypes.c_char_p
        ctx=lib.psl_builtin()
        if ctx:
            result=lib.psl_registrable_domain(ctx,host.encode("ascii"))
            if result:
                return result.decode("ascii")
    except (OSError,AttributeError):
        log.warning("libpsl unavailable for Cloudflare zone lookup")
    parts=host.split(".")
    # Avoid guessing the registrar boundary for multi-part country suffixes.
    if len(parts)>2 and len(parts[-1])==2 and len(parts[-2])<=3:
        raise Invalid(LOOKUP)
    return ".".join(parts[-2:])


async def _pages(client,headers,path,*,params=None,discovery=False):
    from core.node_cloudflare import CF
    seen=0
    for page in range(1,101):
        query={**(params or {}),"page":page,"per_page":20}
        res=await client.get(CF+path,headers=headers,params=query)
        if discovery and res.status_code in (401,403,404):
            return
        if res.status_code in (401,403):
            raise Invalid(RIGHT)
        data=res.json()
        rows=data.get("result")
        if not res.is_success or data.get("success") is not True or not isinstance(rows,list):
            raise Invalid("Не удалось проверить список Cloudflare. Создание остановлено.")
        for item in rows:
            if not isinstance(item,dict):
                raise Invalid("Неверный формат списка Cloudflare. Создание остановлено.")
            yield item
        info=data.get("result_info") or {}
        seen+=len(rows)
        if info.get("page",page)!=page:
            raise Invalid("Cloudflare вернул неожиданную страницу. Создание остановлено.")
        if info.get("total_pages") is not None:
            more=page<int(info["total_pages"])
        elif info.get("total_count") is not None:
            more=seen<int(info["total_count"])
        else:
            more=len(rows)>=int(info.get("per_page",20))
        if not more:
            return
        if not rows:
            break
    raise Invalid("Cloudflare вернул неполный список. Создание остановлено.")


async def _account(client,cf,host):
    if cf.account:
        if not ACCOUNT.fullmatch(cf.account):
            raise Invalid(LOOKUP)
        return cf.account
    root=await asyncio.to_thread(_root,host)
    zones=[z async for z in _pages(client,cf.headers,"/zones",params={"name":root},discovery=True)
           if str(z.get("name",root)).lower().rstrip(".")==root]
    ids={z.get("account",{}).get("id") for z in zones}
    if not ids or ids=={None}:
        ids={a.get("id") async for a in _pages(client,cf.headers,"/accounts",discovery=True)}
    if len(ids)!=1 or not ACCOUNT.fullmatch(str(next(iter(ids)))):
        raise Invalid(LOOKUP)
    return ids.pop()


def _labels(host):
    brand=project_settings.brand().strip()
    if not brand or len(host)>60:
        raise Invalid("Слишком длинное имя виджета. Укажите ключи вручную.")
    name=brand[:61-len(host)].rstrip()+" ("+host+")"
    labels={name}
    if brand.casefold() in {"vpn imperia","imperia vpn","imperia"}:
        labels.add("Imperia "+host)  # label used by the first version of this project
    return name,labels


def _matches(item,host,labels):
    return (item.get("name") in labels and isinstance(item.get("domains"),list) and
            any(isinstance(d,str) and d.lower().rstrip(".")==host for d in item["domains"]))


async def create_widget(*,transport=None):
    from core.node_cloudflare import CF,Cloudflare
    host=config.MAIN_DOMAIN.lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]+",host):
        raise Invalid("Проверьте домен проекта.")
    name,labels=_labels(host)
    cf=Cloudflare(await asyncio.to_thread(_profile),transport=transport)
    try:
        async with asyncio.timeout(25),cf.client(os.environ.get("IMPERIA_MASTER_IP"),10) as client:
            account=await _account(client,cf,host)
            path=f"/accounts/{account}/challenges/widgets"
            matched=False
            async for item in _pages(client,cf.headers,path):
                if not isinstance(item.get("domains"),list) or not item.get("name"):
                    raise Invalid("Неполные данные виджета Cloudflare. Создание остановлено.")
                if not _matches(item,host,labels):
                    continue
                matched=True
                site=item.get("sitekey","")
                if not KEY.fullmatch(site):
                    raise Invalid(NO_SECRET)
                response=await client.get(CF+path+"/"+site,headers=cf.headers)
                if response.status_code in (401,403):
                    raise Invalid(NO_SECRET)
                body=response.json()
                detail=body.get("result")
                if not response.is_success or not body.get("success") or not isinstance(detail,dict):
                    raise Invalid(NO_SECRET)
                if (detail.get("sitekey",site)!=site or not _matches({**item,**detail},host,labels)):
                    raise Invalid("Привязка виджета изменилась. Обновите список перед повтором.")
                secret=detail.get("secret") or ""
                if KEY.fullmatch(secret):
                    return site,secret,True
            if matched:
                raise Invalid(NO_SECRET)
            # The only Cloudflare write is a collection POST with the exact current hostname.
            res=await client.post(CF+path,headers=cf.headers,
                json={"domains":[host],"name":name,"mode":"managed"})
            if res.status_code in (401,403):
                raise Invalid(RIGHT)
            data=res.json()
            if not res.is_success or not isinstance(data,dict) or data.get("success") is not True:
                raise Invalid(f"Cloudflare HTTP {res.status_code}. "+RIGHT)
            result=data["result"]
            if result.get("domains",[host])!=[host] or result.get("name",name)!=name:
                raise Invalid("Проверьте домен созданного виджета в Cloudflare.")
            return result["sitekey"],result["secret"],False
    except Invalid:
        raise
    except (httpx.HTTPError,TimeoutError,TypeError,KeyError,AttributeError,ValueError) as exc:
        log.warning("Turnstile provisioning failed (%s)",type(exc).__name__)
        raise Invalid("Не удалось подтвердить создание. Проверьте виджеты в Cloudflare перед повтором.") from None


def _save(site,secret,enabled):
    from core import owner,services
    if type(enabled) is not bool or not isinstance(site,str) or not isinstance(secret,str):
        raise Invalid("Проверьте поля виджета.")
    site,secret=site.strip(),secret.strip()
    if not KEY.fullmatch(site) or (secret and not KEY.fullmatch(secret)):
        raise Invalid("Проверьте Site Key и Secret Key.")
    with owner.db(True) as c:
        row=c.execute("SELECT * FROM integrations WHERE kind='turnstile'").fetchone()
        old=services.metadata(row) if row else None
        if not secret:
            if not old or old["values"].get("TURNSTILE_SITE")!=site or not old["credentials"].get("TURNSTILE_SECRET"):
                raise Invalid("Для нового Site Key нужен Secret Key.")
        else:
            services.persist(c,"turnstile",{"TURNSTILE_SITE":site,"TURNSTILE_SECRET":secret})
        c.execute("UPDATE integrations SET enabled=? WHERE kind='turnstile'",(int(enabled),))
    if secret:
        services.prune()
    return status()


async def configure(body):
    if not os.getenv("IMPERIA_OWNER_DIR"):
        raise Invalid("Хранилище интеграций недоступно.")
    if lock.locked():
        raise Invalid("Настройки уже меняются. Обновите страницу через несколько секунд.")
    async with lock:
        reused=False
        if body.get("action")=="create":
            if (await asyncio.to_thread(status))["has_secret"]:
                raise Invalid("Виджет уже добавлен. Включите его или замените ключи вручную.")
            site,secret,reused=await create_widget()
            enabled=True
        elif body.get("action")=="save":
            site,secret,enabled=body.get("sitekey"),body.get("secret",""),body.get("enabled")
        else:
            raise Invalid("Неизвестное действие.")
        result=await asyncio.to_thread(_save,site,secret,enabled)
        return dict(result,reused=reused)
