"""Private Telegram entry point for the shared customer service: python -m bot.imperial."""
import asyncio
import base64
import html
from datetime import datetime, timezone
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
                           InlineKeyboardMarkup, InputMediaAnimation, InputMediaPhoto, InputMediaVideo, WebAppInfo,
                           KeyboardButton, ReplyKeyboardMarkup)
from redis.asyncio import Redis

from bot import stars, tg_session
from core import config, db, sub_guard, runtime_services
from stores import (account_merge, bot_phrases, checkout, customer, customer_auth, project_settings as project,
                    promo_store, raffle, slots, subscriptions, telegram_identity, trial_store)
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
    payment_ref: UUID | None = None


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
    end=item["until_at"] if item["access"]=="LIFELINE" else item["paid_until"]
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
    async def section(fn):
        try:
            async with asyncio.timeout(5),pool.acquire(timeout=3) as c:
                return await fn(c,uid)
        except Exception as exc:
            log.error("Home section %s unavailable: %s",fn.__name__,type(exc).__name__)
            return None

    subs,draws=await asyncio.gather(section(customer.access),section(raffle.participant_draws))
    if tg_id is None:
        tg_id=await pool.fetchval("SELECT tg_id FROM users WHERE user_id=$1",uid,timeout=3)
    status=subscription_summary(subs,datetime.now(timezone.utc))
    rows=[[Button(text="Открыть кабинет",web_app=WebAppInfo(url=cabinet_url()))],
          [choice("Подключить VPN","connect")],[choice("Купить / Продлить","offers")]]
    bottom=[]
    active=next((d for d in draws or [] if d["active"]),None)
    if active:
        status+=f"\n\n🎉 ИДЁТ РОЗЫГРЫШ\n🎟 Тираж №{active['id']} · ваших билетов: {active['tickets']}"
        rows.append([choice("🎉 РОЗЫГРЫШ","draw")])
    elif draws:
        bottom.append(choice("Розыгрыш","draw"))
    support=support_button("Поддержка")
    if support:
        bottom.append(support)
    if bottom:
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


