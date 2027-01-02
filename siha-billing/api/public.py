"""Public assets are explicitly listed. No static mount of the staff frontend."""
import asyncio
import html
import logging
import re
import secrets
from pathlib import Path
from fastapi import APIRouter,Request
from fastapi.responses import Response,FileResponse,HTMLResponse
from stores import project_settings as project, customer, customer_auth, raffle, site_content_store, legal
from api.customer import BROWSER,SESSION,cookie

router=APIRouter()
assets=Path(__file__).resolve().parents[1]/"frontend"
public=assets/"public"
log=logging.getLogger(__name__)


@router.get("/")
@router.get("/google")
@router.get("/google/callback")
@router.get("/login")
@router.get("/cabinet")
@router.get("/payment/success")
@router.get("/payment/failed")
@router.get("/privacy")
@router.get("/terms")
async def page(request:Request):
    src=await asyncio.to_thread((public/"shell.html").read_text,"utf-8")
    v=project.values()
    page_name=request.url.path.lstrip("/")
    if page_name in legal.DOCUMENTS:
        # Standalone public document. No Telegram launch, session, catalog or JS required.
        doc=await legal.published(request.app.state.db,page_name,web=True)
        title=legal.TITLES[page_name]
        doc=doc.removeprefix("<b>"+title+"</b>").lstrip()
        src=src.replace("<title>__BRAND__</title>",f"<title>{title} · __BRAND__</title>")
        src=src.replace('<script type="module" src="/assets/site.js"></script>',"")
        src=src.replace("__BRAND__",html.escape(v["brand_name"])).replace("__DESCRIPTION__",html.escape(v["description"]))
        return HTMLResponse(src.replace('<p role="status">Загружаем…</p>',
            f'<article class="article stack" data-document="{page_name}"><h1>{title}</h1>'
            f'<div class="copy legal-text">{doc}</div></article>'))
    out=HTMLResponse(src.replace("__BRAND__",html.escape(v["brand_name"])).replace("__DESCRIPTION__",html.escape(v["description"])))
    if not request.cookies.get(BROWSER) or request.url.path in ("/login","/cabinet","/google"):
        cookie(out,BROWSER,request.cookies.get(BROWSER) or secrets.token_urlsafe(32),request.app.state.preview,14*86400)
    return out


@router.get("/assets/{name}")
async def asset(name:str):
    if name in {"admin_help.css","admin_help.js","time.js"}:
        return FileResponse(assets/"static"/name)
    if name in {"LiberationSerif-Regular.ttf","LiberationSans-Regular.ttf","LiberationSans-Bold.ttf","imperial.css","site.css","site.js","connect.js","account.js","telegram.js","seal.svg","seal-crown.svg","crown.svg"}:
        return FileResponse(public/name)
    if name in ("favicon","logo"):
        data=project.values()[name]
        if data:
            import base64
            return Response(base64.b64decode(data.partition(",")[2]),media_type="image/png")
        return FileResponse(public/"crown.svg")
    return Response(status_code=404)


@router.get("/media/{kind}/{name}")
async def media(request:Request,kind:str,name:str):
    if kind in {"bot","pay","landing"} and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}\.(?:png|webp|jpg|jpeg|gif|mp4)",name):
        row=await request.app.state.db.fetchrow("SELECT mime,content FROM project_media WHERE kind=$1 AND name=$2",kind,name,timeout=4)
        if row:
            return Response(row["content"],media_type=row["mime"])
    return Response(status_code=404)


async def published(pool):
    from bot import bot_content
    from core import config
    commission=await asyncio.to_thread(lambda: f"{config.REFUND_COMMISSION_PERCENT:.0f}")
    howto=project.render(project.current("howto"))
    keys={"privacy_policy","terms_of_service"}
    for rows in howto["sets"].values():
        keys.update(it["text_key"] for it in rows if it.get("text_key"))
    rows=await pool.fetch("SELECT key,text FROM bot_messages WHERE key=ANY($1::text[])",list(keys),timeout=3)
    messages={r["key"]:r["text"] for r in rows}
    def plain(k):
        value=messages.get(k) or bot_content.DEFAULT_MESSAGES.get(k,"")
        if isinstance(value,dict):
            value=value.get("text","")
        value=project.expand(value).replace("{refund_commission}",commission)
        value=re.sub(r"\[\[[^|\]]+\|[^\]]+\]\]","",value)
        return html.unescape(re.sub(r"<[^>]*>","",value)).strip()
    for steps in howto["sets"].values():
        for it in steps:
            if it.get("text_key"):
                it["text"]=plain(it["text_key"])
    descriptions={k:spec["ru"] for k,spec in site_content_store.CLIENT_COPY.items() if not spec["placeholders"]}
    custom=await pool.fetch("SELECT key,value FROM site_content WHERE lang='ru' AND key=ANY($1::text[])",
                            ["client."+k for k in descriptions],timeout=3)
    for row in custom:
        if row["value"].strip():
            descriptions[row["key"].removeprefix("client.")]=row["value"].strip()
    return dict(howto=howto,privacy=plain("privacy_policy"),terms=plain("terms_of_service"),copy=descriptions)


