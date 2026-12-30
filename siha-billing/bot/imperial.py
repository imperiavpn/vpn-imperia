"""Private Telegram entry point for the shared customer service: python -m bot.imperial."""
import asyncio
import base64
import logging
import os
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command
from aiogram.types import (BufferedInputFile, CopyTextButton, FSInputFile, InlineKeyboardButton as Button,
                           InlineKeyboardMarkup, InputMediaAnimation, InputMediaPhoto, InputMediaVideo, WebAppInfo)
from redis.asyncio import Redis

from bot import stars, tg_session
from core import config, db, sub_guard
from stores import (account_merge, checkout, customer, customer_auth, project_settings as project,
                    promo_store, subscriptions, telegram_identity, trial_store)
from stores.pricing import Invalid

log=logging.getLogger(__name__)
HEADER=Path(__file__).with_name("media")/"header.mp4"


def choice(text,key):
    return Button(text=text,callback_data=key)


def back():
    return [choice("‹ Главное меню","home")]


@dataclass
class Screen:
    caption: str
    rows: list = field(default_factory=list)
    photo: bytes | None = None


async def register(pool,tg_id,payload):
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        uid=await telegram_identity.identity(c,tg_id,payload)
        await c.execute("""INSERT INTO telegram_chats(tg_id) VALUES($1)
             ON CONFLICT(tg_id) DO UPDATE SET blocked=false WHERE telegram_chats.blocked""",tg_id)
        return uid


async def home(pool,uid):
    info=await customer.cabinet(pool,uid)
    v=project.values()
    rows=[[Button(text="Открыть кабинет",web_app=WebAppInfo(url=v["cabinet_url"].rstrip("/")+"/cabinet"))]]
    plans=info["access"]
    if plans is None:
        status="Не удалось проверить подписки. Обновите кабинет."
    else:
        active=next((x for x in plans if x["access"] in ("FULL","LIFELINE")),None)
        status="Выберите тариф, чтобы подключить VPN."
        if active:
            from datetime import datetime, timezone
            end=active["until_at"] or active["paid_until"]
            seconds=max(0,(end-datetime.now(timezone.utc)).total_seconds()) if end else None
            left="" if seconds is None else " · "+(f"{int(seconds//86400)} дн." if seconds>=86400 else f"{int(seconds//3600)} ч.")
            label="Подписка активна" if active["access"]=="FULL" else "Lifeline"
            status=f"{label}{left}\nУстройства · {len(active['devices'])} из {active['tier']}"
    rows.extend([[choice("Подключить VPN","connect")],[choice("Тарифы / Продлить","offers")]])
    bottom=[]
    if any(d["active"] or d["tickets"] for d in (info["draws"] or {}).get("items",[])):
        bottom.append(choice("Розыгрыш","draw"))
    if v["support_url"]:
        bottom.append(Button(text="Поддержка",url=v["support_url"]))
    else:
        bottom.append(choice("Поддержка","support"))
    rows.append(bottom)
    return Screen(project.brand()+"\n\n"+status,rows)


async def render(pool,bot,tg_id,screen):
    try:
        return await _render(pool,bot,tg_id,screen)
    except TelegramBadRequest as exc:
        # A stale file_id must not disable navigation. Never retry a timeout.
        if screen.photo or not any(x in exc.message.lower() for x in
                ("file identifier","file_id","wrong file","file reference","type of file")):
            raise
        log.warning("Telegram media rejected, restoring the local brand animation")
        return await _render(pool,bot,tg_id,screen,restore=True)


