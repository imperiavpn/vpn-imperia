"""Versioned project content. No file reads on a request or writes outside PostgreSQL."""
import asyncio
import base64
import contextvars
import copy
import html
import io
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)
FILES = {"apps.json":"apps", "landing.json":"landing", "howto.json":"howto",
         "payment_methods.json":"payments"}
SECTIONS = ("project", *FILES.values())
DEFAULT = dict(brand_name="VPN Imperia", description="VPN для ваших устройств",
               logo="", favicon="", profile_title="{brand_name}",
               profile_title_stopped="{brand_name} · Доступ ограничен",
               profile_title_lifeline="{brand_name} · Lifeline", server_description="{brand_name} Smart",
               bot_username="", support_bot_username="", support_email="", support_url="",
               channel_url="", cabinet_url="", fallback_cabinet_url="", appaz_publish_base_url="")
LINKED = dict(profile_title="profile_title", profile_title_stopped="profile_title_stopped",
              support_url="support_url", web_page_url="cabinet_url")
CONFIG = {k.upper():k for k in DEFAULT if k.endswith(("_url","_username","_email"))}
CONFIG.update(CABINET_BASE_URL="cabinet_url", BOT_URL="bot_url", SUB_WEB_PAGE_URL="cabinet_url",
              REFERRAL_URL_TEMPLATE="referral_template", SMTP_FROM_NAME="brand_name",
              UNISENDER_FROM_NAME="brand_name", APP_LINK_PROVIDER_NAME="brand_name")
RESERVED = set(CONFIG) | {k.upper() for k in DEFAULT} | {"PAYMENT_METHOD_PICKER_USERS"}
TITLES = {"profile_title","profile_title_stopped","profile_title_lifeline","server_description"}
KEYS = (set(DEFAULT) - TITLES - {"logo","favicon"}) | {"bot_url","support_bot_url"}
PUBLIC = re.compile(r"\{("+"|".join(sorted(KEYS))+r")\}")
_snapshot = {}
_pinned = contextvars.ContextVar("project_snapshot",default=None)

DDL = """
CREATE TABLE IF NOT EXISTS project_media(
 kind text NOT NULL CHECK(kind IN ('bot','pay','landing')), name text NOT NULL,
 mime text NOT NULL, content bytea NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(kind,name));
CREATE TABLE IF NOT EXISTS content_revisions(
 section text NOT NULL CHECK(section IN ('project','apps','howto','landing','payments')),
 revision bigint NOT NULL CHECK(revision>0), payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
 sources jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 actor text NOT NULL, PRIMARY KEY(section,revision));
CREATE TABLE IF NOT EXISTS project_settings(
 section text PRIMARY KEY, revision bigint NOT NULL,
 FOREIGN KEY(section,revision) REFERENCES content_revisions(section,revision));
CREATE OR REPLACE VIEW content_publications AS
 SELECT p.section,p.revision,r.payload,r.sources,r.created_at,r.actor
 FROM project_settings p CROSS JOIN LATERAL (
     SELECT payload,sources,created_at,actor FROM content_revisions
     WHERE section=p.section AND revision=p.revision LIMIT 1
 ) r;
CREATE OR REPLACE VIEW client_apps AS
 SELECT a.key AS id, a.value AS settings FROM content_publications p
 CROSS JOIN LATERAL jsonb_each(p.payload->'apps') a WHERE section='apps';
CREATE OR REPLACE VIEW client_app_platforms AS
 SELECT a.key AS platform, e.value->>'app' AS app_id, e.ordinality AS position
 FROM content_publications p CROSS JOIN LATERAL jsonb_each(p.payload->'os_layout') a
 CROSS JOIN LATERAL jsonb_array_elements(a.value) WITH ORDINALITY e
 WHERE p.section='apps';
CREATE OR REPLACE VIEW payment_methods AS
 SELECT m.value->>'id' AS id,m.ordinality AS position,m.value AS settings
 FROM content_publications p CROSS JOIN LATERAL jsonb_array_elements(p.payload->'methods')
 WITH ORDINALITY m WHERE p.section='payments';
"""

