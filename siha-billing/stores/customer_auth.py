"""Passwordless entry. The browser nonce and the proof delivered out of band are both required."""
import asyncio
import hmac
import re
import secrets
from uuid import uuid4

from core import config, db, email_normalize, mail
from stores import account_merge as link, users_store as users
from stores.pricing import Invalid


def address(value):
    email=value.strip().lower()
    if not re.fullmatch(r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,180}\.[a-z]{2,20}",email):
        raise Invalid("Проверьте адрес электронной почты.")
    return email


def browser_hash(browser):
    return link.proof("client-browser",browser)


def token_from(request):
    header = request.headers.get("authorization")
    if header is not None:
        token = header.removeprefix("Bearer ")
        return (token if header != token and re.fullmatch(r"[a-zA-Z0-9_-]{43}", token) else ""), True
    return request.cookies.get("imperia_session", ""), False


async def session(pool, token, mini=False):
    if not token or len(token)>96:
        return None
    return await pool.fetchval("""SELECT s.user_id FROM customer_sessions s JOIN users u USING(user_id)
        WHERE s.digest=$1 AND s.mini=$2 AND s.expires_at>now() AND s.generation=u.auth_generation
        AND NOT u.is_deleted AND u.merged_into_user_id IS NULL""",link.proof("client",token),mini,timeout=3)


async def issue(c,uid,mini=False):
    token=secrets.token_urlsafe(32)
    await c.execute("""INSERT INTO customer_sessions(digest,user_id,generation,expires_at,mini)
        SELECT $2,user_id,auth_generation,now()+CASE WHEN $3 THEN interval '12 hours'
        ELSE interval '14 days' END,$3 FROM users WHERE user_id=$1""",uid,link.proof("client",token),mini)
    return token


async def launch(pool,raw,bot_token):
    from stores import telegram_identity as tg
    tid,key,start=tg.validate(raw,bot_token)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        await c.execute("""DELETE FROM mini_launches WHERE digest IN
            (SELECT digest FROM mini_launches WHERE expires_at<now() LIMIT 50 FOR UPDATE SKIP LOCKED)""")
        if not await c.fetchval("""INSERT INTO mini_launches VALUES($1,now()+interval '6 minutes')
              ON CONFLICT DO NOTHING RETURNING true""",link.proof("launch",key)):
            raise Invalid("Этот запуск уже использован. Откройте кабинет заново через Telegram.")
        uid=await tg.identity(c,tid,start)
        await c.execute("""DELETE FROM customer_sessions WHERE user_id=$1 AND expires_at<=now()""",uid)
        return await issue(c,uid,True)


async def other_sessions(pool,uid,token):
    return await pool.fetchval("""SELECT count(*) FROM customer_sessions s JOIN users u USING(user_id)
        WHERE user_id=$1 AND NOT mini AND digest<>$2 AND expires_at>now()
        AND generation=auth_generation""",uid,link.proof("client",token),timeout=3)


async def revoke_others(pool,uid,token,mini):
    digest=link.proof("client",token)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        await db.lock_user(c,uid)
        if not await c.fetchval("""SELECT 1 FROM customer_sessions s JOIN users u USING(user_id)
                WHERE user_id=$1 AND s.digest=$2 AND mini=$3 AND generation=auth_generation
                  AND expires_at>now() FOR UPDATE""",uid,digest,mini):
            raise Invalid("Сеанс уже завершён.")
        revoked=await c.fetchval("""WITH old AS (DELETE FROM customer_sessions WHERE user_id=$1
            AND NOT mini AND digest<>$2 RETURNING 1) SELECT count(*) FROM old""",uid,digest)
        # Invalidate legacy stateless web tickets as well. Never resurrect stale sessions.
        generation=await c.fetchval("""UPDATE users SET auth_generation=auth_generation+1,
            magic_token=NULL,magic_token_expires_at=NULL WHERE user_id=$1 RETURNING auth_generation""",uid)
        await c.execute("""UPDATE customer_sessions SET generation=$2 WHERE user_id=$1 AND generation=$2-1
            AND expires_at>now() AND (mini OR digest=$3)""",uid,generation,digest)
        await c.execute("""DELETE FROM telegram_login_requests r USING users u WHERE u.user_id=$1 AND
            (r.attach=u.user_id OR r.telegram_id=u.tg_id OR lower(r.email)=lower(u.email))""",uid)
        await c.execute("DELETE FROM google_requests WHERE owner_id=$1 AND binding<>$2",uid,digest)
        return {"revoked":revoked}