async def _render(pool,bot,tg_id,screen,restore=False):
    """Edit a stable media message. Only replace a deleted/non-editable message."""
    chat=await pool.fetchrow("""SELECT t.message_id,t.media,t.brand_file,d.bot_file_id,d.bot_media_kind
        FROM telegram_chats t LEFT JOIN raffle_draws d ON d.stopped_at IS NULL
          AND (d.scheduled_end_at IS NULL OR d.scheduled_end_at>now())
        WHERE tg_id=$1""",tg_id,timeout=3)
    custom=None if restore else chat["bot_file_id"]
    kind=chat["bot_media_kind"] if custom else "animation"
    media=custom or (not restore and chat["brand_file"]) or FSInputFile(HEADER)
    identity=kind+":"+custom if custom else "brand"
    if screen.photo:
        kind="photo";identity="qr"
        media=BufferedInputFile(screen.photo,filename="subscription.png")
    payload=dict(caption=screen.caption[:980],reply_markup=InlineKeyboardMarkup(inline_keyboard=screen.rows))
    typ={"animation":InputMediaAnimation,"photo":InputMediaPhoto,"video":InputMediaVideo}[kind]
    mid=chat["message_id"]
    if mid:
        try:
            if identity==chat["media"] and not screen.photo:
                await bot.edit_message_caption(chat_id=tg_id,message_id=mid,**payload)
                return
            sent=await bot.edit_message_media(chat_id=tg_id,message_id=mid,
                media=typ(media=media,caption=payload["caption"]),reply_markup=payload["reply_markup"])
        except TelegramBadRequest as exc:
            reason=exc.message.lower()
            if "message is not modified" in reason:
                return
            if "message to edit not found" not in reason and "message can't be edited" not in reason:
                raise
            mid=None
    if not mid:
        send={"animation":bot.send_animation,"video":bot.send_video,"photo":bot.send_photo}[kind]
        sent=await send(chat_id=tg_id,**{kind:media},**payload)
    cached=sent.animation.file_id if identity=="brand" and getattr(sent,"animation",None) else None
    await pool.execute("""UPDATE telegram_chats SET message_id=$2,media=$3,brand_file=coalesce($4,brand_file)
            WHERE tg_id=$1""",tg_id,mid or sent.message_id,identity,cached,timeout=3)


async def connect(pool,guard,uid,sid):
    async with pool.acquire(timeout=3) as c:
        active=[s for s in await customer.access(c,uid) if s["access"] in ("FULL","LIFELINE")]
    if not active:
        return Screen("Сначала оформите подписку.",[[choice("Тарифы","offers")],back()])
    if sid is None and len(active)>1:
        return Screen("Выберите подписку",[[choice(f"№ {s['number']} · {s['name']}",f"connect:{s['id']}")] for s in active[:25]]+[back()])
    s=next((r for r in active if sid in (None,r["id"])),None)
    if not s:
        raise Invalid("Обновите список подписок.")
    base=project.values()["cabinet_url"].rstrip("/")
    result=await customer.connection(pool,uid,s["id"],guard,base)
    url=result["url"]
    msg="Подключить VPN\n\n"+url+"\n\nНе передавайте ссылку и QR-код другим людям."
    if len(s["devices"])>=s["tier"]:
        msg+="\nВсе места заняты. Освободите место или измените лимит в кабинете."
    rows=[[Button(text="Скопировать ссылку",copy_text=CopyTextButton(text=url))]]
    apps=project.current("apps")["apps"]
    for key in sorted(result["imports"]):
        rows.append([Button(text="Открыть "+apps[key].get("name",key),url=base+"/app/"+key+"/"+url.rsplit("/",1)[1])])
    return Screen(msg,rows+[back()],base64.b64decode(result["qr"].split(",",1)[1]))


async def quote(pool,uid,tg_id,p):
    async with pool.acquire(timeout=3) as c:
        q=await customer.quote(c,uid,p,channel="bot")
        methods=await checkout.available_methods(c,"bot")
        text=f"{q['name']} · {q['days']} дн. · устройств: {q['tier']}\nК оплате: {q['total']} ₽"
        if q["tickets"] is not None:
            text+=f"\nБилетов за заказ: {q['tickets']}"
        if not methods:
            return Screen(text+"\nНет доступных способов оплаты.",[back()])
        snapshot=dict(uid=uid,request=p.model_dump(mode="json"),methods=methods,stamp=q["stamp"])
        await c.execute("""UPDATE telegram_chats SET quote_id=$2,quote=$3::jsonb,
            quote_expires=now()+make_interval(mins=>$4) WHERE tg_id=$1""",
            tg_id,p.request_id,subscriptions.encode(snapshot),q["expires_minutes"])
    rows=[]
    for i,m in enumerate(methods):
        extra=f" · {stars.amount(q['total'],m)} ⭐" if m["provider"]=="stars" else ""
        rows.append([choice(m["title"]+extra,f"pay:{p.request_id.hex}:{i}")])
    return Screen(text,rows+[back()])