def snapshot():
    return _pinned.get() or _snapshot

@contextmanager
def pin():
    token = _pinned.set(_snapshot)
    try:
        yield
    finally:
        _pinned.reset(token)

def current(section):
    return snapshot().get(section,{}).get("data")

def revision():
    return snapshot().get("project",{}).get("revision",0)

def values(data=None):
    v = dict(DEFAULT if data is None and not current("project") else
             (current("project") if data is None else data))
    v.pop("auth_policy",None)
    for k in ("bot","support_bot"):
        v[k+"_url"] = "https://t.me/"+v[k+"_username"] if v[k+"_username"] else ""
    v["description"]=PUBLIC.sub(lambda m:v[m[1]],v["description"])
    v["referral_template"] = v["cabinet_url"]+"/?ref={user_short}" if v["cabinet_url"] else ""
    return v

def support_link(*, telegram=False):
    """Ignore a placeholder pointing to this project's own homepage."""
    settings=values()
    home=urlsplit(settings.get("cabinet_url") or "").hostname
    contacts=(settings.get("support_bot_url"),settings.get("support_url"))
    for link in (contacts if telegram else reversed(contacts)):
        if not link:
            continue
        target=urlsplit(link)
        if target.scheme!="https" or not target.hostname:
            continue
        if target.hostname==home and not target.path.strip("/"):
            continue
        return link
    return ""


def expand(text, data=None):
    if not text or not isinstance(text,str) or "{" not in text:
        return text
    v=values(data)
    return PUBLIC.sub(lambda m:v[m[1]],text)

def render(data, project=None):
    if isinstance(data,dict):
        return {k:render(v,project) for k,v in data.items()}
    if isinstance(data,list):
        return [render(v,project) for v in data]
    return expand(data,project)

async def referral_terms(c):
    row=await c.fetchrow("""SELECT referral_enabled,first_bonus,first_threshold,referral_percent
           FROM billing_settings WHERE id=1""",timeout=3)
    require(row,"Проверьте настройки биллинга.")
    return dict(row)

def reward_text(bonus,threshold,percent):
    parts=[]
    if bonus:
        parts.append(f"{bonus:g} ₽ за первый платёж друга строго больше {threshold:g} ₽")
    if percent:
        parts.append(f"{percent:g}% от оплат друга")
    return " · ".join(parts) or "Реферальные начисления сейчас отключены."

def brand():
    return values()["brand_name"]

def title(key):
    v=values()
    return expand(v[key],v)

def headers(key="profile_title",*,kind=None):
    value=title(key)
    if kind in ("happ","incy"):
        value=value[:25]
    return {"profile-title":"base64:"+base64.b64encode(value.encode()).decode()} if value else {}

def asset(key):
    encoded=values().get(key,"")
    if encoded:
        return encoded
    # Fixed local vector, never an externally loaded image.
    svg='<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#12171e"/><path fill="#edce91" d="M10 19l11 9 11-16 11 16 11-9-6 24H16zm7 28h30v5H17z"/></svg>'
    return "data:image/svg+xml;base64,"+base64.b64encode(svg.encode()).decode()

def admin_html(page):
    return (page.replace("__PROJECT_NAME__",html.escape(brand()))
            .replace("__PROJECT_DEFAULT__",asset("_default")).replace("__PROJECT_ICON__",asset("favicon")).replace("__PROJECT_LOGO__",asset("logo")))

class Invalid(ValueError):
    pass

def require(ok, message):
    if not ok:
        raise Invalid(message)

