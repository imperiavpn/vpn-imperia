"""Private Telegram entry point for the shared customer service: python -m bot.imperial."""
import asyncio
import base64
import html
from decimal import Decimal, ROUND_HALF_UP
import logging
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

from aiogram import Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import CommandStart, Command
from aiogram.types import (BufferedInputFile, CopyTextButton, FSInputFile, InlineKeyboardButton as Button,
                           InlineKeyboardMarkup, InputMediaAnimation, InputMediaPhoto, InputMediaVideo,
                           KeyboardButton, ReplyKeyboardMarkup)
from redis.asyncio import Redis

from bot import stars, tg_session
from core import config, db, sub_guard, runtime_services
from stores import (account_merge, bot_phrases, checkout, customer, customer_auth, project_settings as project,
                    promo_store, raffle, subscriptions, telegram_identity, trial_store)
from stores.pricing import Invalid

log=logging.getLogger(__name__)
HEADER=Path(__file__).with_name("media")/"header.mp4"
BRAND_VERSION="original-1ecbe57"
MENU_LABEL="Главное меню"


def choice(text,key):
    return Button(text=text,callback_data=key)


def back():
    return [choice("‹ Главное меню","home")]


@dataclass
class Screen:
    caption: str
    rows: list = field(default_factory=list)
    photo: bytes | None = None
    parse_mode: str | None = None


async def register(pool,tg_id,payload,*,user=None):
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        profile={k:getattr(user,k,None) for k in ("id","username","first_name","last_name")} if user else None
        uid=await telegram_identity.identity(c,tg_id,payload,profile=profile)
        await c.execute("""INSERT INTO telegram_chats(tg_id) VALUES($1)
             ON CONFLICT(tg_id) DO UPDATE SET blocked=false WHERE telegram_chats.blocked""",tg_id)
        return uid


def subscription_summary(plans, now):
    if plans is None:
        return "Не удалось проверить подписки. Обновите кабинет."
    active=[p for p in plans if p["access"] in ("FULL","LIFELINE")]
    n=len(active)
    if not n:
        return "Выберите тариф, чтобы подключить VPN."
    if n>1:
        word=("подписок" if 11<=n%100<=14 else "подписка" if n%10==1
              else "подписки" if 2<=n%10<=4 else "подписок")
        return f"{n} {word}"
    item=active[0]
    end=item["until_at"] or item["paid_until"]
    if end:
        remaining=max(0,(end-now).total_seconds())
        if remaining>=86400:
            text=f"Осталось {int(remaining//86400)} дн."
        elif remaining>=3600:
            text=f"Осталось {int(remaining//3600)} ч."
        elif remaining>=60:
            text=f"Осталось {int(remaining//60)} мин."
        else:
            text="Осталось меньше минуты"
    else:
        text="Без ограничения срока"
    if item["access"]=="LIFELINE":
        text="Lifeline · "+text
    return f"{text}\nУстройства · {len(item['devices'])} из {item['tier']}"


async def home(pool,uid,tg_id=None):
    info=await customer.cabinet(pool,uid)
    v=project.values()
    if tg_id is None:
        tg_id=await pool.fetchval("SELECT tg_id FROM users WHERE user_id=$1",uid,timeout=3)
    status=subscription_summary(info["access"],info["now"])
    rows=[[choice("Подключить VPN","connect")],[choice("Купить / Продлить","offers")]]
    bottom=[]
    if any(d["active"] or d["tickets"] for d in (info["draws"] or {}).get("items",[])):
        bottom.append(choice("Розыгрыш","draw"))
    if v["support_url"]:
        bottom.append(Button(text="Поддержка",url=v["support_url"]))
    else:
        bottom.append(choice("Поддержка","support"))
    rows.append(bottom)
    return Screen(f"{project.brand()}\nTelegram ID: {tg_id}\n\n{status}",rows)


def welcome(user):
    name=(user.first_name or "").strip() or (user.username or "").strip()
    return html.escape("Добро пожаловать в "+project.brand()+(", "+name if name else ""))


async def discard_card(bot,tg_id,mid):
    try:
        await bot.delete_message(chat_id=tg_id,message_id=mid,request_timeout=5)
    except TelegramBadRequest as exc:
        if not any(t in exc.message.lower() for t in
                   ("message to delete not found","message can't be deleted","message is too old","message cannot be deleted")):
            log.warning("Previous Telegram card could not be removed (bad request)")
    except Exception as exc:
        # The new card is already durable. Never replay a send on a cleanup failure.
        log.warning("Previous Telegram card cleanup failed: %s",type(exc).__name__)