async def pay(pool,bot,uid,tg_id,key,idx):
    if not checkout.providers_enabled():
        raise Invalid("Внешние платежи на этом стенде отключены.")
    raw=await pool.fetchval("""SELECT quote FROM telegram_chats WHERE tg_id=$1 AND quote_id=$2
        AND quote_expires>now()""",tg_id,UUID(key),timeout=3)
    snap=subscriptions.unpack(raw)
    if not snap or uid!=snap["uid"] or not 0<=idx<len(snap["methods"]):
        raise Invalid("Обновите расчёт.")
    method=snap["methods"][idx]
    p=checkout.Purchase.model_validate(dict(snap["request"],method=method["id"]))
    order=await customer.purchase(pool,uid,p,snap["stamp"],channel="bot",
        sender=partial(stars.invoice,pool,bot,method))
    return order_screen(order)


def order_screen(order):
    paid=order["status"]=="confirmed"
    msg="Оплата получена." if paid else "Заказ оформлен. Проверьте статус после оплаты."
    rows=[]
    if order["payment_url"]:
        rows.append([Button(text="Перейти к оплате",url=order["payment_url"])])
    if not paid:
        rows.append([choice("Проверить оплату","order:"+str(order["id"]))])
        if order["status"] not in checkout.OPEN:
            msg="Заказ не оплачен или требует проверки. Подробности в кабинете."
    return Screen(msg,rows+[back()])

async def menu(pool,bot,guard,uid,tg_id,action):
    route,*args=action.split(":")
    if route=="connect":
        return await connect(pool,guard,uid,int(args[0]) if args else None)
    if route=="support":
        v=project.values()
        return Screen(v["support_url"] or v["support_email"] or "Контакт доступен в кабинете.",[back()])
    if route=="draw":
        async with pool.acquire(timeout=3) as c:
            draws=await customer.draws(c,uid)
        lines=[]
        for d in draws["items"]:
            line=(d["name"] or f"Тираж № {d['id']}")+f" · билетов: {d['tickets']}"
            if d["numbers"]:
                line+="\nНомера: "+", ".join(map(str,d["numbers"][:24]))
            lines.append(line)
        return Screen("\n\n".join(lines) or "Активного тиража нет.",[back()])
    if route=="offers":
        offers=await customer.catalog(pool)
        async with pool.acquire(timeout=3) as c:
            subs=await customer.access(c,uid)
        rows=[[choice("Продлить № "+str(s["number"])+" · "+s["name"],"renew:"+str(s["id"]))]
              for s in subs if not s["is_trial"]]
        rows.extend([choice(p["name"],"plan:"+str(p["id"]))] for p in offers["plans"])
        if offers["trial"] and not await pool.fetchval("SELECT trial_granted FROM users WHERE user_id=$1",uid,timeout=3):
            rows.append([choice("Пробный доступ","trial")])
        page=int(args[0]) if args else 0
        start=page*9
        nav=[]
        if page>0:
            nav.append(choice("‹ Назад",f"offers:{page-1}"))
        if start+9<len(rows):
            nav.append(choice("Далее ›",f"offers:{page+1}"))
        return Screen("Продление или новая подписка" if rows else "Тарифов пока нет.",
                      rows[start:start+9]+([nav] if nav else [])+[back()])
    if route=="plan":
        item=(await project.catalog(pool)).get(int(args[0]))
        if not item:
            raise Invalid("Тариф уже недоступен.")
        tiers=sorted(item["price_tiers"].items(),key=lambda pair:int(pair[0]))
        if len(tiers)>1:
            return Screen(item["name"]+" · выберите число устройств",[
                [choice(f"Устройств: {k} · {v} ₽",f"grant:{item['id']}:{k}")] for k,v in tiers]+[back()])
        route,args="grant",[args[0],tiers[0][0]]
    if route=="trial":
        trial=(await customer.catalog(pool))["trial"]
        if trial and not trial["price"]:
            return Screen(f"Пробный доступ · {trial['days']} дн.",[[choice("Подключить бесплатно","free")],back()])
    if route=="free":
        async with pool.acquire(timeout=3) as c:
            await customer.free_trial(c,uid)
        return Screen("Пробный доступ подключён.",[[choice("Подключить VPN","connect")],back()])
    if route in ("grant","renew","trial"):
        intent=checkout.Purchase(request_id=uuid4(),operation=route,plan_id=int(args[0]) if route=="grant" else None,
                                 tier=int(args[1]) if route=="grant" else None,sid=int(args[0]) if route=="renew" else None)
        return await quote(pool,uid,tg_id,intent)
    if route=="pay":
        return await pay(pool,bot,uid,tg_id,args[0],int(args[1]))
    if route=="order":
        return order_screen(await checkout.read(pool,uid,UUID(args[0])))
    if route=="promo":
        async with pool.acquire(timeout=3) as c:
            await customer.promo(c,uid,args[0],None)
        return Screen("Промокод активирован.",[back()])
    return await home(pool,uid)