def url(value, label, *, origin=False, publish=False):
    if value=="":
        return ""
    require(isinstance(value,str) and len(value)<=1000 and value.isascii()
            and re.fullmatch(r"https://[A-Za-z0-9._~:/?&=+%-]+",value),
            label+" — укажите HTTPS-адрес без пробелов.")
    try:
        u=urlsplit(value)
        valid=u.port in (None,443) and u.hostname and not u.username and not u.password
    except ValueError:
        valid=False
    require(valid and re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}",u.hostname)
            and not re.search(r"(?i)(?:token|secret|pass(?:word)?|api[_-]?key|signature)=",value)
            and ".." not in u.path and not re.search(r"(?i)%0[ad]",value),
            label+" — проверьте домен и удалите секреты.")
    if origin or publish:
        require(not u.query and "?" not in value and u.path.rstrip("/")==("/appaz-deploy" if publish else ""),
                label+(" — нужен путь /appaz-deploy без токена и параметров." if publish else " — укажите только адрес сайта."))
        return value.rstrip("/")
    return value

def raster(value):
    if not value:
        return ""
    from PIL import Image, UnidentifiedImageError
    try:
        require(value.startswith("data:image/") and len(value)<900000, "Изображение слишком большое.")
        data=base64.b64decode(value.split(",",1)[1],validate=True)
        with Image.open(io.BytesIO(data),formats=["PNG","JPEG","WEBP"]) as img:
            require(max(img.size)<=2048 and not getattr(img,"is_animated",False),"Нужно изображение до 2048 px без анимации.")
            img.thumbnail((384,384))
            out=io.BytesIO()
            clean=img.convert("RGBA")
            clean.info.clear()
            clean.save(out,format="PNG")
            require(out.tell()<256*1024,"Уменьшите размер изображения до 256 КБ.")
            return "data:image/png;base64,"+base64.b64encode(out.getvalue()).decode()
    except (OSError,ValueError,IndexError,UnidentifiedImageError,Image.DecompressionBombError) as exc:
        raise Invalid("Выберите корректное изображение PNG, WebP или JPEG до 2048 px.") from exc

def check_upload(data, mime):
    from PIL import Image
    if mime=="video/mp4":
        require(data[4:8]==b"ftyp","Неверный файл MP4.")
        return
    require(mime in ("image/png","image/jpeg","image/gif","image/webp"),"Загрузите PNG, JPEG, GIF или WebP.")
    try:
        with Image.open(io.BytesIO(data),formats=[mime.split("/")[1].upper()]) as img:
            require(max(img.size)<=4096,"Размер картинки ограничен 4096 px.")
            img.verify()
    except (OSError,ValueError,SyntaxError,Image.DecompressionBombError) as exc:
        raise Invalid("Не удалось проверить изображение.") from exc


def validate_project(raw):
    from stores import auth_policy
    extra={}
    if isinstance(raw,dict) and "auth_policy" in raw:
        raw=dict(raw)
        extra["auth_policy"]=auth_policy.validate(raw.pop("auth_policy"))
    require(isinstance(raw,dict) and set(raw)==set(DEFAULT),"Проверьте состав настроек проекта.")
    v={}
    for k,s in raw.items():
        require(isinstance(s,str) and (not s or s.isprintable()),"Неверный формат настройки.")
        s=s.strip()
        if k in ("logo","favicon"):
            v[k]=raster(s)
            continue
        if k.endswith("_url"):
            s=url(s,{"channel_url":"Канал","support_url":"Поддержка","cabinet_url":"Кабинет",
                     "fallback_cabinet_url":"Резервный адрес","appaz_publish_base_url":"Публикации"}[k],
                  origin=k=="cabinet_url",publish=k=="appaz_publish_base_url")
        elif k.endswith("_username"):
            s=s.removeprefix("@")
            require(not s or re.fullmatch(r"[a-z0-9_]{2,29}bot",s,re.I),"Имя бота должно заканчиваться на bot.")
        elif k=="support_email":
            require(not s or (len(s)<=254 and re.fullmatch(r"[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,63}",s)),
                    "Проверьте почту поддержки.")
        else:
            require(len(s)<=(500 if k=="description" else 128) and not re.search("[<>&\"'\\\\]",s),
                    "Проверьте длину и специальные символы в названии, описании или заголовке.")
            require(not re.search("[{}]",PUBLIC.sub("",s) if k in TITLES or k=="description" else s)
                    and not (k=="description" and "{description}" in s),
                    "Неизвестная подстановка в настройках бренда.")
        v[k]=s
    require(not re.search(r"(?i)siha\s?vpn",v["brand_name"]),"Укажите название нового проекта.")
    require(v["brand_name"] and len(v["brand_name"])<=64,"Название проекта обязательно, максимум 64 символа.")
    require(all(len(expand(v[k],v).encode())<=512 for k in TITLES),"Заголовок после подстановки слишком длинный.")
    return {**v,**extra}