async def retire_payment(pool,bot,tg_id,order_id):
    """Claim only the menu showing this paid invoice or its original quote."""
    mid=await pool.fetchval("""WITH old AS (
        SELECT t.tg_id,t.message_id FROM telegram_chats t
        JOIN users u USING(tg_id) JOIN orders o ON o.user_id=u.user_id
        WHERE t.tg_id=$1 AND o.id=$2 AND o.status='confirmed'
          AND t.payment_ref IN (o.id,o.request_id)
          AND t.message_id IS DISTINCT FROM t.menu_message_id
        FOR UPDATE OF t)
        UPDATE telegram_chats AS t SET message_id=NULL,media=NULL,payment_ref=NULL
        FROM old WHERE t.tg_id=old.tg_id RETURNING old.message_id""",tg_id,order_id,timeout=3)
    if mid:
        await discard_card(bot,tg_id,mid)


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
    chat=await pool.fetchrow("""SELECT t.message_id,t.payment_ref,t.last_other_id,t.media,t.brand_file,t.brand_version,t.menu_message_id,d.bot_file_id,d.bot_media_kind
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
    # A worker may already be deleting a paid invoice. Never reuse that
    # message for an unrelated screen, even during concurrent navigation.
    leaving_checkout=chat["payment_ref"] and chat["payment_ref"]!=screen.payment_ref
    move=fresh or leaving_checkout or (home_click and previous and chat["last_other_id"]>previous)
    mid=None if move else previous
    if mid:
        try:
            if identity==chat["media"] and not screen.photo:
                sent=await bot.edit_message_caption(chat_id=tg_id,message_id=mid,**payload)
                if chat["payment_ref"]==screen.payment_ref:
                    return
            else:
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
    await pool.execute("""UPDATE telegram_chats SET message_id=$2,media=$3,payment_ref=$6,brand_file=coalesce($4,brand_file),
            brand_version=CASE WHEN $4::text IS NULL THEN brand_version ELSE $5 END
            WHERE tg_id=$1""",tg_id,mid or sent.message_id,identity,cached,BRAND_VERSION,screen.payment_ref,timeout=3)
    if not mid and previous and previous!=sent.message_id and previous!=chat["menu_message_id"]:
        await discard_card(bot,tg_id,previous)
    if screen.payment_ref:
        # A fast webhook may have won the race with send_animation.
        await retire_payment(pool,bot,tg_id,screen.payment_ref)


def subscription_label(number,term):
    return f"Подписка № {number} · {term}"


async def connect(pool,guard,uid,sid):
    async with pool.acquire(timeout=3) as c:
        active=[s for s in await customer.access(c,uid) if s["access"] in ("FULL","LIFELINE")]
    if not active:
        return Screen("Сначала оформите подписку.",[[choice("Тарифы","offers")],back()])
    if sid is None and len(active)>1:
        return Screen("Выберите подписку",[[choice(subscription_label(s["number"],s["name"]),f"connect:{s['id']}")] for s in active[:25]]+[back()])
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


def receipt(row):
    """Build the private receipt at delivery time. Never persist a signed URL."""
    action={"grant":"оформлена","renew":"продлена","trial":"пробный доступ подключён",
            "upgrade":"лимит устройств увеличен"}[row["order_operation"]]
    title=f"Подписка № {row['sub_number']}"
    title+=(" · " if row["order_operation"] in ("trial","upgrade") else " ")+action
    provider=row["order_provider"]
    if provider=="test":
        payment=f"{rub(row['total'])} · Тестовая оплата без списания денег"
    elif provider=="stars":
        payment=f"{row['stars']} ⭐ · Telegram Stars"
    elif provider=="referral":
        payment=f"{rub(row['total'])} · Реферальный баланс"
    else:
        name={"lava":"LAVA","platega":"Platega","freekassa":"FreeKassa"}.get(provider,provider)
        payment=f"{rub(row['external'])} · {html.escape(name)}"
    if row["reserved"] and provider!="referral":
        payment+=f"\n{rub(row['reserved'])} · Реферальный баланс"
    end=datetime.fromisoformat(row["until"]).astimezone(timezone.utc)
    lines=[f"<b>✅ {title}</b>",payment,f"Заказ № {row['order_id']}",""]
    if row["order_operation"]!="upgrade":
        lines.append(f"Срок: {row['days']} дн.")
    lines.extend([f"Действует до {end:%d.%m.%Y %H:%M} UTC",f"Устройств: {row['tier']}"])
    if row["tickets"]:
        lines.append(f"Билетов начислено: {row['tickets']}")
    sid=row["paid_sid"]
    base=project.values()["cabinet_url"].rstrip("/")
    if not base.startswith("https://"):
        raise Invalid("Не настроен адрес кабинета.")
    url=base+"/sub/"+slots.link(sid,row["link_version"])
    lines.extend(["","Нажмите на ссылку, чтобы скопировать:",f"<code>{html.escape(url)}</code>"])
    keyboard=InlineKeyboardMarkup(inline_keyboard=[
        [choice("Подключить VPN",f"receipt:connect:{sid}")],
        [choice("Главное меню","receipt:home")]])
    return "\n".join(lines),keyboard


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


def buy_button(plan,plans):
    prices=plan["price_tiers"]
    total=rub(prices[min(prices,key=int)])
    title=buy_title(plan,plans)
    label=f"{title} · от {total}"
    if len(label)>37 and months(plan["duration_days"]):
        label=label.replace(duration(plan["duration_days"]),f"{months(plan['duration_days'])} мес")
    return choice(label,"plan:"+str(plan["id"]))


async def renewals(c,uid):
    # Same last paid tier, scheduled downgrade and active tariff as checkout.price.
    # Number all subscriptions before excluding trials or a retired plan.
    rows=await c.fetch("""WITH owned AS (
        SELECT s.id,s.plan_id,s.is_trial,s.next_tier,s.lifeline_archived_at,
               row_number() OVER (ORDER BY s.created_at,s.id) AS number
        FROM subscriptions s WHERE s.user_id=$1 AND s.slot_mode)
        SELECT s.*,p.duration_days,p.price_tiers,p.base_tickets,last.tier
        FROM owned s JOIN plans p ON p.id=s.plan_id
        CROSS JOIN LATERAL (SELECT tier FROM subscription_periods WHERE subscription_id=s.id
          ORDER BY starts_at DESC LIMIT 1) last
        WHERE NOT s.is_trial AND s.lifeline_archived_at IS NULL AND p.is_active AND p.billing_period='term'
            AND EXISTS(SELECT FROM plan_pools WHERE plan_id=p.id)
        ORDER BY s.id DESC""",uid,timeout=4)
    results=[]
    for row in rows:
        tier=subscriptions.renewal_tier(row,row["tier"],None)
        prices=subscriptions.unpack(row["price_tiers"]) or {}
        if str(tier) not in prices:
            continue
        days=row["duration_days"]
        price=rub(prices[str(tier)])
        label=subscription_label(row["number"],duration(days))+" · "+price
        if len(label)>37 and months(days):
            label=subscription_label(row["number"],f"{months(days)} мес")+" · "+price
        results.append((choice(label,"renew:"+str(row["id"])),row))
    return results


def draw_terms(plans,context):
    if not context:
        return []
    if context["restricted"]:
        return ["Участие в розыгрыше ограничено."]
    lines=[]
    awards=sorted({(p["duration_days"],p["base_tickets"]) for p in plans})
    for days,n in awards:
        word=("билетов" if 11<=n%100<=14 else "билет" if n%10==1
              else "билета" if 2<=n%10<=4 else "билетов")
        lines.append(f"{n} {word} за {duration(days)}")
    if lines:
        lines[0]="Розыгрыш: "+lines[0]
    if lines and context["draw_step"]:
        lines.append("Дополнительно 1 билет за каждые "+rub(context["draw_step"])+".")
    return lines


def tier_screen(item,plans,tiers,tickets):
    count=months(item["duration_days"])
    lines=["Купить на "+duration(item["duration_days"]),"Выберите количество устройств."]
    rows=[]
    for k,v in tiers:
        per=round_half(Decimal(str(v))/(int(k)*(count or 1)))
        unit="за 1 устр./мес" if count else "за 1 устр. за срок"
        label=f"{k} устр. · {rub(v)} ({rub(per)} {unit})"
        if len(label)>41:
            label=f"{k} устр. · {rub(v).replace(' ','')} ({rub(per)} {unit})"
        rows.append([choice(label,f"grant:{item['id']}:{k}")])
    if tickets:
        lines.append("Билеты за покупку\n"+" · ".join(f"{n} устр. — {tickets[n]}" for n,_ in tiers))
    return Screen("\n".join(lines),rows+[back()])


async def quote(pool,uid,tg_id,p):
    async with pool.acquire(timeout=3) as c:
        q=await customer.quote(c,uid,p,channel="bot")
        methods=await checkout.available_methods(c,"bot",uid)
        text=f"{q['name']} · {q['days']} дн. · устройств: {q['tier']}\nК оплате: {rub(q['total'])}"
        if q["tickets"] is not None:
            text+=f"\nБилетов в розыгрыш: +{q['tickets']}"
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
    return Screen(text,rows+[back()],payment_ref=p.request_id)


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
    # The transactional outbox is the sole publisher of successful payments.
    if order["status"]=="confirmed":
        return None
    msg="Заказ оформлен. Проверьте статус после оплаты."
    rows=[]
    if order["payment_url"]:
        rows.append([Button(text="Перейти к оплате",url=order["payment_url"])])
    rows.append([choice("Проверить оплату","order:"+str(order["id"]))])
    if order["status"] not in checkout.OPEN:
        msg="Заказ не оплачен или требует проверки. Подробности в кабинете."
    return Screen(msg,rows+[back()],payment_ref=order["id"])


def pager(page,total,size,key):
    pages=(total+size-1)//size
    if pages<=1:
        return []
    row=[]
    if page:
        row.append(choice("‹ Назад",key(page-1)))
    row.append(choice(f"{page+1} / {pages}","page"))
    if page+1<pages:
        row.append(choice("Вперёд ›",key(page+1)))
    return [row]


def page_arg(args,i):
    page=int(args[i]) if len(args)>i else 0
    if not 0<=page<=999999:
        raise Invalid("Страница недоступна.")
    return page


async def draw_list(pool,uid,page):
    draws=await raffle.participant_draws(pool,uid,page)
    if page and not draws:
        return await draw_list(pool,uid,0)
    if not draws:
        return Screen("Сейчас нет активного тиража. История участия пока пуста.",[back()])
    rows=[]
    for d in draws:
        title=f"Тираж №{d['id']}"
        if d["active"]:
            title="🎉 "+title+" · Идёт"
        rows.append([choice(f"{title} · {d['tickets']} бил.",f"tickets:{d['id']}:{page}")])
    rows+=pager(page,draws[0]["total"],raffle.DRAW_PAGE,lambda i:f"draw:{i}")
    return Screen("Розыгрыши\n\nЗдесь показаны тиражи, в которых вы участвовали, "
                  "и текущий тираж, если он идёт. Выберите тираж, чтобы посмотреть билеты.",rows+[back()])


async def draw_detail(pool,uid,args):
    did=int(args[0])
    source,page,wp=(page_arg(args,i) for i in (1,2,3))
    d=await raffle.participant_draw(pool,uid,did,page,wp)
    status="Идёт" if d["active"] else "Завершён" if d["visible"] and d["finalized_at"] else "Остановлен"
    text=[f"Тираж №{did} · {status}",f"Ваших билетов: {d['tickets']}"]
    rows=[]
    key=f"tickets:{did}:{source}:"
    if not d["visible"]:
        text.append("Номера билетов будут присвоены после остановки тиража." if d["active"]
                    else "Номера билетов пока не опубликованы.")
    elif d["tickets"]:
        text.append("Ваши номера билетов\n"+", ".join(map(str,d["numbers"])))
        rows+=pager(page,d["tickets"],raffle.NUMBER_PAGE,lambda i:f"{key}{i}:{wp}")
    if d["winners"]:
        matches=set(d["matches"])
        nums=[f"{i}) №{n}"+(" 🎉 ваш билет" if n in matches else "")
              for i,n in enumerate(d["winning_numbers"],wp*raffle.WINNER_PAGE+1)]
        text.append("Выпавшие номера"+(" · Вы выиграли!" if matches else "")+"\n"+"\n".join(nums))
        rows+=pager(wp,d["winners"],raffle.WINNER_PAGE,lambda i:f"{key}{page}:{i}")
    rows.extend([[choice("‹ К тиражам",f"draw:{source}")],back()])
    return Screen("\n\n".join(text),rows)


async def menu(pool,bot,guard,uid,tg_id,action):
    route,*args=action.split(":")
    if route=="connect":
        return await connect(pool,guard,uid,int(args[0]) if args else None)
    if route=="support":
        button=support_button()
        return Screen("Свяжитесь с поддержкой, если вам нужна помощь." if button else
                      project.values().get("support_email") or "Контакт поддержки пока не указан.",
                      ([[button]] if button else [])+[back()])
    if route=="cabinet":
        return Screen("Ваши подписки и устройства",[[Button(text="Открыть кабинет",url=cabinet_url())],back()])
    if route=="draw":
        return await draw_list(pool,uid,page_arg(args,0))
    if route=="tickets":
        return await draw_detail(pool,uid,args)
    if route=="offers":
        offers=await customer.catalog(pool)
        async with pool.acquire(timeout=3) as c:
            existing=await renewals(c,uid)
            context=await raffle.ticket_context(c,uid)
        plans=offers["plans"]
        rows=[[button] for button,_ in existing]
        rows.extend([buy_button(p,plans)] for p in plans)
        descriptions=[p for _,p in existing]+plans
        if offers["trial"] and not await pool.fetchval("SELECT trial_granted FROM users WHERE user_id=$1",uid,timeout=3):
            rows.append([choice("Пробный доступ","trial")])
        page=int(args[0]) if args else 0
        start=page*9
        nav=[]
        if page>0:
            nav.append(choice("‹ Назад",f"offers:{page-1}"))
        if start+9<len(rows):
            nav.append(choice("Далее ›",f"offers:{page+1}"))
        title="Продление или новая подписка" if rows else "Тарифов пока нет."
        if existing and start<len(existing):
            title+="\nВыберите подписку для продления или новый тариф."
        conditions=draw_terms(descriptions[start:start+9],context)
        if conditions:
            title+="\n\n"+"\n".join(conditions)
        return Screen(title,rows[start:start+9]+([nav] if nav else [])+[back()])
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


def support_button(label="Чат поддержки"):
    url=project.support_link(telegram=True)
    return Button(text=label,url=url) if url else None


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
                    if screen is None:
                        return
                    if screen.payment_ref:
                        # Resumed invoices must be tracked just like a normal checkout.
                        return await render(pool,bot,tg_id,screen)
                    await bot.send_message(chat_id=tg_id,text=screen.caption,
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=screen.rows) if screen.rows else None,
                        request_timeout=8)
                    return
                receipt_click=callback_mid is not None and arg.startswith("receipt:")
                if receipt_click:
                    arg=arg.removeprefix("receipt:")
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
                    if free_text:
                        await unknown_reply(pool,bot,tg_id)
                    return
                await render(pool,bot,tg_id,screen,starter=user if first else None,
                             fresh=receipt_click or message is not None,home_click=arg=="home")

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
        async def acknowledge():
            try:
                async with asyncio.timeout(4):
                    await query.answer()
            except Exception as exc:
                # A stale callback acknowledgement must not swallow a navigation click.
                log.warning("Callback acknowledgement failed: %s",type(exc).__name__)
        if query.data=="page":
            return await acknowledge()
        await asyncio.gather(acknowledge(),show(query.from_user,query.data or "home",False,
                                               callback_mid=query.message.message_id))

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
