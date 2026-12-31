"""Only used by the SSH-only preview. Never loaded by api.client_app:app."""
import secrets
from datetime import timedelta
from uuid import uuid4

from core import config
from stores import account_merge, checkout, customer_auth, slots
from stores.pricing import Invalid


class Preview:
    mini_key=secrets.token_urlsafe(32)
    base="http://127.0.0.1:18620"
    labels={"add_device":"+ Тестовое устройство","banner":"Режим проверки · без списания денег и подключения к VPN."}

    async def follow(self,pool):
        from tests import client_feed
        await client_feed.follow(pool)

    async def verify(self,pool):
        if (config.DB_NAME!="imperia_client62" or config.DB_USER!="imperia_client62"
                or checkout.providers_enabled() or config.REDIS_PORT!=56462 or not await pool.fetchval(
                "SELECT current_user='imperia_client62' AND current_database()='imperia_client62' AND NOT EXISTS(SELECT FROM node_tokens) AND NOT EXISTS(SELECT FROM servers WHERE host NOT LIKE '%.invalid')")):
            raise RuntimeError("Not a preview database")

    async def challenge(self,pool,email,secret,otp):
        if email and not email.endswith("@example.test"):
            raise Invalid("В тестовом контуре используйте адрес вида имя@example.test.")
        if secret:
            otp=await customer_auth.telegram_challenge(pool,secret,620062)
        return {"mock":otp}

    async def merge_challenge(self,c,secret):
        otp=await account_merge.bot_challenge(c,secret,620062)
        if not otp:
            raise Invalid("Тестовый Telegram уже связан с другой почтой.")
        return {"mock":otp}

    async def invoice(self,**params):
        return dict(transactionId="preview-"+uuid4().hex,url="https://checkout.invalid/"+params["payload"])

    async def pay(self,pool,uid,oid):
        row=await pool.fetchrow("""SELECT o.provider,o.external,p.provider_payment_id AS tx
          FROM orders o JOIN payments p ON p.id=o.payment_id WHERE o.id=$1 AND o.user_id=$2""",oid,uid)
        if not row or not (row["tx"] or "").startswith("preview-"):
            raise Invalid("Счёт не найден.")
        result=await checkout.settle(pool,row["provider"],"confirmed",row["external"],tx=row["tx"],oid=oid,source="preview")
        return {"status":result}

    @staticmethod
    def present_devices(view):
        """Decorate only synthetic preview rows. Do not rewrite identities or activity in either DB."""
        samples=(
            ("DESKTOP-L4J77RP_x86_64","Happ","4.7.2","Windows","Windows 10",600),
            ("iPhone 15 Pro","v2RayTun","3.10.15","iOS","18.4",2),
            ("PC | Windows 10 Pro","v2RayTun","3.10.15","Windows","Windows 10 Pro",35),
            ("Samsung Galaxy S24","INCY","2.8.1","Android","15",0),
            ("MacBook Air M3","Happ","4.7.2","macOS","15.4",90),
            ("iPad Air","INCY","2.7.0","iPadOS","18.2",2900),
            ("Pixel 9 Pro","v2RayTun","3.10.11","Android","16",325),
            ("ThinkPad T14","Happ","4.5.0","Linux","Ubuntu 24.04",7000),
            ("iPhone 13 mini","Happ","4.6.1","iOS","17.7",78),
            ("Xiaomi 14","INCY","2.8.0","Android","14",850),
            ("Домашний компьютер","v2RayTun","3.10.15","Windows 11","11",28),
            ("Mac mini","INCY","2.8.1","macOS","14.5",2000),
            ("OnePlus 12","Happ","4.7.0","Android","15",912),
            ("iPad Pro 11″","v2RayTun","3.10.9","iPadOS","18.3",149),
            ("ASUS Zenbook","Happ","4.6.7","Windows","11 Pro",20),
            ("iPhone 16","INCY","2.7.6","iOS","18.4",12000),
            ("Galaxy Tab S9","Happ","4.7.2","Android","14",134),
            ("Рабочий ноутбук","INCY","2.8.0","Linux","Fedora 41",54),
            ("","v2RayTun","3.10.15","Android","13",5000),
            ("MacBook Pro 14″","Happ","4.6.9","macOS","15.2",3240),
        )
        from tests.client_feed import DRAW_NUMBERS
        for draw in (view.get("draws") or {}).get("items",[]):
            draw["number"]=DRAW_NUMBERS.get(draw["started_at"],draw["id"])
        for sub in view.get("access") or []:
            for d in sub["devices"]:
                if d.get("name")!="Тестовое устройство":
                    continue
                i=(d["slot_num"]-1)%len(samples)
                model,app,version,system,release,minutes=samples[i]
                d.update(name=model,app=app,app_version=version,os=system,os_version=release,
                         seen=view["now"]-timedelta(minutes=minutes),
                         added_at=view["now"]-timedelta(days=30-i))

    async def device(self,pool,uid,sid):
        async with pool.acquire() as c,c.transaction():
            v=await c.fetchval("""UPDATE subscriptions SET sync_state='ready'
                WHERE id=$1 AND user_id=$2 RETURNING link_version""",sid,uid)
            if v is None:
                raise Invalid("Подписка недоступна.")
            fp=dict(hwid=secrets.token_hex(16),device_os="Android",device_model="Тестовое устройство",app_name="INCY")
            status,_=await slots.admit(c,sid,slots.link(sid,v),fp)
            if status!=200:
                raise Invalid("Нет свободных мест или доступ ограничен.")
            return {"done":True}


from api.client_app import create_app
app=create_app(Preview())

# These paths exist only on the isolated, loopback-only ASGI instance.
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pathlib import Path


BOT_MEDIA = Path(__file__).resolve().parents[1] / "bot" / "media"
ARTWORK = ("avatar.png", "header.mp4", "description.gif", "welcome.gif")


@app.get("/preview/bot")
def media_demo():
    html = Path(__file__).with_name("bot_preview.html").read_text(encoding="utf-8")
    for asset in ARTWORK:
        size = (BOT_MEDIA / asset).stat().st_size
        label = f"{size / 1_000_000:.2f} МБ".replace(".", ",") if size >= 1_000_000 else f"{size / 1000:.0f} КБ"
        html = html.replace("__" + asset + "__", label)
    return HTMLResponse(html)


@app.get("/preview/bot/{asset}")
async def demo_asset(asset: str):
    from fastapi import HTTPException
    if asset in ("preview.css", "preview.js"):
        return FileResponse(Path(__file__).with_name(asset))
    if asset not in ARTWORK:
        raise HTTPException(404)
    return FileResponse(BOT_MEDIA / asset)


@app.get("/preview/mini")
async def simulate_mini():
    import hmac,json,time
    from urllib.parse import urlencode
    fields=dict(auth_date=str(int(time.time())),query_id=secrets.token_hex(16),
                user=json.dumps({"id":620062,"first_name":"Demo"}))
    key=hmac.digest(b"WebAppData",app.state.preview.mini_key.encode(),"sha256")
    fields["hash"]=hmac.digest(key,"\n".join(f"{k}={fields[k]}" for k in sorted(fields)).encode(),"sha256").hex()
    return RedirectResponse("/cabinet#"+urlencode({"tgWebAppData":urlencode(fields),"tgWebAppPlatform":"web"}))