SECTIONS_UI = {
 "hero":("eyebrow title_line1 title_line2 subtitle cta_primary cta_secondary marquee",""),
 "stats":("","value label"),"steps":("head","icon title text"),
 "locations":("head","flag name status"),"ru_services":("head","icon name"),
 "features":("head","icon title text"),"apps":("head",""),
 "pricing":("head","plan_id badge title description features highlight"),
 "faq":("head","q a"),"footer":("text","")}
def text_field(s,limit=2500):
    require(isinstance(s,str) and len(s)<=limit and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]",s),
            "Проверьте длину и формат текста.")
    require(not re.search(r"(?i)siha\s?vpn|(?:\d\s*(?:₽|руб\.?))",s),
            "Название проекта подставляйте через {brand_name}, цены берутся из тарифов.")
    return s.strip()

def local_image(s,video=False):
    if s and not (video and s=="off"):
        require(isinstance(s,str) and re.fullmatch(r"/(?:media/(?:landing|bot|pay)|api/brand)/[a-zA-Z0-9_-]+\.(png|webp|jpg|jpeg|gif"+("|mp4" if video else "")+r")",s),
                "Используйте загруженное локальное изображение.")
    return s

def validate_apps(data):
    apps,layout=data.get("apps"),data.get("os_layout")
    require(isinstance(apps,dict) and isinstance(layout,dict) and len(apps)<=80 and len(layout)<=32,
            "Нужны приложения и список платформ.")
    clean={}
    for key,app in apps.items():
        require(re.fullmatch(r"[a-z0-9_-]{1,32}",key) and key not in ("__proto__","constructor","prototype")
                and isinstance(app,dict),"Неверный код приложения.")
        title=text_field(app.get("title",""),80)
        encoder=app.get("encoder",key)
        slots=app.get("link_slots",1)
        require(set(app)<={"title","encoder","store","link_slots","logo"} and title and encoder in ("plain","incy","happ","v2raytun")
                and type(slots) is int and 1<=slots<=3,"Проверьте название, формат импорта и число ссылок приложения.")
        stores=app.get("store",{})
        require(isinstance(stores,dict) and len(stores)<=40,"Неверный список магазинов.")
        for platform,link in stores.items():
            require(re.fullmatch(r"[\w .()+/-]{1,48}",platform) and platform not in ("__proto__","constructor","prototype"),
                    "Укажите название магазина.")
            url(link,"Магазин")
        clean[key]=dict(title=title,encoder=encoder,store=stores,logo=local_image(app.get("logo","")),link_slots=slots)
    visible=set()
    for oskey,items in layout.items():
        require(re.fullmatch(r"[\w .()+-]{1,32}",oskey) and oskey not in ("__proto__","constructor","prototype")
                and isinstance(items,list) and items,"Укажите ОС и приложения для неё.")
        seen=set()
        for item in items:
            key=item["app"]
            require(key in apps and key not in seen and set(item)<={"app","badge"},"Приложение отсутствует или повторяется на одной платформе.")
            seen.add(key)
            text_field(item.get("badge",""),48)
        visible.update(seen)
    require(visible==set(clean),"Для каждого приложения нужна хотя бы одна платформа.")
    order=data.get("order",list(clean))
    require(isinstance(order,list) and len(order)==len(clean) and set(order)==set(clean),
            "Проверьте порядок приложений.")
    return {"apps":clean,"os_layout":layout,"order":order}