async def render(pool,bot,tg_id,screen,*,starter=None,fresh=False,home_click=False,renew_keyboard=False):
    try:
        return await _render(pool,bot,tg_id,screen,starter=starter,renew_keyboard=renew_keyboard,fresh=fresh,home_click=home_click)
    except TelegramBadRequest as exc:
        # A stale file_id must not disable navigation. Never retry a timeout.
        if screen.photo or not any(x in exc.message.lower() for x in
                ("file identifier","file_id","wrong file","file reference","type of file")):
            raise
        log.warning("Telegram media rejected, restoring the local brand animation")
        return await _render(pool,bot,tg_id,screen,restore=True,fresh=fresh,home_click=home_click)


async def _render(pool,bot,tg_id,screen,*,restore=False,starter=None,fresh=False,home_click=False,renew_keyboard=False):
    """Keep the inline menu at the bottom, without deleting its reply keyboard carrier."""
    chat=await pool.fetchrow("""SELECT t.message_id,t.last_other_id,t.media,t.brand_file,t.brand_version,t.menu_message_id,d.bot_file_id,d.bot_media_kind
        FROM telegram_chats t LEFT JOIN raffle_draws d ON d.stopped_at IS NULL
          AND (d.scheduled_end_at IS NULL OR d.scheduled_end_at>now())
        WHERE tg_id=$1""",tg_id,timeout=3)
    # Telegram ties the persistent keyboard to its original message. Retain the carrier.
    # All /start events for the same chat are serialized by dispatcher.show.
    if starter is not None and (renew_keyboard or not chat["menu_message_id"]):
        keyboard=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=MENU_LABEL)]],
                                     resize_keyboard=True,is_persistent=True,one_time_keyboard=False)
        hint=await bot.send_message(chat_id=tg_id,text=welcome(starter),parse_mode="HTML",
                                    reply_markup=keyboard,disable_notification=True,request_timeout=8)
        await pool.execute("""UPDATE telegram_chats SET keyboard_installed=true,
                            menu_message_id=$2 WHERE tg_id=$1""",tg_id,hint.message_id,timeout=3)
    custom=None if restore else chat["bot_file_id"]
    kind=chat["bot_media_kind"] if custom else "animation"
    cached_brand=chat["brand_file"] if chat["brand_version"]==BRAND_VERSION else None
    media=custom or (not restore and cached_brand) or FSInputFile(HEADER)
    identity=kind+":"+custom if custom else "brand:"+BRAND_VERSION
    if screen.photo:
        kind="photo";identity="qr"
        media=BufferedInputFile(screen.photo,filename="subscription.png")
    payload=dict(caption=screen.caption[:980],parse_mode=screen.parse_mode,reply_markup=InlineKeyboardMarkup(inline_keyboard=screen.rows))
    typ={"animation":InputMediaAnimation,"photo":InputMediaPhoto,"video":InputMediaVideo}[kind]
    previous=chat["message_id"]
    move=fresh or (home_click and previous and chat["last_other_id"]>previous)
    mid=None if move else previous
    if mid:
        try:
            if identity==chat["media"] and not screen.photo:
                await bot.edit_message_caption(chat_id=tg_id,message_id=mid,**payload)
                return
            sent=await bot.edit_message_media(chat_id=tg_id,message_id=mid,
                media=typ(media=media,caption=payload["caption"],parse_mode=screen.parse_mode),reply_markup=payload["reply_markup"])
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
    cached=sent.animation.file_id if identity=="brand:"+BRAND_VERSION and getattr(sent,"animation",None) else None
    await pool.execute("""UPDATE telegram_chats SET message_id=$2,media=$3,brand_file=coalesce($4,brand_file),
            brand_version=CASE WHEN $4::text IS NULL THEN brand_version ELSE $5 END
            WHERE tg_id=$1""",tg_id,mid or sent.message_id,identity,cached,BRAND_VERSION,timeout=3)
    if not mid and previous and previous!=sent.message_id and previous!=chat["menu_message_id"]:
        await discard_card(bot,tg_id,previous)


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
    msg="Подключить VPN\n\n<code>"+html.escape(url)+"</code>\n\nНе передавайте ссылку и QR-код другим людям."
    if len(s["devices"])>=s["tier"]:
        msg+="\nВсе места заняты. Освободите место или измените лимит в кабинете."
    rows=[[Button(text="Скопировать ссылку",copy_text=CopyTextButton(text=url))]]
    apps=project.current("apps")["apps"]
    titles={"happ":"Happ","incy":"INCY","v2raytun":"v2RayTun"}
    for key in sorted(result["imports"]):
        label=titles.get(apps[key].get("encoder"),apps[key].get("title",key))
        rows.append([Button(text="Добавить в "+label,url=base+"/app/"+key+"/"+url.rsplit("/",1)[1])])
    return Screen(msg,rows+[back()],base64.b64decode(result["qr"].split(",",1)[1]),"HTML")