async def current_catalog(state,uid=None):
    # Only public tariff data is cached. Never share a user's ticket balance.
    version,context=await asyncio.gather(
        state.db.fetchval("SELECT revision FROM offer_revision WHERE id=1",timeout=3),
        raffle.ticket_context(state.db,uid))
    if state.catalog[0]!=version:
        async with state.catalog_lock:
            if state.catalog[0] is None or state.catalog[0]<version:
                async with state.db.acquire(timeout=3) as c,c.transaction(isolation="repeatable_read",readonly=True):
                    latest=await c.fetchval("SELECT revision FROM offer_revision WHERE id=1",timeout=3)
                    state.catalog=(latest,await customer.catalog(c))
    catalog=state.catalog[1]
    return dict(catalog,draw_active=context is not None,
                ticket_counts=raffle.catalog_tickets(catalog["plans"],context))


@router.get("/api/site")
async def site(request:Request):
    state=request.app.state
    pool=state.db
    public_values={key:v for key,v in project.values().items()
                   if key in ("brand_name","description","channel_url","support_email","bot_url","cabinet_url")}
    public_values["support_url"]=project.support_link()
    from stores import auth_policy
    from core import turnstile
    out=dict(turnstile=turnstile.public_key(),password_policy=auth_policy.public(),brand=public_values,apps=project.render(project.current("apps")),
             landing=project.render(project.current("landing")),preview=bool(state.preview))
    if state.preview:
        out["preview_labels"]=state.preview.labels
    from stores import google_oidc
    out["google"]=not state.preview and google_oidc.enabled()
    try:
        uid=await customer_auth.session(pool,*customer_auth.token_from(request))
    except Exception as exc:
        log.error("Public session unavailable: %s",type(exc).__name__)
        uid=None
    out["signed"]=bool(uid)
    calls={"catalog":current_catalog(state,uid),"content":published(pool)}
    for key,value in zip(calls,await asyncio.gather(*calls.values(),return_exceptions=True)):
        if isinstance(value,Exception):
            log.error("Public %s unavailable: %s",key,type(value).__name__)
            out[key]=None
        else:
            out[key]=value
    return out


@router.get("/sub/{token}")
async def subscribe(request:Request,token:str):
    return await request.app.state.guard.serve(token,request.headers)


@router.get("/connect/{token}")
@router.get("/app/{app_id}/{token}")
@router.get("/connect/{app_id}/{token}")
async def connect(request:Request,token:str,app_id:str=""):
    from core import config, sub_guard
    state=request.app.state
    matched=state.guard.verify(token)
    if not matched:
        return sub_guard.fail(404)
    prefix=""
    if app_id:
        catalog=project.current("apps")
        active={row["app"] for group in catalog["os_layout"].values() for row in group}
        prefix=customer.IMPORT_PREFIX.get(catalog["apps"].get(app_id,{}).get("encoder"))
        if app_id not in active or not prefix:
            return sub_guard.fail(404)
    if not await state.guard.allowed(matched[0],None):
        return sub_guard.fail(429)
    query="""SELECT s.device_id FROM subscriptions s JOIN subscription_rights r USING(id)
        WHERE s.id=$1 AND s.slot_mode AND s.link_version=$2 AND r.access IN ('FULL','LIFELINE')"""
    did=await state.db.fetchval(query,*matched,timeout=3)
    if not did:
        return sub_guard.fail(404)
    base=state.preview.base if state.preview else config.CABINET_BASE_URL
    if not base:
        return sub_guard.fail(503)
    url=base.rstrip("/")+"/sub/"+token
    if prefix:
        # Import paths take an entire HTTPS URL, not a percent-encoded query parameter.
        location=prefix+url
        if not state.preview and await state.db.fetchval(
                "SELECT links_beta FROM billing_settings WHERE id=1",timeout=3) is True:
            from core import app_links
            link=await app_links.build_app_link_cached(did,app_id,url)
            if link.encrypted and link.deeplink and link.deeplink.startswith(prefix.split("://")[0]+"://"):
                location=link.deeplink
        if not await state.db.fetchval(query,*matched,timeout=3):
            return sub_guard.fail(404)
        return Response(status_code=302,headers={"Location":location,"Cache-Control":"no-store"})
    image='<img class="qr" src="'+await asyncio.to_thread(customer.qr,url)+'" alt="QR-код">'
    if not await state.db.fetchval(query,*matched,timeout=3):
        return sub_guard.fail(404)
    return HTMLResponse(f"""<!doctype html><html lang="ru"><meta charset="utf-8">
      <meta name="viewport" content="width=device-width,initial-scale=1">
      <title>{html.escape(project.brand())}</title><link rel="stylesheet" href="/assets/imperial.css">
      <link rel="stylesheet" href="/assets/site.css"><main class="wrap"><section class="panel auth stack">
      <h2>{html.escape(project.brand())}</h2>{image}
      <button id="copy-url" type="button" class="button">Скопировать ссылку</button>
      <p>Отсканируйте QR-код или вставьте ссылку в приложение. Не передавайте адрес другим людям.</p>
      <code class="copy" id="sub-url" style="overflow-wrap:anywhere;user-select:all">{html.escape(url)}</code><a class="link" href="/cabinet">Мой кабинет</a>
      </section></main><script src="/assets/connect.js" defer></script></html>""")