def validate_howto(data,apps):
    from bot import bot_content as bc
    devices=data.get("devices",[])
    sets=data.get("sets",{})
    require(isinstance(devices,list) and isinstance(sets,dict),"Неверная структура инструкции.")
    clean=bc.normalize_howto_devices(devices)
    require(len(clean)==len(devices) and all(d["os"] in apps["os_layout"] for d in clean),
            "Проверьте устройства инструкции и соответствие платформам приложений.")
    known=[o["key"] for o in bc.howto_set_options(apps["os_layout"],apps["apps"],[d["key"] for d in clean])]
    for k,cards in sets.items():
        require(k in known and isinstance(cards,list) and 1<=len(cards)<=12,
                "Инструкция ссылается на отсутствующее приложение или пуста. Проверьте набор "+k[:64])
        for card in cards:
            t=text_field(card.get("text",""),4096)
            local_image(card.get("media",""),True)
            require(not card.get("text_key") or card["text_key"] in bc.DEFAULT_MESSAGES,"Выберите текст из списка.")
            for b in card.get("buttons",[]):
                require(text_field(b["text"],64) and url(b["url"],"Кнопка инструкции"),"Для кнопки нужны название и URL.")
            require(len(card.get("buttons",[]))<=6 and all(b in bc.HOWTO_BLOCKS for b in card.get("blocks",[])),
                    "Проверьте блоки и число кнопок инструкции.")
    result,bad=bc.normalize_howto(data,known)
    require(not bad and all(len(result["sets"][k])==len(cards) for k,cards in sets.items()),
            "Заполните все карточки инструкции или удалите пустые.")
    return dict(sets=result.get("sets",{}),devices=clean)

def validate_landing(data,plans):
    require(data.keys()<=SECTIONS_UI.keys(),"Неизвестный блок лендинга.")
    seen=set()
    for key,section in data.items():
        names,items=SECTIONS_UI[key]
        fields=names.replace("head","title subtitle eyebrow").split()
        require(isinstance(section,dict) and type(section.get("visible",True)) is bool
                and type(section.get("position",0)) is int and 0<=section.get("position",0)<len(SECTIONS_UI)
                and section.keys()<=set(fields+["visible","items","position"]),"Проверьте поля блока "+key)
        rows=section.get("items",[])
        require(isinstance(rows,list) and len(rows)<=60 and (not rows or items),
                "Для приложений используйте единственный реестр в разделе «Бот».")
        for record,keys in [(section,fields)]+[(r,items.split()) for r in rows]:
            require(isinstance(record,dict) and (record is section or record.keys()<=set(keys)),"Неизвестное поле карточки.")
            if record is not section:
                require(any(record.get(k) for k in keys),"Удалите пустые карточки.")
            for name in keys:
                if name=="plan_id":
                    pid=int(record[name])
                    require(pid in plans and pid not in seen,"Выберите доступный публичный тариф без повторов.")
                    seen.add(pid)
                elif name=="highlight":
                    require(type(record.get(name,False)) is bool,"Неверное выделение тарифа.")
                elif name in ("marquee","features"):
                    require(isinstance(record.get(name,[]),list),"Нужен список строк.")
                    for x in record.get(name,[]):
                        text_field(x,256)
                elif name=="icon" and record.get(name,"").startswith(("/","http")):
                    local_image(record[name])
                else:
                    t=text_field(record.get(name,""))
                    require(not re.search("[{}]",PUBLIC.sub("",t)),"Неизвестная подстановка в блоке "+key)
    return data

def test_payment_ids(value):
    """Keep bigint identifiers as decimal strings through the browser round trip."""
    if isinstance(value,str):
        value=[v.strip() for v in re.split(r"[,\r\n]",value) if v.strip()]
    require(isinstance(value,list) and len(value)<=200,"Можно указать до 200 ID в каждом списке.")
    require(all(isinstance(v,str) and re.fullmatch(r"[1-9][0-9]{0,18}",v)
                and int(v)<2**63 for v in value),
            "Для тестовой оплаты укажите положительные числовые ID через запятую или с новой строки.")
    return list(dict.fromkeys(value))