def rub(amount):
    whole,_,fraction=f"{Decimal(str(amount)):,.2f}".partition(".")
    return whole.replace(","," ")+(","+fraction if fraction!="00" else "")+" ₽"


def months(days):
    return int(days/30.4375+.5) if days>=28 else 0


def duration(days):
    n=months(days)
    if not n:
        return f"{days} дн."
    word=("месяцев" if 11<=n%100<=14 else "месяц" if n%10==1
          else "месяца" if 2<=n%10<=4 else "месяцев")
    return f"{n} {word}"


def saving(plan,plans):
    # Compare like-for-like device counts with the monthly catalog, not a stored badge.
    count=months(plan["duration_days"])
    if count<=1:
        return 0
    tier=min(plan["price_tiers"],key=int)
    reference=next((Decimal(str(p["price_tiers"][tier])) for p in plans
                    if months(p["duration_days"])==1 and tier in p["price_tiers"]),None)
    if not reference:
        return 0
    price=Decimal(str(plan["price_tiers"][tier]))
    return max(0,round_half(100*(1-price/(count*reference))))


def round_half(value):
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def buy_title(plan,plans):
    discount=saving(plan,plans)
    return "Купить на "+duration(plan["duration_days"])+(f" (-{discount}%)" if discount else "")


def tier_screen(item,plans,tiers,tickets):
    count=months(item["duration_days"])
    lines=[buy_title(item,plans),"Выберите количество устройств.",
           "В скобках — цена за устройство "+("в месяц." if count else "за весь срок.")]
    rows=[]
    for k,v in tiers:
        per=round_half(Decimal(str(v))/(int(k)*(count or 1)))
        rows.append([choice(f"{k} устр. · {rub(v)} ({rub(per)}/устр.)",f"grant:{item['id']}:{k}")])
    if tickets:
        lines.append("Билеты за покупку\n"+" · ".join(f"{n} устр. — {tickets[n]}" for n,_ in tiers))
    return Screen("\n".join(lines),rows+[back()])


async def quote(pool,uid,tg_id,p):
    async with pool.acquire(timeout=3) as c:
        q=await customer.quote(c,uid,p,channel="bot")
        methods=await checkout.available_methods(c,"bot",uid)
        text=f"{q['name']} · {q['days']} дн. · устройств: {q['tier']}\nК оплате: {rub(q['total'])}"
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
    if paid and order.get("provider")=="test":
        msg="Тестовая оплата подтверждена. Деньги не списаны."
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
        button=support_button()
        return Screen("Свяжитесь с поддержкой, если вам нужна помощь." if button else
                      project.values().get("support_email") or "Контакт доступен в кабинете.",
                      ([[button]] if button else [])+[back()])
    if route=="cabinet":
        return Screen("Ваши подписки и устройства",[[Button(text="Открыть кабинет",url=cabinet_url())],back()])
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
        rows=[[choice("Продлить подписку № "+str(s["number"])+" — "+duration(s["days"]),"renew:"+str(s["id"]))]
              for s in subs if not s["is_trial"]]
        rows.extend([choice(buy_title(p,offers["plans"]),"plan:"+str(p["id"]))] for p in offers["plans"])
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
        plans=await project.catalog(pool)
        item=plans.get(int(args[0]))
        if not item:
            raise Invalid("Тариф уже недоступен.")
        tiers=sorted(item["price_tiers"].items(),key=lambda pair:int(pair[0]))
        if len(tiers)>1:
            tickets=raffle.catalog_tickets([item],await raffle.ticket_context(pool,uid))
            return tier_screen(item,plans.values(),tiers,tickets.get(item["id"]))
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
        return order_screen(await checkout.read(pool,uid,UUID(args[0]),channel="bot"))
    if route=="promo":
        async with pool.acquire(timeout=3) as c:
            await customer.promo(c,uid,args[0],None)
        return Screen("Промокод активирован.",[back()])
    return await home(pool,uid,tg_id)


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
        return order_screen(await checkout.read(pool,uid,UUID(arg.split("_",1)[1]),channel="bot"))
    if arg.startswith("promo_") and re.fullmatch(r"[a-zA-Z0-9_-]{1,48}",arg[6:]):
        return Screen("Активировать промокод "+arg[6:]+"?",[[choice("Активировать","promo:"+arg[6:])],back()])
    return await home(pool,uid,tg_id)