async def logout(pool,token):
    await pool.execute("DELETE FROM customer_sessions WHERE digest=$1",link.proof("client",token),timeout=3)


async def begin(pool,browser,channel,value,ref,*,preview=None,attach=None):
    if channel not in ("email","telegram") or (attach and channel!="email"):
        raise Invalid("Выберите способ подтверждения.")
    telegram=channel=="telegram"
    if telegram and not config.BOT_USERNAME:
        raise Invalid("Бот пока не подключён.")
    email=None if telegram else address(value)
    if email and not preview and not mail.is_configured():
        raise Invalid("Почта пока не подключена.")
    rid=uuid4()
    otp=link.code() if email else None
    secret=secrets.token_urlsafe(24) if telegram else None
    key=browser_hash(browser)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("DELETE FROM telegram_login_requests WHERE id IN (SELECT id FROM telegram_login_requests WHERE expires_at<now() LIMIT 100 FOR UPDATE SKIP LOCKED)")
        await c.execute("DELETE FROM customer_sessions WHERE digest IN (SELECT digest FROM customer_sessions WHERE expires_at<now() LIMIT 100 FOR UPDATE SKIP LOCKED)")
        await c.execute("UPDATE telegram_login_requests SET consumed_at=now() WHERE browser_hash=$1 AND consumed_at IS NULL",key)
        await c.execute("""INSERT INTO telegram_login_requests
            (id,browser_hash,challenge,email,proof,expires_at,ref,attach)
            VALUES($1,$2,$3,$4,$5,now()+interval '5 minutes',$6,$7)""",rid,key,
            link.proof("tg-login",secret) if secret else None,email,link.proof(rid,otp) if otp else None,ref.upper()[:32],attach)
    result={"id":str(rid)}
    if preview:
        result.update(await preview.challenge(pool,email,secret,otp))
    elif email:
        async with asyncio.timeout(15):
            await mail.send_verification_code(email,otp,minutes=5)
    else:
        result["url"]=f"https://t.me/{config.BOT_USERNAME}?start=web_{secret}"
    return result


async def telegram_challenge(pool,secret,tg_id):
    """Called exclusively by the private chat adapter. Only one chat can claim the nonce."""
    async with pool.acquire(timeout=3) as c,c.transaction():
        rid=await c.fetchval("""UPDATE telegram_login_requests SET challenge=NULL,telegram_id=$2
          WHERE challenge=$1 AND consumed_at IS NULL AND expires_at>clock_timestamp() AND attempts<5
          RETURNING id""",link.proof("tg-login",secret),tg_id)
        if rid:
            otp=link.code()
            await c.execute("UPDATE telegram_login_requests SET proof=$2 WHERE id=$1",rid,link.proof(rid,otp))
            return otp


async def complete(pool,browser,rid,code,attach=None,*,mini=False):
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        row=await c.fetchrow("""SELECT * FROM telegram_login_requests WHERE id=$1 AND browser_hash=$2
            AND consumed_at IS NULL AND attempts<5 AND expires_at>clock_timestamp() FOR UPDATE""",rid,browser_hash(browser))
        if not row or not row["proof"] or attach!=row["attach"]:
            raise Invalid("Начните подтверждение заново в этом браузере.")
        if not hmac.compare_digest(link.proof(rid,code),row["proof"]):
            await c.execute("UPDATE telegram_login_requests SET attempts=attempts+1 WHERE id=$1",rid)
            return None
        email,tg=row["email"],row["telegram_id"]
        canonical=email_normalize.get_canonical_email(email) if email else None
        await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,62))",canonical or str(tg))
        person=await c.fetchrow("""SELECT user_id,email_verified_at,is_deleted,merged_into_user_id,
            credentials_changed_at FROM users WHERE lower(email)=$1 OR tg_id=$2 FOR UPDATE""",email,tg)
        if person and (person["is_deleted"] or person["merged_into_user_id"] or
                       (person["credentials_changed_at"] and person["credentials_changed_at"]>=row["created_at"])):
            raise Invalid("Запрос устарел. Войдите заново.")
        if not person and email and await c.fetchval("SELECT 1 FROM users WHERE canonical_email=$1 AND NOT is_deleted",canonical):
            raise Invalid("Используйте исходный адрес регистрации.")
        if attach:
            if person:
                raise Invalid("Этот адрес уже используется. Выберите объединение аккаунтов.")
            uid=await c.fetchval("""UPDATE users SET email=$2,canonical_email=$3,email_verified_at=now(),
                 auth_generation=auth_generation+1, credentials_changed_at=clock_timestamp()
                 WHERE user_id=$1 AND email IS NULL AND tg_id IS NOT NULL AND NOT is_deleted RETURNING user_id""",
                 attach,email,canonical)
            if not uid:
                raise Invalid("Почту добавить нельзя.")
        elif person:
            uid=person["user_id"]
            if email and not person["email_verified_at"]:
                await c.execute("""UPDATE users SET email_verified_at=now(),password_hash=NULL,
                     email_verification_code=NULL,auth_generation=auth_generation+1 WHERE user_id=$1""",uid)
        else:
            uid=await users.allocate_user_id(c)
            await c.execute("""INSERT INTO users(user_id,user_short,email,canonical_email,email_verified_at,tg_id)
                VALUES($1,$2,$3::text,$4,CASE WHEN $3::text IS NULL THEN NULL ELSE now() END,$5)""",
                uid,users.derive_user_short(uid),email,canonical,tg)
            if row["ref"]:
                inv=await c.fetchval("SELECT user_id FROM users WHERE user_short=$1 AND NOT is_deleted",row["ref"])
                if inv:
                    await users.attribute_referral(c,uid,inv)
        await users.remember_identity(c,uid,"email" if email else "tg",email or tg)
        await c.execute("UPDATE telegram_login_requests SET consumed_at=now(),proof=NULL WHERE id=$1",rid)
        return await issue(c,uid,mini)