def validate_payments(data):
    from stores import payments
    raw=data.get("methods")
    require(isinstance(raw,list) and len(raw)<=60,"Проверьте число способов оплаты.")
    rows=payments.parse_methods(raw,only_enabled=False)
    require(len(rows)==len(raw),"Укажите уникальные коды, название и провайдера для каждой строки.")
    for row,item in zip(rows,raw):
        require(row["code"] in {k for k,_ in payments.PROVIDER_CODES[row["provider"]]},
                "Выберите код метода у провайдера.")
        allowed={"id","title","code","provider","emoji","icon","enabled","site","bot","mini"}
        if row["provider"]=="test":
            for k in ("account_ids","telegram_ids"):
                allowed.add(k)
                row[k]=test_payment_ids(item.get(k,[]))
            require(all(type(item.get(k)) is bool for k in ("enabled","site","bot","mini")),
                    "Явно выберите каналы тестовой оплаты.")
        if row["provider"]=="stars":
            from stores import star_rates
            allowed.update(star_rates.DEFAULT)
            row.update(star_rates.settings(item))
        require(item.keys()<=allowed,
                "Используйте только поля способа оплаты. Секреты хранятся в интеграциях.")
        text_field(row["title"],96)
        text_field(row["emoji"],24)
        require(not re.search(r"[<>]",row["title"]+row["emoji"]),"Укажите подпись способа без HTML.")
        local_image(item.get("icon",""))
        for k in ("enabled","site","bot"):
            require(type(item.get(k,True)) is bool,"Проверьте флаги способа оплаты.")
            row[k]=item.get(k,True)
        # Old revisions had one Telegram flag. Persist an independent flag on the next save.
        row["mini"]=item.get("mini",row["bot"])
        require(type(row["mini"]) is bool,"Проверьте флаг Mini App.")
    require(sum(r["provider"]=="test" for r in rows)<=1,
            "Используйте один способ тестовой оплаты с двумя списками ID.")
    require(sum(r["provider"]=="stars" and r["enabled"] for r in rows)<=1,
            "Оставьте один активный способ оплаты Telegram Stars.")
    return {"methods":rows}

def normalize(section,data,documents,plans):
    require(isinstance(data,dict),"Ожидается заполненная форма.")
    try:
        if section=="project":
            return validate_project(data)
        if section=="apps":
            result=validate_apps(data)
            validate_howto(documents["howto"],result)
            return result
        if section=="howto":
            return validate_howto(data,documents["apps"])
        if section=="payments":
            return validate_payments(data)
        if section=="landing":
            return validate_landing(data,plans)
    except Invalid:
        raise
    except (ValueError,TypeError,KeyError,AttributeError,IndexError) as exc:
        raise Invalid("Проверьте значения полей формы.") from exc
    raise Invalid("Неизвестный раздел.")

def encode(data):
    return json.dumps(data,ensure_ascii=False,allow_nan=False)

CATALOG="""SELECT id,name,description,duration_days,price_tiers,base_tickets FROM plans p
 WHERE is_active AND NOT is_private AND billing_period='term' AND price_tiers IS NOT NULL
 AND EXISTS(SELECT FROM plan_pools WHERE plan_id=p.id) ORDER BY sort_order,id"""

async def catalog(c):
    return {r["id"]:dict(r,price_tiers=json.loads(r["price_tiers"]) if isinstance(r["price_tiers"],str)
                         else r["price_tiers"]) for r in await c.fetch(CATALOG,timeout=4)}

async def read(c):
    rows=await c.fetch("SELECT section,revision,payload,sources FROM content_publications",timeout=4)
    state={r["section"]:dict(revision=r["revision"],data=json.loads(r["payload"]),
                             sources=json.loads(r["sources"])) for r in rows}
    if set(state)!=set(SECTIONS):
        raise RuntimeError("project settings migration required")
    return state