def cabinet_url():
    return project.values()["cabinet_url"].rstrip("/")+"/cabinet"


def support_button():
    settings=project.values()
    url=settings.get("support_bot_url") or settings.get("support_url")
    if url:
        return Button(text="Чат поддержки",url=url)
    return None


async def text_screen(pool,bot,guard,uid,tg_id,message):
    raw=message.text
    # Keep promo codes out of the journal, including failed repeat redemptions.
    async with pool.acquire(timeout=3) as c:
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}",raw.strip()):
            active=await promo_store.subscription_code_active(c,raw)
        else:
            active=None
        if active:
            await customer.promo(c,uid,raw,None)
            return Screen("Промокод активирован.",[back()])
        linked=any(e.type in ("url","text_link","email") for e in message.entities or [])
        action=None if linked else await bot_phrases.resolve(c,tg_id,raw,record=active is None)
    if action:
        return await menu(pool,bot,guard,uid,tg_id,action)
    return None


async def unknown_reply(pool,bot,tg_id):
    contact=support_button() or choice("Чат поддержки","support")
    buttons=InlineKeyboardMarkup(inline_keyboard=[[contact],[choice(MENU_LABEL,"home")]])
    sent=await bot.send_message(chat_id=tg_id,text="Я бот для управления подпиской и не понял сообщение.\n\nЕсли у вас есть вопрос — напишите в поддержку:",
                                reply_markup=buttons,request_timeout=10)
    await bot_phrases.note_message(pool,tg_id,sent.message_id)


def terms_text():
    settings=project.values()
    site=settings["cabinet_url"].rstrip("/")
    bot=settings.get("bot_url","").rstrip("/")
    def anchor(url, label):
        return f'<a href="{html.escape(url)}">{label}</a>'
    pages=[("terms","Условия"), ("privacy","Конфиденциальность")]
    direct=" · ".join(anchor(f"{site}/{page}",label) for page,label in pages)
    if re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+",bot):
        links=" · ".join(anchor(f"{bot}?startapp={page}",label) for page,label in pages)
        direct=links+"\n\nОткрыть в браузере\n"+direct
    return "Перед началом работы ознакомьтесь с документами и подтвердите согласие.\n\n"+direct


async def consent_gate(pool,bot,user,uid,action,message_id=None):
    """The consent message is never a disposable navigation card."""
    tg_id=user.id
    accepted=await pool.fetchval("SELECT terms_accepted_at IS NOT NULL FROM users WHERE user_id=$1 AND tg_id=$2",
                                 uid,tg_id,timeout=3)
    if accepted is None:
        raise Invalid("Откройте меню заново.")
    if message_id and action=="terms:yes":
        changed=await pool.fetchval("""UPDATE users SET terms_accepted_at=clock_timestamp(),terms_source='bot'
              WHERE user_id=$1 AND tg_id=$2 AND terms_accepted_at IS NULL AND NOT is_deleted
              AND merged_into_user_id IS NULL RETURNING true""",uid,tg_id,timeout=3)
        if not (accepted or changed):
            return "stop"
        try:
            await bot.edit_message_text(chat_id=tg_id,message_id=message_id,
                text=terms_text()+"\n\n<b>Соглашение принято</b>",parse_mode="HTML",
                reply_markup=None,disable_web_page_preview=True,request_timeout=8)
        except Exception as exc:
            if not isinstance(exc,TelegramBadRequest) or "message is not modified" not in exc.message.lower():
                log.warning("Consent saved, Telegram edit failed: %s",type(exc).__name__)
        return "welcome" if changed else "stop"
    if accepted:
        return "stop" if action=="terms:no" else "allow"
    if message_id and action=="terms:no":
        await bot.send_message(chat_id=tg_id,text="Для использования сервиса необходимо принять условия. "
            "Вы можете согласиться в сообщении выше или вернуться через /start.",request_timeout=8)
    else:
        await bot.send_message(chat_id=tg_id,text=terms_text(),parse_mode="HTML",
            disable_web_page_preview=True,request_timeout=8,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [choice("Я согласен с условиями","terms:yes")],
                [choice("Не согласен с условиями","terms:no")]]))
    return "stop"


