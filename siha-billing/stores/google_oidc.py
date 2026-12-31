"""Google authorization code flow. The browser returning from Google never receives a Mini App token."""
import asyncio
import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import jwt

from core import config, email_normalize, http_client, runtime_services
from stores import account_merge as link, customer_auth as auth, users_store as users, legal
from stores.pricing import Invalid

log=logging.getLogger(__name__)
AUTH="https://accounts.google.com/o/oauth2/v2/auth"
TOKEN="https://oauth2.googleapis.com/token"
JWKS="https://www.googleapis.com/oauth2/v3/certs"
_keys={}
_until=0
_lock=asyncio.Lock()


def credentials():
    path=os.environ.get("CREDENTIALS_DIRECTORY")
    if not path:
        return "", ""
    def read(name):
        try:
            return (Path(path)/name).read_text().strip()
        except FileNotFoundError:
            return ""
    return read("GOOGLE_CLIENT_ID") or config.GOOGLE_CLIENT_ID, read("GOOGLE_CLIENT_SECRET")


CLIENT, SECRET = ("", "") if runtime_services.managed() else credentials()


def current():
    if runtime_services.managed():
        return config.GOOGLE_CLIENT_ID, config.GOOGLE_CLIENT_SECRET
    return CLIENT, SECRET


def enabled():
    client, secret = current()
    return bool(client and secret and config.CABINET_BASE_URL and config.CABINET_BASE_URL.startswith("https://"))


def redirect():
    return config.CABINET_BASE_URL.rstrip("/")+"/google/callback"


def challenge(value):
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).decode().rstrip("=")


async def begin(pool,binding,uid,mini):
    state=secrets.token_urlsafe(32)
    rid=uuid4()
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("""DELETE FROM google_requests WHERE id IN (SELECT id FROM google_requests
            WHERE expires_at<now() LIMIT 50 FOR UPDATE SKIP LOCKED)""")
        await c.execute("""INSERT INTO google_requests(id,binding,owner_id,mini,expires_at,nonce,verifier,challenge)
            VALUES($1,$2,$3,$4,now()+interval '5 minutes',$5,$6,$7)""",rid,binding,uid,mini,
            secrets.token_urlsafe(32),secrets.token_urlsafe(48),link.proof("launch-google",state))
    return dict(id=str(rid),url=config.CABINET_BASE_URL.rstrip("/")+"/google#"+state)


async def authorize(pool,key,browser):
    state=secrets.token_urlsafe(32)
    row=await pool.fetchrow("""UPDATE google_requests SET browser=$2,challenge=$3
        WHERE challenge=$1 AND browser IS NULL AND expires_at>now() RETURNING nonce,verifier""",
        link.proof("launch-google",key),auth.browser_hash(browser),link.proof("state",state),timeout=3)
    if not row:
        raise Invalid("Запустите вход через Google заново.")
    return {"url":AUTH+"?"+urlencode(dict(client_id=current()[0],redirect_uri=redirect(),response_type="code",
        scope="openid email",state=state,nonce=row["nonce"],code_challenge=challenge(row["verifier"]),
        code_challenge_method="S256",prompt="select_account"))}


async def key_for(client,kid):
    global _keys,_until
    async with _lock:
        if _until<=time.monotonic() or (kid not in _keys and _until-time.monotonic()<270):
            res=await client.get(JWKS)
            res.raise_for_status()
            _keys={k["kid"]:jwt.PyJWK.from_dict(k).key for k in res.json()["keys"]
                   if k.get("alg")=="RS256" and k.get("kty")=="RSA" and k.get("use")=="sig"}
            _until=time.monotonic()+300
        return _keys[kid]


async def exchange(row,code):
    try:
        client_id, secret = current()
        async with asyncio.timeout(12),http_client.RoutedClient("google",timeout=7) as client:
            response=await client.post(TOKEN,data=dict(client_id=client_id,client_secret=secret,
                redirect_uri=redirect(),code=code,code_verifier=row["verifier"],grant_type="authorization_code"))
            response.raise_for_status()
            token=response.json()["id_token"]
            key=await key_for(client,jwt.get_unverified_header(token)["kid"])
            claims=await asyncio.to_thread(jwt.decode,token,key,algorithms=["RS256"],audience=client_id,
                issuer=["accounts.google.com","https://accounts.google.com"],
                options={"require":["exp","iat","aud","iss","sub","nonce","email","email_verified"]})
            sub=claims["sub"]
            if (not hmac.compare_digest(claims["nonce"],row["nonce"]) or claims["email_verified"] is not True
                or claims.get("azp",client_id)!=client_id or not 1<=len(sub)<=255 or not sub.isascii()
                or int(claims["iat"])<time.time()-360):
                raise ValueError
            return sub,auth.address(claims["email"])
    except (TimeoutError,httpx.HTTPError,jwt.PyJWTError,ValueError,TypeError,KeyError,AttributeError) as exc:
        log.warning("Google sign-in rejected: %s",type(exc).__name__)
        raise Invalid("Не удалось подтвердить профиль Google. Повторите вход.") from None