def install(state):
    global _snapshot
    if all(v["revision"]>=_snapshot.get(k,{}).get("revision",0) for k,v in state.items()):
        _snapshot=state

async def refresh(pool):
    install(await read(pool))

_CHANNEL = "imperia:project:invalidate:v1"
_RECHECK_SECONDS = 2


async def _notify():
    # Only a wake-up signal. PostgreSQL owns both the revision and the contents.
    from core import redis_store
    try:
        async with asyncio.timeout(0.6):
            client = await redis_store.get_redis()
            await client.publish(_CHANNEL, "refresh")
    except Exception as exc:
        log.warning("project invalidation unavailable (%s), using revision checks", type(exc).__name__)


async def monitor(pool):
    from core import redis_store
    wake = asyncio.Event()
    listener = asyncio.create_task(redis_store.pubsub_listen_forever(
        _CHANNEL, lambda _: wake.set(), name="project settings", logger=log, on_cycle=wake.set))
    try:
        while True:
            # Coalesce simultaneous saves. Recheck even if the notification was lost.
            try:
                async with asyncio.timeout(_RECHECK_SECONDS):
                    await wake.wait()
            except TimeoutError:
                pass
            wake.clear()
            try:
                rows = await pool.fetch("SELECT section,revision FROM project_settings", timeout=3)
                if {r["section"]: r["revision"] for r in rows} != {k: v["revision"] for k, v in _snapshot.items()}:
                    await refresh(pool)
            except Exception as exc:
                log.error("project settings sync unavailable: %s", type(exc).__name__)
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


async def start(pool):
    await refresh(pool)
    return asyncio.create_task(monitor(pool))

async def publish_base(c):
    value=await c.fetchval("""SELECT payload->>'appaz_publish_base_url' FROM content_publications
                                  WHERE section='project'""",timeout=4)
    if value is None:
        raise Invalid("Не удалось получить адрес публикации. Проверьте проект.")
    return value

async def audit(c,actor,section,rev,fields):
    await c.execute("""INSERT INTO audit_log(who,action,target,details)
        VALUES($1,'project.publish',$2,$3::jsonb)""",actor,section,encode({"revision":rev,"fields":fields}))

async def write(c,section,data,sources,rev,actor,changes):
    await c.execute("""INSERT INTO content_revisions(section,revision,payload,sources,actor)
          VALUES($1,$2,$3::jsonb,$4::jsonb,$5)""",section,rev,encode(data),encode(sources),actor)
    await c.execute("""INSERT INTO project_settings VALUES($1,$2)
          ON CONFLICT(section) DO UPDATE SET revision=excluded.revision""",section,rev)
    await audit(c,actor,section,rev,changes)

def initial():
    from core import app_registry,config
    from stores import config_files
    root=Path(config_files.REPO_ROOT)
    def load(path,default):
        if not path.is_file():
            return default
        raw=json.loads(path.read_text(encoding="utf-8-sig"))
        require(isinstance(raw,dict),"Для импорта нужен объект с именованными полями.")
        return {k:v for k,v in raw.items() if not k.startswith("_")}
    business=load(root/"business_settings.json",{})
    project=DEFAULT.copy()
    sources=dict.fromkeys(project,"По умолчанию")
    for field in project:
        k="CABINET_BASE_URL" if field=="cabinet_url" else field.upper()
        if k not in CONFIG:
            continue
        if k in business:
            project[field]=business[k]
            sources[field]="Импорт настроек"
        elif k in config.os.environ:
            project[field]=config.os.environ[k]
            sources[field]="Первый запуск · .env"
    if config.os.environ.get("IMPERIA_OWNER_DIR"):
        from core import owner,services
        with owner.db() as conn:
            for row in conn.execute("SELECT kind,data FROM integrations WHERE kind IN ('bot','support')"):
                field="bot_username" if row["kind"]=="bot" else "support_bot_username"
                name=services.metadata(row)["values"].get(field.upper())
                if name:
                    require(not project[field] or project[field].lower()==name.lower(),
                            "Имя бота отличается в окружении и профиле. Уточните источник.")
                    project[field]=name
                    sources[field]="Импорт интеграции"
    docs=dict(project=project,apps={"apps":app_registry.DEFAULT_APPS,"os_layout":app_registry.DEFAULT_OS_LAYOUT},
              howto={"sets":{},"devices":[]},payments={"methods":[]},
              landing={"hero":{"visible":True,"title_line1":"{brand_name}","subtitle":"{description}",
                         "cta_primary":"Выбрать тариф","cta_secondary":"Войти"},
                       "pricing":{"visible":True,"title":"Тарифы"},"apps":{"visible":True,"title":"Приложения"},
                       "footer":{"visible":True,"text":"© {brand_name}"}})
    for file,section in FILES.items():
        path=root/config_files.EDITABLE[file]["path"]
        if section=="payments" and path.is_file():
            raw=json.loads(path.read_text("utf-8-sig"))
            docs[section]={"methods":raw if isinstance(raw,list) else raw["methods"]}
        else:
            docs[section]=load(path,docs[section])
    return docs,sources