def dispatcher(pool,bot,guard):
    dp=Dispatcher()
    locks=[asyncio.Lock() for _ in range(256)]

    # Resume a private login/link after first consent, never persist raw start
    # credentials in PostgreSQL, callback data or the chat transcript.
    pending=OrderedDict()

    async def show(user,arg,first=False,*,message=None,free_text=False,callback_mid=None,unhandled=False):
        tg_id=user.id
        async with locks[tg_id%len(locks)],asyncio.timeout(42):
            with project.pin():
                uid=await register(pool,tg_id,arg if first else "",user=user)
                decision=await consent_gate(pool,bot,user,uid,arg,callback_mid)
                now=time.monotonic()
                while pending and next(iter(pending.values()))[0]<now:
                    pending.popitem(last=False)
                if decision=="stop":
                    if first and arg.startswith(("web_","link_","pay_","order_","promo_")) and len(arg)<=64:
                        pending.pop(tg_id,None)
                        pending[tg_id]=(now+300,arg)
                        if len(pending)>4096:
                            pending.popitem(last=False)
                    return
                if decision=="welcome":
                    resume=pending.pop(tg_id,None)
                    await render(pool,bot,tg_id,await home(pool,uid,tg_id),starter=user,fresh=True,
                                 renew_keyboard=True)
                    if not resume:
                        return
                    arg=resume[1]
                    try:
                        screen=await start_screen(pool,bot,guard,uid,tg_id,arg)
                    except (Invalid,ValueError):
                        screen=Screen("Запрос устарел. Повторите действие.")
                    await bot.send_message(chat_id=tg_id,text=screen.caption,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=screen.rows) if screen.rows else None,
                        request_timeout=8)
                    return
                if unhandled:
                    return await bot_phrases.note_message(pool,tg_id,message.message_id)
                try:
                    if message:
                        await bot_phrases.note_message(pool,tg_id,message.message_id)
                    if free_text:
                        screen=await text_screen(pool,bot,guard,uid,tg_id,message)
                    else:
                        screen=await (start_screen if first else menu)(pool,bot,guard,uid,tg_id,arg)
                except (Invalid,promo_store.PromoError,trial_store.TrialError) as exc:
                    screen=Screen(str(exc),[back()])
                except Exception as exc:
                    log.error("Menu failed: %s",type(exc).__name__)
                    screen=Screen("Не удалось открыть раздел. Проверьте кабинет и повторите позже.",[back()])
                if screen is None:
                    return await unknown_reply(pool,bot,tg_id)
                await render(pool,bot,tg_id,screen,starter=user if first else None,
                             fresh=message is not None,home_click=arg=="home")

    @dp.message(CommandStart(),F.chat.type=="private")
    async def start(message):
        await show(message.from_user,(message.text or "").partition(" ")[2].strip(),True,message=message)

    @dp.message(F.text==MENU_LABEL,F.chat.type=="private")
    async def keyboard_home(message):
        await show(message.from_user,"home",message=message)

    @dp.message(Command("paysupport","help"),F.chat.type=="private")
    async def support(message):
        await show(message.from_user,"support",message=message)

    @dp.callback_query(F.message.chat.type=="private")
    async def click(query):
        if query.from_user.id!=query.message.chat.id:
            return
        await query.answer()
        await show(query.from_user,query.data or "home",False,callback_mid=query.message.message_id)

    @dp.pre_checkout_query()
    async def check(q):
        try:
            async with asyncio.timeout(5):
                allowed=await pool.fetchval("""SELECT terms_accepted_at IS NOT NULL FROM users
                     WHERE tg_id=$1 AND NOT is_deleted""",q.from_user.id,timeout=2)
                ok=bool(allowed) and await stars.approve(pool,q)
        except Exception as exc:
            log.error("Star checkout validation failed: %s",type(exc).__name__)
            ok=False
        await q.answer(ok=ok,error_message=None if ok else "Обновите заказ в кабинете.")

    @dp.message(F.successful_payment|F.refunded_payment,F.chat.type=="private")
    async def payment(message):
        await bot_phrases.note_message(pool,message.chat.id,message.message_id)
        status=await stars.paid(pool,message.chat.id,message.successful_payment or message.refunded_payment,
                                refund=bool(message.refunded_payment))
        if status=="review":
            log.warning("Late Stars payment requires review")

    @dp.message(F.chat.type=="private")
    async def incoming(message):
        if message.text and not message.text.lstrip().startswith("/"):
            return await show(message.from_user,"",message=message,free_text=True)
        await show(message.from_user,"",message=message,unhandled=True)

    @dp.errors()
    async def failure(event):
        log.error("Telegram update failed: %s",type(event.exception).__name__)
        return True

    return dp