async def merge(pool,uid,session_token,step,data,*,preview=None,mini=False):
    if step=="begin":
        if not config.BOT_USERNAME or not preview and not mail.is_configured():
            raise Invalid("Для объединения нужны почта и бот.")
        async with pool.acquire(timeout=3) as c,c.transaction():
            rid,email,otp=await link.begin(c,uid,session_token,data.get("email",""))
        result={"id":str(rid)}
        if preview:
            result.update(await preview.challenge(pool,email,None,otp))
        else:
            async with asyncio.timeout(15):
                await mail.send_verification_code(email,otp,minutes=10)
        return result
    async with pool.acquire(timeout=4) as c,c.transaction(isolation="serializable"):
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='6s'")
        row=await link.get_request(c,uid,session_token,data["id"])
        if step in ("email","telegram"):
            key=await link.verify(c,row,data["code"].strip(),step)
            if not key:
                return None
            if step=="email":
                if preview:
                    return await preview.merge_challenge(c,key)
                return {"url":f"https://t.me/{config.BOT_USERNAME}?start=link_{key}"}
            row=await link.get_request(c,uid,session_token,data["id"])
        if step in ("telegram","preview"):
            result=await link.preview(c,row)
            report=result["report"]
            return dict(revision=result["revision"],phones=report["phone_options"],
                        subscriptions=len(report["subscriptions"]),orders=report["orders"],
                        tickets=report["tickets"],trial_used=report["trial_used"],
                        limited=report["restricted"] or report["blocked"],available=report["available"],
                        reserved=report["reserved"],carry=report["carry"],
                        items=[{k:s[k] for k in ("name","tier","paid_until")} for s in report["subscriptions"]])
        if step!="confirm" or not re.fullmatch("[0-9a-f]{64}",data.get("revision","")):
            raise Invalid("Проверьте шаг объединения.")
        ids=await link.confirm(c,row,data["revision"],data.get("phone") or None)
        if data.get("google_request"):
            from uuid import UUID
            verified=await c.fetchrow("""DELETE FROM google_requests WHERE id=$1 AND owner_id=$2 AND binding=$3
                AND email=$4 AND expires_at>clock_timestamp() AND nonce='' RETURNING subject,email""",
                UUID(data["google_request"]),uid,link.proof("client",session_token),row["address"])
            if not verified or not await c.fetchval("""UPDATE users SET google_id=$2,google_email=coalesce(google_email,$3)
                WHERE user_id=$1 AND (google_id IS NULL OR google_id=$2) RETURNING true""",
                ids[0],verified["subject"],verified["email"]):
                raise Invalid("Подтвердите Google заново.")
        await c.execute("DELETE FROM google_requests WHERE owner_id=ANY($1::bigint[])",ids)
        await c.execute("DELETE FROM customer_sessions WHERE user_id=ANY($1::bigint[])",ids)
        await c.execute("""DELETE FROM telegram_login_requests WHERE email=$1 OR telegram_id=$2
                          OR attach=ANY($3::bigint[])""",row["address"],row["telegram_id"],ids)
        return {"done":True,**({"session":await issue(c,ids[0],True)} if mini else {})}
