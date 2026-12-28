"""Link a verified Telegram identity and a verified email without transferring business rows."""
from core import auth, db, redis_store
from stores import support_store as support


async def register(conn, email: str, password_hash: str) -> int:
    return await conn.fetchval(
        """INSERT INTO users(email,email_verified_at,password_hash)
           VALUES ($1,now(),$2) RETURNING user_id""", email, password_hash,
    )


async def merge_history(conn, keep: int, retire: int):
    # Journals and both independent subscriptions remain keyed by their original owner.
    # One contact per merged account. A number is never a key for identifying another user.
    await conn.execute(
        """INSERT INTO draw_contacts(user_id,phone) SELECT $1::bigint,phone FROM draw_contacts
           WHERE user_id=$2 ON CONFLICT (user_id) DO NOTHING""", keep, retire,
    )
    # Prefer the current account's external inviter. Never pay an internal referral.
    await conn.execute(
        """UPDATE users SET invited_by=(
             SELECT imperia_account(invited_by) FROM users WHERE user_id IN ($1,$2)
             AND imperia_account(invited_by) NOT IN ($1,$2) ORDER BY (user_id=$1) DESC LIMIT 1
           ) WHERE user_id=$1""", keep, retire,
    )
    threads = await conn.fetch(
        """SELECT id,user_id FROM support_threads WHERE user_id IN ($1,$2)
           AND status='open' ORDER BY (user_id=$1) DESC FOR UPDATE""", keep, retire,
    )
    if len(threads) == 2:
        first, second = (row["id"] for row in threads)
        old = await support.open_session_for_thread(conn, second)
        if old and await support.open_session_for_thread(conn, first):
            await support.close_session(conn, old["id"], "admin")
        await conn.execute(
            """UPDATE imperia_support_payloads SET thread_id=$1,
               request_id=CASE WHEN request_id IN (SELECT request_id FROM imperia_support_payloads
                                                    WHERE thread_id=$1) THEN gen_random_uuid() ELSE request_id END
               WHERE thread_id=$2""", first, second,
        )
        await support.merge_open_threads(conn, first, second)
    await conn.execute("UPDATE support_threads SET user_id=$1 WHERE user_id=$2", keep, retire)


async def combine(conn, *, session: str, actor: int, telegram_uid: int, email: str,
                  password: str, new_email_allowed: bool) -> int:
    """Caller has consumed a session-bound email proof or a purpose-specific Telegram proof."""
    credential = await conn.fetchrow(
        """SELECT user_id,password_hash,email_verified_at FROM users WHERE email=$1""", email,
    )
    if credential:
        email_uid = credential["user_id"]
        password_hash = credential["password_hash"]
        if (not credential["email_verified_at"] or not password_hash
                or not await auth.verify_password_async(password, password_hash)):
            raise ValueError("Invalid credentials")
    else:
        if not new_email_allowed or actor != telegram_uid or len(password) < 10:
            raise ValueError("Invalid credentials")
        password_hash = await auth.hash_password_async(password)
        email_uid = None
    if actor not in (telegram_uid, email_uid) or telegram_uid == email_uid:
        raise PermissionError

    async with conn.transaction():
        await db.lock_two_users(conn, telegram_uid, email_uid or telegram_uid)
        ids = sorted({telegram_uid, email_uid or telegram_uid})
        rows = await conn.fetch(
            """SELECT user_id,email,password_hash,email_verified_at,tg_id FROM users
               WHERE user_id=ANY($1::bigint[]) AND NOT is_deleted AND NOT is_frozen
               AND NOT is_chargeback_banned ORDER BY user_id FOR UPDATE""", ids,
        )
        users = {r["user_id"]: r for r in rows}
        if len(users) != len(ids) or await auth.read_session_token(session) != actor:
            raise PermissionError
        tg = users[telegram_uid]
        if not tg["tg_id"] or tg["email"] is not None:
            raise ValueError("Already linked")
        keep, retire = telegram_uid, None
        if email_uid is not None:
            owner = users[email_uid]
            if (owner["tg_id"] is not None or owner["email"] != email or not owner["email_verified_at"]
                    or owner["password_hash"] != password_hash):
                raise ValueError("Already linked")
            keep, retire = (actor, telegram_uid if actor == email_uid else email_uid)
            await merge_history(conn, keep, retire)
            await conn.execute(
                """UPDATE users SET is_deleted=true,tg_id=NULL,email=NULL,password_hash=NULL,
                   email_verified_at=NULL WHERE user_id=$1""", retire,
            )
        await conn.execute(
            """UPDATE users SET tg_id=$2,email=$3,password_hash=$4,email_verified_at=now()
               WHERE user_id=$1""", keep, tg["tg_id"], email, password_hash,
        )
        await conn.execute(
            """INSERT INTO imperia_identity_links(account_id,retired_id,last_award)
               SELECT $1,$2,coalesce(max(id),0) FROM draw_awards WHERE user_id=ANY($3::bigint[])""",
            keep, retire, ids,
        )
        # Fail closed. A Redis error rolls back the link, at worst requiring a fresh login.
        for uid in ids:
            await redis_store.incr(f"sess:epoch:{uid}")
    return keep