async def fill_missing_profiles(pool,bot):
    """One bounded read of active chats with empty profiles, after verifying the bot."""
    try:
        rows=await pool.fetch("""SELECT u.tg_id FROM users u JOIN telegram_chats t USING(tg_id)
            WHERE NOT t.blocked AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
              AND u.first_name IS NULL AND u.full_name IS NULL AND u.username IS NULL
            ORDER BY t.first_seen DESC LIMIT 20""",timeout=3)
    except Exception as exc:
        log.warning("Telegram profile lookup unavailable: %s",type(exc).__name__)
        return
    gate=asyncio.Semaphore(3)
    async def fill(tid):
        try:
            async with gate,asyncio.timeout(10):
                chat=await bot.get_chat(chat_id=tid,request_timeout=6)
                if chat.id!=tid or chat.type!="private" or not chat.first_name:
                    return False
                fields=telegram_identity.names({k:getattr(chat,k,None) for k in ("username","first_name","last_name")})
                return bool(await pool.fetchval("""UPDATE users SET username=$2,first_name=$3,last_name=$4,full_name=$5
                    WHERE tg_id=$1 AND first_name IS NULL AND username IS NULL AND full_name IS NULL
                     AND NOT is_deleted AND merged_into_user_id IS NULL RETURNING true""",tid,*fields,timeout=3))
        except Exception as exc:
            log.warning("Telegram profile refresh failed: %s",type(exc).__name__)
            return False
    if rows:
        updated=await asyncio.gather(*(fill(r["tg_id"]) for r in rows))
        log.info("Telegram profile refresh: %d of %d",sum(updated),len(rows))


async def run():
    if os.getenv("IMPERIA_BOT_POLLING")!="1":
        raise RuntimeError("Telegram polling is disabled")
    profiles = await runtime_services.start()
    while not config.BOT_TOKEN:
        await asyncio.sleep(2)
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
        identity = await bot.get_me(request_timeout=15)
        if identity.username.lower() != project.values()["bot_username"].lower():
            raise Invalid("Проверьте имя подключённого бота.")
        if (await bot.get_webhook_info(request_timeout=15)).url:
            raise Invalid("Для этого бота активен вебхук.")
        log.info("Telegram bot verified, starting polling")
        last = 0.0

        @bot.session.middleware()
        async def heartbeat(make_request, bot, method):
            nonlocal last
            value = await make_request(bot, method)
            now = asyncio.get_running_loop().time()
            if method.__api_method__ == "getUpdates" and now-last >= 60:
                log.info("Telegram polling OK")
                last = now
            return value

        dp = dispatcher(pool,bot,guard)
        async def watch_token():
            while config.BOT_TOKEN == bot.token:
                await asyncio.sleep(1)
            await dp.stop_polling()  # systemd restarts on a token change
        watch = asyncio.create_task(watch_token())
        names_task=asyncio.create_task(fill_missing_profiles(pool,bot))
        try:
            await dp.start_polling(bot,close_bot_session=False,tasks_concurrency_limit=24,polling_timeout=15)
        finally:
            watch.cancel()
            names_task.cancel()
            await asyncio.gather(watch,names_task,return_exceptions=True)
    finally:
        await runtime_services.stop(profiles)
        await bot.session.close()
        for task in (listener,follow):
            task.cancel()
        await asyncio.gather(listener,follow,return_exceptions=True)
        await client.aclose()
        await db.close_pool()


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(run())
    except Exception as exc:
        log.error("Bot startup failure: %s",type(exc).__name__)
        raise SystemExit(1) from None