async def callback(pool,state,code,browser,binding):
    row=await pool.fetchrow("""UPDATE google_requests SET challenge=NULL
        WHERE challenge=$1 AND browser=$2 AND (mini OR binding=$3) AND expires_at>now() RETURNING *""",
        link.proof("state",state),auth.browser_hash(browser),binding,timeout=3)
    if not row:
        raise Invalid("Этот запрос Google недействителен или уже использован.")
    sub,email=await exchange(row,code)
    otp=link.code() if row["mini"] else secrets.token_urlsafe(32)
    if not await pool.fetchval("""UPDATE google_requests SET subject=$2,email=$3,code_hash=$4,verifier=''
        WHERE id=$1 AND expires_at>now() RETURNING true""",row["id"],sub,email,link.proof(row["id"],otp),timeout=3):
        raise Invalid("Срок входа истёк.")
    if row["mini"]:
        return dict(code=otp)
    try:
        return await finish(pool,row["id"],binding,otp)
    except legal.ConsentRequired:
        # Keep the verified, one-use proof bound to this browser. Never repeat OAuth.
        raise legal.ConsentRequired({"id":str(row["id"]),"code":otp}) from None


async def finish(pool,rid,binding,code,*,accepted=False):
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='3s'; SET LOCAL statement_timeout='5s'")
        row=await c.fetchrow("""SELECT * FROM google_requests WHERE id=$1 AND binding=$2
            AND attempts<5 AND expires_at>clock_timestamp() AND code_hash IS NOT NULL FOR UPDATE""",rid,binding)
        if not row or not hmac.compare_digest(row["code_hash"],link.proof(rid,code)):
            if row:
                await c.execute("UPDATE google_requests SET attempts=attempts+1 WHERE id=$1",rid)
            return {"invalid":True}
        await c.execute("DELETE FROM google_requests WHERE id=$1",rid)
        owner,sub,email=row["owner_id"],row["subject"],row["email"]
        canonical=email_normalize.get_canonical_email(email)
        await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,63))",sub)
        await c.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,62))",canonical)
        match=await c.fetchrow("""SELECT * FROM users WHERE google_id=$1 FOR UPDATE""",sub)
        if not match:
            match=await c.fetchrow("""SELECT * FROM users WHERE lower(email)=$1 OR canonical_email=$2
                ORDER BY user_id LIMIT 1 FOR UPDATE""",email,canonical)
        if match and (match["is_deleted"] or match["merged_into_user_id"] or
                      match["google_id"] and match["google_id"]!=sub or
                      match["credentials_changed_at"] and match["credentials_changed_at"]>=row["created_at"]):
            raise Invalid("Состав аккаунта изменился. Войдите заново.")
        if owner:
            user=await c.fetchrow("""SELECT u.google_id,u.tg_id,u.email FROM users u JOIN customer_sessions s USING(user_id)
                 WHERE s.user_id=$1 AND s.digest=$2 AND s.mini=$3 AND s.expires_at>now()
                 AND s.generation=u.auth_generation AND NOT u.is_deleted AND u.merged_into_user_id IS NULL FOR UPDATE""",
                 owner,binding,row["mini"])
            if not user or user["google_id"] and user["google_id"]!=sub:
                raise Invalid("Аккаунт уже изменился. Войдите заново.")
            if match and match["user_id"]!=owner:
                if user["tg_id"] and not user["email"] and match["email_verified_at"] and not match["tg_id"]:
                    # Reuse the two-channel proof, review and transfer, never merge on matching email alone.
                    await c.execute("""INSERT INTO google_requests(id,owner_id,binding,mini,expires_at,nonce,verifier,subject,email)
                         VALUES($1,$2,$3,$4,now()+interval '10 minutes','','',$5,$6)""",
                         rid,owner,binding,row["mini"],sub,match["email"])
                    return dict(merge=match["email"],google_request=str(rid))
                raise Invalid("У профиля уже есть отдельный кабинет. Обратитесь в поддержку.")
            await c.execute("UPDATE users SET google_id=$2,google_email=$3 WHERE user_id=$1",owner,sub,email)
            return {"attached":True}
        if match:
            if match["google_id"]!=sub:
                raise Invalid("Войдите по почте и привяжите Google в разделе «Мой аккаунт».")
            uid=match["user_id"]
        else:
            if accepted is not True:
                raise legal.ConsentRequired()
            uid=await users.allocate_user_id(c)
            await c.execute("""INSERT INTO users(user_id,user_short,email,canonical_email,email_verified_at,google_id,google_email,
                    terms_accepted_at,terms_source) VALUES($1,$2,$3::text,$4,now(),$5,$3::text,now(),'web')""",uid,users.derive_user_short(uid),email,canonical,sub)
            await users.remember_identity(c,uid,"email",email)
        return {"session":await auth.issue(c,uid)}