async def start_screen(pool,bot,guard,uid,tg_id,arg):
    if arg.startswith(("web_","link_")):
        if arg.startswith("web_"):
            code=await customer_auth.telegram_challenge(pool,arg[4:],tg_id)
        else:
            async with pool.acquire(timeout=3) as c:
                code=await account_merge.bot_challenge(c,arg[5:],tg_id)
        return Screen(("Введите код в исходном окне: "+code+"\nНикому не сообщайте код.") if code else
                      "Запрос недействителен. Начните заново.",[back()])
    if arg.startswith(("pay_","order_")):
        return order_screen(await checkout.read(pool,uid,UUID(arg.split("_",1)[1])))
    if arg.startswith("promo_") and re.fullmatch(r"[a-zA-Z0-9_-]{1,48}",arg[6:]):
        return Screen("Активировать промокод "+arg[6:]+"?",[[choice("Активировать","promo:"+arg[6:])],back()])
    return await home(pool,uid)


def dispatcher(pool,bot,guard):
    dp=Dispatcher()
    locks=[asyncio.Lock() for _ in range(256)]

    async def show(user,arg,first):
        tg_id=user.id
        async with locks[tg_id%len(locks)],asyncio.timeout(42):
            with project.pin():
                try:
                    uid=await register(pool,tg_id,arg if first else "")
                    screen=await (start_screen if first else menu)(pool,bot,guard,uid,tg_id,arg)
                except (Invalid,promo_store.PromoError,trial_store.TrialError) as exc:
                    screen=Screen(str(exc),[back()])
                except Exception as exc:
                    log.error("Menu failed: %s",type(exc).__name__)
                    screen=Screen("Не удалось открыть раздел. Проверьте кабинет и повторите позже.",[back()])
                await render(pool,bot,tg_id,screen)

    @dp.message(CommandStart(),F.chat.type=="private")
    async def start(message):
        await show(message.from_user,(message.text or "").partition(" ")[2].strip(),True)

    @dp.message(Command("paysupport","help"),F.chat.type=="private")
    async def support(message):
        await show(message.from_user,"support",False)

    @dp.callback_query(F.message.chat.type=="private")
    async def click(query):
        if query.from_user.id!=query.message.chat.id:
            return
        await query.answer()
        await show(query.from_user,query.data or "home",False)

    @dp.pre_checkout_query()
    async def check(q):
        try:
            async with asyncio.timeout(5):
                ok=await stars.approve(pool,q)
        except Exception as exc:
            log.error("Star checkout validation failed: %s",type(exc).__name__)
            ok=False
        await q.answer(ok=ok,error_message=None if ok else "Обновите заказ в кабинете.")

    @dp.message(F.successful_payment|F.refunded_payment,F.chat.type=="private")
    async def payment(message):
        status=await stars.paid(pool,message.chat.id,message.successful_payment or message.refunded_payment,
                                refund=bool(message.refunded_payment))
        if status=="review":
            log.warning("Late Stars payment requires review")

    @dp.errors()
    async def failure(event):
        log.error("Telegram update failed: %s",type(event.exception).__name__)
        return True

    return dp


async def run():
    if os.getenv("IMPERIA_BOT_POLLING")!="1" or not config.BOT_TOKEN:
        raise RuntimeError("Telegram polling is disabled")
    pool=await db.get_pool()
    listener=await project.start(pool)
    client=Redis(host=config.REDIS_HOST,port=config.REDIS_PORT,db=config.REDIS_DB_RATELIMIT,
                 socket_timeout=1,socket_connect_timeout=1)
    guard=sub_guard.Guard(pool,client)
    await guard.sync()
    follow=asyncio.create_task(guard.follow())
    bot=await tg_session.make_bot(config.BOT_TOKEN)
    try:
        if not project.values()["cabinet_url"].startswith("https://"):
            raise Invalid("Настройте адрес кабинета.")
        await dispatcher(pool,bot,guard).start_polling(bot,tasks_concurrency_limit=24,polling_timeout=15)
    finally:
        for task in (listener,follow):
            task.cancel()
        await asyncio.gather(listener,follow,return_exceptions=True)
        await client.aclose()
        await db.close_pool()


if __name__=="__main__":
    asyncio.run(run())
