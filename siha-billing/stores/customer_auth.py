"""Web sessions, password sign-in and independent out-of-band login proofs."""
import asyncio
import hmac
import re
import secrets
from uuid import uuid4

from core import config, db, email_normalize, mail
from stores import account_merge as link, users_store as users, legal, auth_policy
from stores.pricing import Invalid


def address(value):
    if not isinstance(value,str):
        raise Invalid("Проверьте адрес электронной почты.")
    email=value.strip().lower()
    if not re.fullmatch(r"[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,180}\.[a-z]{2,20}",email):
        raise Invalid("Проверьте адрес электронной почты.")
    auth_policy.mailbox(email)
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
        AND (NOT s.mini OR u.terms_accepted_at IS NOT NULL)
        AND NOT u.is_deleted AND u.merged_into_user_id IS NULL""",link.proof("client",token),mini,timeout=3)


async def issue(c,uid,mini=False):
    token=secrets.token_urlsafe(32)
    await c.execute("""INSERT INTO customer_sessions(digest,user_id,generation,expires_at,mini)
        SELECT $2,user_id,auth_generation,now()+CASE WHEN $3 THEN interval '12 hours'
        ELSE interval '14 days' END,$3 FROM users WHERE user_id=$1""",uid,link.proof("client",token),mini)
    return token


async def launch(pool,raw,bot_token):
    from stores import telegram_identity as tg
    tid,key,start,profile=tg.validate(raw,bot_token)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'")
        await c.execute("""DELETE FROM mini_launches WHERE digest IN
            (SELECT digest FROM mini_launches WHERE expires_at<now() LIMIT 50 FOR UPDATE SKIP LOCKED)""")
        if not await c.fetchval("""INSERT INTO mini_launches VALUES($1,now()+interval '6 minutes')
              ON CONFLICT DO NOTHING RETURNING true""",link.proof("launch",key)):
            raise Invalid("Этот запуск уже использован. Откройте кабинет заново через Telegram.")
        uid=await tg.identity(c,tid,start,profile=profile)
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
        return await _revoke_web(c,uid,digest)


async def _revoke_web(c,uid,digest):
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



# Do not reserve a database connection while bcrypt is running.
_password_slots=asyncio.Semaphore(2)


def password_input(value):
    return auth_policy.check_password(value)


async def set_password(pool,uid,token,mini,value):
    from core import auth
    from stores import subscriptions
    plain=password_input(value)
    digest=link.proof("client",token)
    async with asyncio.timeout(10),_password_slots:
        hashed=await auth.hash_password_async(plain)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        await db.lock_user(c,uid)
        row=await c.fetchrow("""
            SELECT u.password_hash IS NOT NULL AS existed
            FROM customer_sessions s JOIN users u USING(user_id)
            WHERE s.user_id=$1 AND s.digest=$2 AND s.mini=$3 AND s.expires_at>clock_timestamp()
              AND s.generation=u.auth_generation AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
              AND ((u.email IS NOT NULL AND u.email_verified_at IS NOT NULL)
                   OR (u.email IS NULL AND u.google_id IS NOT NULL AND u.google_email IS NOT NULL))
            FOR UPDATE OF u,s""",uid,digest,mini)
        if not row:
            raise Invalid("Нужен действующий сеанс аккаунта с подтверждённой почтой или Google.")
        await c.execute("""UPDATE users SET password_hash=$2,credentials_changed_at=clock_timestamp()
                           WHERE user_id=$1""",uid,hashed)
        report=await _revoke_web(c,uid,digest)
        await subscriptions.audit(c,"client","password.change" if row["existed"] else "password.set",
                                  str(uid),report)
        return report


async def password_login(pool,email,value):
    from core import auth
    email=address(email)
    failure="Почта или пароль не подошли. Можно войти по коду из письма."
    # Registration policy changes do not invalidate existing password hashes.
    if not isinstance(value,str) or not value or len(value.encode())>72 or "\x00" in value:
        raise Invalid(failure)
    plain=value
    rows=await pool.fetch("""
        SELECT user_id,password_hash,auth_generation FROM users
        WHERE ((lower(email)=$1 AND email_verified_at IS NOT NULL)
               OR (email IS NULL AND google_id IS NOT NULL AND lower(google_email)=$1))
          AND NOT is_deleted AND merged_into_user_id IS NULL LIMIT 2
        """,email,timeout=3)
    candidate=rows[0] if len(rows)==1 else None
    async with asyncio.timeout(10),_password_slots:
        if candidate and candidate["password_hash"]:
            valid=await auth.verify_password_async(plain,candidate["password_hash"])
        else:
            # Unknown addresses and code-only accounts take the same expensive path.
            await auth.hash_password_async(plain)
            valid=False
    if not valid:
        raise Invalid(failure)
    uid=candidate["user_id"]
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        await db.lock_user(c,uid)
        # Recheck ownership and the exact credential after the slow verification.
        current=await c.fetchval("""SELECT password_hash FROM users WHERE user_id=$1
            AND auth_generation=$2 AND NOT is_deleted AND merged_into_user_id IS NULL
            AND ((lower(email)=$3 AND email_verified_at IS NOT NULL) OR
                 (email IS NULL AND google_id IS NOT NULL AND lower(google_email)=$3))
            FOR UPDATE""",uid,candidate["auth_generation"],email)
        if not current or not hmac.compare_digest(current,candidate["password_hash"]):
            raise Invalid(failure)
        return await issue(c,uid)


async def logout(pool,token):
    await pool.execute("DELETE FROM customer_sessions WHERE digest=$1",link.proof("client",token),timeout=3)


async def _deliver(pool,rid,email,otp,budget):
    try:
        async with asyncio.timeout(15):
            await mail.send_verification_code(email,otp,minutes=6)
    except (mail.MailError,TimeoutError,OSError):
        await auth_policy.delivery_failed(pool,rid,budget)
        raise mail.MailError("Письмо не отправлено.") from None


async def begin(pool,browser,channel,value,ref,*,preview=None,attach=None,ip="unknown"):
    if channel not in ("email","telegram") or (attach and channel!="email"):
        raise Invalid("Выберите способ подтверждения.")
    telegram=channel=="telegram"
    if telegram and not config.BOT_USERNAME:
        raise Invalid("Бот пока не подключён.")
    email=None if telegram else address(value)
    if email:
        auth_policy.check_domain(email)
    if email and not preview and not mail.is_configured():
        raise Invalid("Почта пока не подключена.")

    rid=uuid4()
    otp=link.code() if email else None
    secret=secrets.token_urlsafe(24) if telegram else None
    key=browser_hash(browser)
    async with pool.acquire(timeout=3) as c,c.transaction():
        if email:
            budget=await auth_policy.reserve(c,email,ip,rid)
        await c.execute("DELETE FROM telegram_login_requests WHERE id IN (SELECT id FROM telegram_login_requests WHERE expires_at<now() LIMIT 100 FOR UPDATE SKIP LOCKED)")
        await c.execute("DELETE FROM customer_sessions WHERE digest IN (SELECT digest FROM customer_sessions WHERE expires_at<now() LIMIT 100 FOR UPDATE SKIP LOCKED)")
        await c.execute("UPDATE telegram_login_requests SET consumed_at=now() WHERE browser_hash=$1 AND consumed_at IS NULL",key)
        await c.execute("""INSERT INTO telegram_login_requests
            (id,browser_hash,challenge,email,proof,expires_at,ref,attach)
            VALUES($1,$2,$3,$4,$5,clock_timestamp()+interval '6 minutes',$6,$7)""",rid,key,
            link.proof("tg-login",secret) if secret else None,email,link.proof(rid,otp) if otp else None,ref.upper()[:32],attach)
    result={"id":str(rid)}
    if preview:
        result.update(await preview.challenge(pool,email,secret,otp))
    elif email:
        await _deliver(pool,rid,email,otp,budget)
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


async def complete(pool,browser,rid,code,attach=None,*,mini=False,accepted=False,password=None,keep_token=None):
    hashed=None
    if accepted is True and not attach and password is not None:
        # Never run bcrypt on arbitrary invalid proof submissions. Recheck under lock below.
        expected=await pool.fetchval("""SELECT proof FROM telegram_login_requests
            WHERE id=$1 AND browser_hash=$2 AND email IS NOT NULL AND attach IS NULL AND consumed_at IS NULL
              AND attempts<5 AND expires_at>clock_timestamp()""",rid,browser_hash(browser),timeout=3)
        if expected and hmac.compare_digest(link.proof(rid,code),expected):
            from core import auth
            plain=password_input(password)
            async with asyncio.timeout(10),_password_slots:
                hashed=await auth.hash_password_async(plain)
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        if attach and keep_token:
            await _lock_initiator(c,attach,keep_token,mini)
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
            credentials_changed_at,email IS NULL AND google_id IS NOT NULL AS google_only
            FROM users WHERE lower(email)=$1 OR tg_id=$2 OR
             (email IS NULL AND google_id IS NOT NULL AND lower(google_email)=$1)
            ORDER BY email IS NULL,user_id LIMIT 1 FOR UPDATE""",email,tg)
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
                 WHERE user_id=$1 AND email IS NULL AND google_id IS NULL AND tg_id IS NOT NULL AND NOT is_deleted RETURNING user_id""",
                 attach,email,canonical)
            if not uid:
                raise Invalid("Почту добавить нельзя.")
        elif person:
            uid=person["user_id"]
            if email and not person["email_verified_at"] and not person["google_only"]:
                await c.execute("""UPDATE users SET email_verified_at=now(),password_hash=NULL,
                     email_verification_code=NULL,auth_generation=auth_generation+1 WHERE user_id=$1""",uid)
        else:
            # Email existence is checked only after proof of ownership. A missing
            # checkbox rolls back without consuming the verified one-time code.
            if not email:
                raise Invalid("Сначала примите условия в боте и повторите вход.")
            if accepted is not True:
                raise legal.ConsentRequired()
            if not hashed:
                raise Invalid("Задайте пароль для нового аккаунта.")
            password_input(password)
            uid=await users.allocate_user_id(c)
            await c.execute("""INSERT INTO users(user_id,user_short,email,canonical_email,email_verified_at,
                    terms_accepted_at,terms_source,password_hash) VALUES($1,$2,$3,$4,now(),now(),'web',$5)""",
                uid,users.derive_user_short(uid),email,canonical,hashed)
            if row["ref"]:
                inv=await c.fetchval("SELECT user_id FROM users WHERE user_short=$1 AND NOT is_deleted",row["ref"])
                if inv:
                    await users.attribute_referral(c,uid,inv)
        if email:
            await auth_policy.confirmed(c,rid)
        await users.remember_identity(c,uid,"email" if email else "tg",email or tg)
        await c.execute("UPDATE telegram_login_requests SET consumed_at=now(),proof=NULL WHERE id=$1",rid)
        if attach and keep_token:
            # Keep the initiating session valid. Other credentials stay on the old generation.
            await c.execute("""UPDATE customer_sessions s SET generation=u.auth_generation
                FROM users u WHERE u.user_id=$1 AND s.user_id=u.user_id AND s.digest=$2""",
                uid,link.proof("client",keep_token))
            return keep_token
        return await issue(c,uid,mini)


async def _lock_initiator(c,uid,token,mini):
    await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='6s'")
    if not await c.fetchval("""SELECT true FROM customer_sessions s JOIN users u USING(user_id)
          WHERE s.digest=$1 AND s.user_id=$2 AND s.mini=$3 AND s.expires_at>clock_timestamp()
            AND s.generation=u.auth_generation AND NOT u.is_deleted AND u.merged_into_user_id IS NULL
            AND (NOT s.mini OR u.terms_accepted_at IS NOT NULL) FOR UPDATE OF s""",
          link.proof("client",token),uid,mini):
        raise Invalid("Сеанс завершён. Войдите в исходный аккаунт заново.")


async def merge(pool,uid,session_token,step,data,*,preview=None,mini=False,ip="unknown"):
    if step=="begin":
        async with pool.acquire(timeout=3) as c,c.transaction():
            await _lock_initiator(c,uid,session_token,mini)
            tg_only=await c.fetchval("""SELECT tg_id IS NOT NULL AND email IS NULL AND google_id IS NULL
                 FROM users WHERE user_id=$1""",uid)
            if tg_only:
                email=address(data.get("email"))
                auth_policy.check_domain(email)
                target=await c.fetchrow("""SELECT tg_id IS NOT NULL AS linked,coalesce(email,google_email) AS address
                    FROM users WHERE NOT is_deleted AND (lower(email)=$1 OR
                     (email IS NULL AND google_id IS NOT NULL AND lower(google_email)=$1) OR canonical_email=$2)
                    ORDER BY lower(coalesce(email,google_email))=$1 DESC LIMIT 1""",
                    email,email_normalize.get_canonical_email(email))
                if not target:
                    return {"channel":"attach"}
                if target["linked"]:
                    raise Invalid("Эта почта уже привязана к другому аккаунту Telegram.")
                if target["address"].lower()!=email:
                    raise Invalid("Используйте исходный адрес регистрации.")
            challenge_id=uuid4()
            if tg_only:
                budget=await auth_policy.reserve(c,email,ip,challenge_id)
            rid,channel,email,secret=await link.begin_signed(c,uid,session_token,email if tg_only else "",rid=challenge_id)
            if (channel=="email")!=tg_only:
                raise Invalid("Данные изменились. Начните заново.")
            result={"id":str(rid),"channel":channel}
            if channel=="telegram":
                if preview:
                    result.update(await preview.merge_challenge(c,secret))
                elif config.BOT_USERNAME:
                    result["url"]=f"https://t.me/{config.BOT_USERNAME}?start=link_{secret}"
                else:
                    raise Invalid("Бот пока не подключён.")
                return result
            if not preview and not mail.is_configured():
                raise Invalid("Почта пока не подключена.")
        if preview:
            result.update(await preview.challenge(pool,email,None,secret))
        else:
            await _deliver(pool,rid,email,secret,budget)
        return result
    async with pool.acquire(timeout=4) as c,c.transaction(isolation="serializable"):
        await _lock_initiator(c,uid,session_token,mini)
        row=await link.get_request(c,uid,session_token,data["id"])
        if step in ("email","telegram"):
            key=await link.verify(c,row,data["code"].strip(),step)
            if not key:
                return None
            if step=="email":
                await auth_policy.confirmed(c,row["id"])
            if step=="email" and key is not True:
                if preview:
                    return await preview.merge_challenge(c,key)
                return {"url":f"https://t.me/{config.BOT_USERNAME}?start=link_{key}"}
            row=await link.get_request(c,uid,session_token,data["id"])
        if step in ("email","telegram","preview"):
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