async def migrate(c):
    async with c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='15s'")
        await c.execute("SELECT pg_advisory_xact_lock(610061)")
        await c.execute(DDL)
        if await c.fetchval("SELECT EXISTS(SELECT FROM project_settings)"):
            await read(c)
            from stores import auth_policy
            await auth_policy.seed(c)
            return
        docs,sources=await asyncio.to_thread(initial)
        from stores import auth_policy
        docs["project"]["auth_policy"]=auth_policy.DEFAULT.copy()
        for row in await c.fetch("SELECT key,value FROM sub_settings WHERE key=ANY($1::text[])",list(LINKED)):
            field=LINKED[row["key"]]
            docs["project"][field]=row["value"]
            sources[field]="Импорт заголовков"
        plans=await catalog(c)
        for section in SECTIONS:
            payload=await asyncio.to_thread(normalize,section,docs[section],docs,plans)
            await write(c,section,payload,sources if section=="project" else {},1,"system",["initial"])

async def save(pool,section,body,actor):
    # Validate outside the write lock, then compare the affected revisions again.
    before=await read(pool)
    docs={k:v["data"] for k,v in before.items()}
    require(type(body.get("revision")) is int,"Обновите страницу для получения текущей версии.")
    plans=await catalog(pool) if section=="landing" else {}
    clean=await asyncio.to_thread(normalize,section,body.get("data"),docs,plans)
    previous=docs[section]
    if section=="project" and "auth_policy" in previous:
        clean.setdefault("auth_policy",previous["auth_policy"])
    changed=sorted(k for k in set(previous)|set(clean) if previous.get(k)!=clean.get(k))
    moved=section=="project" and "appaz_publish_base_url" in changed
    if moved:
        require(body.get("confirm_publish") is True,"Подтвердите изменение адреса раздачи.")
    related=["apps","howto"] if section in ("apps","howto") else [section]
    async with pool.acquire(timeout=4) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='5s'")
        rows=await c.fetch("""SELECT section,revision FROM project_settings
                    WHERE section=ANY($1::text[]) ORDER BY section FOR UPDATE""",related)
        if before[section]["revision"]!=body["revision"] or any(
                before[r["section"]]["revision"]!=r["revision"] for r in rows):
            raise Conflict("Настройки уже изменились. Загрузите актуальную версию.")
        if section=="landing":
            validate_landing(clean,await catalog(c))
        if moved:
            count=await c.fetchval("SELECT count(*) FROM node_tokens WHERE coalesce(base_url,'')=''")
            require(body.get("affected")==count,"Изменилось число затронутых раздач. Обновите страницу.")
        if changed:
            sources=dict(before[section]["sources"])
            if section=="project":
                sources.update(dict.fromkeys(changed,"Настройка проекта"))
            await write(c,section,clean,sources,body["revision"]+1,actor,changed)
        state=await read(c)
    install(state)
    if changed:
        await _notify()
    return state[section]

class Conflict(Invalid):
    pass
