"""Customer password policy and shared PostgreSQL budgets for verification mail."""
from datetime import timedelta
import ipaddress
import math
import re
import string

from stores import account_merge, project_settings as project
from stores.pricing import Invalid

SEED = frozenset("""
mailinator.com tempmail.com temp-mail.org temp-mail.io tempmail.io guerrillamail.com
sharklasers.com grr.la yopmail.com 10minutemail.com 10minutemail.net throwawaymail.com
throwawayemail.com dispostable.com fakeinbox.com maildrop.cc getnada.com mytemp.email
mohmal.com trashmail.com
""".split())
DEFAULT = dict(min_length=8, latin=False, upper=False, lower=False, digit=False, special=False,
               numeric_only=False, email_pause=300, ip_pause=60, denied=sorted(SEED), allowed=[])
STEPS = (60, 180, 600, 1800, 7200, 43200, 86400)
# Delay after each unconfirmed delivery. The next request after the final step is denied.
EMAIL_STEPS = (300, 300, 300, 600, 1800, 3600, 18000, 36000, 86400)
BLOCKED = "Отправка кодов на этот адрес заблокирована. Обратитесь в поддержку для разблокировки."
SENT = "Код уже отправлен. Если не получили письмо — проверьте папку «Спам»."
DISPOSABLE = frozenset("""
10minutemail.com 10minutemail.net 10minutemail.org 10minutemail.co.uk 10minutemail.ru
10minutemail.io 10minutemail.us 10minutemail.de 10minemail.com 20minutemail.com
tempmail.com tempmail.org tempmail.net tempmail.ru tempmail.io tempmail.plus tempmail.lol
temp-mail.org temp-mail.io temp-mail.ru temp-mail.com tempmailo.com tempail.com
tempr.email tempinbox.com emailondeck.com mailinator.com mailinator.net mailinator.org
yopmail.com yopmail.fr yopmail.net cool.fr.nf jetable.org jetable.fr.nf
guerrillamail.com guerrillamail.net guerrillamail.org guerrillamail.info guerrillamail.de
guerrillamail.biz guerrillamailblock.com grr.la sharklasers.com spam4.me pokemail.net
dropmail.me dropmail.io dropmail.com maildrop.cc mohmal.com throwawaymail.com
dispostable.com mintemail.com getnada.com nada.email trashmail.com trashmail.net
mailsac.com mailnesia.com fakemail.net getairmail.com mail.tm emailfake.com
burnermail.io mailcatch.com gettempmail.com temp-mail.live mailtemp.net
""".split()) - SEED
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")

DDL = """
CREATE TABLE IF NOT EXISTS verification_budget(
  digest text PRIMARY KEY, opened timestamptz NOT NULL, sent integer NOT NULL DEFAULT 0,
  level smallint NOT NULL DEFAULT 0, blocked_until timestamptz, purge_at timestamptz NOT NULL);
ALTER TABLE verification_budget ADD COLUMN IF NOT EXISTS pending_id uuid;
ALTER TABLE verification_budget ADD COLUMN IF NOT EXISTS email_streak smallint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS penalty_email text;
CREATE INDEX IF NOT EXISTS verification_mail_penalties
    ON verification_budget(email_streak DESC, blocked_until, digest) WHERE penalty_email IS NOT NULL;
CREATE INDEX IF NOT EXISTS verification_pending ON verification_budget(pending_id) WHERE pending_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS verification_budget_expiry ON verification_budget(purge_at);
"""


async def seed(c):
    # A revision marker keeps a deliberately removed domain out on every subsequent migration.
    await c.execute("SELECT revision FROM project_settings WHERE section='project' FOR UPDATE")
    row=(await project.read(c))["project"]
    prev=row["data"].get("auth_policy",{})
    if "numeric_only" in prev:
        return
    policy={**DEFAULT,**{k:v for k,v in prev.items() if k in DEFAULT}}
    policy["denied"]=sorted(set(prev.get("denied",[])) | (SEED-set(policy["allowed"])))
    await project.write(c,"project",dict(row["data"],auth_policy=validate(policy)),
        dict(row["sources"],auth_policy="Настройка проекта"),row["revision"]+1,"migration:6.4",["auth_policy"])


def validate(raw):
    require=project.require
    require(isinstance(raw,dict) and set(raw)==set(DEFAULT),"Проверьте состав настроек авторизации.")
    p=dict(raw)
    for k in ("upper","lower","latin","digit","special","numeric_only"):
        require(type(p[k]) is bool,"Проверьте переключатели пароля.")
    for k,low,high,label in (("min_length",1,72,"Минимальная длина пароля"),
                             ("email_pause",300,86400,"Пауза для почты"),("ip_pause",60,86400,"Пауза для IP")):
        require(type(p[k]) is int and low<=p[k]<=high,f"{label} — целое число от {low} до {high}.")
    for k in ("denied","allowed"):
        require(isinstance(p[k],list) and len(p[k])<=1000,"Допускается до 1000 доменов в списке.")
        domains=[]
        for item in p[k]:
            require(isinstance(item,str),"Укажите домен без @, протокола и пути.")
            for host in re.split(r"[\n,]",item):
                host=host.strip().lower()
                if not host:
                    continue
                require(len(host)<=253 and DOMAIN.fullmatch(host),"Укажите домен без @, протокола и пути.")
                domains.append(host)
        require(len(domains)<=1000,"Слишком много доменов в списке.")
        p[k]=sorted(set(domains))
    require(not set(p["denied"]).intersection(p["allowed"]),"Один домен указан в обоих списках.")
    return p


def current():
    return {**DEFAULT,**(project.current("project") or {}).get("auth_policy",{})}


def public():
    p=current()
    return {k:p[k] for k in ("min_length","latin","upper","lower","digit","special","numeric_only")}


def check_password(value):
    p=current()
    if not isinstance(value,str) or len(value)<p["min_length"]:
        raise Invalid(f"Минимум {p['min_length']} символов.")
    if any(ch.isspace() for ch in value):
        raise Invalid("Пробелы запрещены")
    if len(value.encode())>72:
        raise Invalid("Пароль слишком длинный. Максимум 72 байта.")
    if not value.isprintable():
        raise Invalid("Уберите невидимые символы.")
    if value.isdecimal():
        if not p["numeric_only"]:
            raise Invalid("Добавьте хотя бы одну английскую букву." if p["latin"] else "Пароль не может состоять только из цифр.")
        if not p["latin"] or value.isascii():
            return value
    allowed=string.ascii_letters+string.digits+(string.punctuation if p["special"] else "")
    if p["latin"] and not any(ch in string.ascii_letters for ch in value):
        raise Invalid("Добавьте хотя бы одну английскую букву.")
    if p["latin"] and any(ch not in allowed for ch in value):
        raise Invalid("Используйте английские буквы и цифры"+(" и спецсимволы." if p["special"] else "."))
    for k,test,label in (("upper",str.isupper,"заглавную букву"),("lower",str.islower,"строчную букву"),
                         ("digit",str.isdecimal,"цифру"),("special",lambda ch:not ch.isalnum(),"спецсимвол")):
        if p[k] and not any(test(ch) for ch in value):
            raise Invalid("Добавьте "+label+".")
    return value


def mailbox(email):
    local,host=email.lower().rsplit("@",1)
    local=local.partition("+")[0]
    if host in ("gmail.com","googlemail.com"):
        host="gmail.com"
        local=local.replace(".","")
    if not local or not DOMAIN.fullmatch(host):
        raise Invalid("Проверьте адрес электронной почты.")
    return local+"@"+host


def check_domain(email):
    p=current()
    host=email.rsplit("@",1)[1].lower()
    # Most specific explicit rule wins, including exceptions to built-in domains.
    labels=host.split(".")
    for i in range(len(labels)-1):
        suffix=".".join(labels[i:])
        if suffix in p["allowed"]:
            return
        if suffix in p["denied"] or suffix in DISPOSABLE:
            raise Invalid("Временная или запрещённая почта. Укажите постоянный адрес.")


class Wait(Invalid):
    def __init__(self,seconds,already_sent=False):
        self.already_sent=already_sent
        self.seconds=max(1,math.ceil(seconds))
        h,rest=divmod(self.seconds,3600)
        m,s=divmod(rest,60)
        delay=" ".join(f"{n} {unit}" for n,unit in ((h,"ч"),(m,"мин"),(s,"сек")) if n)
        super().__init__((SENT+" " if already_sent else "")+"Следующий код можно запросить через "+delay+".")


def client_ip(request):
    addr=request.client.host
    if addr in ("127.0.0.1","::1"):
        addr=request.headers.get("x-real-ip") or addr
    try:
        ip=ipaddress.ip_address(addr)
    except ValueError:
        return "unknown"
    return str(getattr(ip,"ipv4_mapped",None) or ip)


async def reserve(c,email,ip,rid):
    """Same transaction as the challenge. Lock both keys in stable order across workers."""
    p=current()
    check_domain(email)
    normalized=mailbox(email)
    addr=account_merge.proof("otp-address",normalized)
    peer=account_merge.proof("otp-ip",ip)
    keys=sorted((addr,peer))
    await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='4s'")
    await c.execute("""DELETE FROM verification_budget WHERE digest IN
        (SELECT digest FROM verification_budget WHERE purge_at<now()
         ORDER BY purge_at LIMIT 32 FOR UPDATE SKIP LOCKED)""")
    await c.execute("""INSERT INTO verification_budget(digest,opened,purge_at)
        SELECT d,now(),now()+interval '1 day' FROM unnest($1::text[]) d ORDER BY d
        ON CONFLICT DO NOTHING""",keys)
    rows=await c.fetch("""SELECT * FROM verification_budget WHERE digest=ANY($1::text[])
                          ORDER BY digest FOR UPDATE""",keys)
    now=await c.fetchval("SELECT clock_timestamp()")
    by_key={row["digest"]:row for row in rows}
    if len(rows)!=2:
        raise Invalid("Не удалось проверить лимит отправки. Повторите позже.")
    mail=by_key[addr]
    if mail["email_streak"]>=len(EMAIL_STEPS) and mail["blocked_until"]<=now:
        raise Invalid(BLOCKED)
    waits={k:(r["blocked_until"]-now).total_seconds() for k,r in by_key.items()
           if r["blocked_until"] and r["blocked_until"]>now}
    if waits:
        raise Wait(max(waits.values()),addr in waits)
    previous=by_key[peer]
    level=previous["level"] if previous["pending_id"] and previous["purge_at"]>now else 0
    seconds=max(p["ip_pause"],STEPS[min(level,len(STEPS)-1)])
    streak=mail["email_streak"]+1
    email_wait=max(p["email_pause"],EMAIL_STEPS[streak-1])
    # Do not let the IP cleanup job erase an unconfirmed series (including a permanent ban).
    # Persist a readable mailbox only for rows that need administrator attention.
    await c.execute("""UPDATE verification_budget SET opened=$2,sent=1,level=0,
           blocked_until=$3,purge_at='infinity',pending_id=$4,email_streak=$5,penalty_email=$6
           WHERE digest=$1""",addr,now,now+timedelta(seconds=email_wait),rid,streak,normalized if streak>=3 else None)
    until=now+timedelta(seconds=seconds)
    await c.execute("""UPDATE verification_budget SET opened=$2,sent=1,level=$3,
           blocked_until=$4,purge_at=$5,pending_id=$6 WHERE digest=$1""",
           peer,now,min(level+1,len(STEPS)),until,until+timedelta(days=1),rid)
    return rows


async def confirmed(c,rid):
    # Only the latest challenge for each dimension can clear its penalty.
    p=current()
    await c.execute("""WITH matched AS (
        SELECT digest FROM verification_budget WHERE pending_id=$1 ORDER BY digest FOR UPDATE)
        UPDATE verification_budget b SET level=0,pending_id=NULL,email_streak=0,penalty_email=NULL,
        purge_at=now()+interval '2 days',
        blocked_until=least(b.blocked_until,b.opened+make_interval(secs=>CASE
            WHEN b.email_streak>0 THEN $2::integer ELSE $3::integer END))
        FROM matched WHERE b.digest=matched.digest AND b.pending_id=$1""",rid,p["email_pause"],p["ip_pause"])


async def delivery_failed(pool,rid,rows):
    # The provider did not acknowledge the send. Keep the minimum pause but don't
    # count a mail outage as another unconfirmed code. Never roll back a newer issue.
    p=current()
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='4s'")
        for row in rows:
            await c.execute("""UPDATE verification_budget SET level=$3, pending_id=$4,
                  email_streak=$5,penalty_email=$6,
                  purge_at=CASE WHEN $5::smallint>0 THEN 'infinity'::timestamptz ELSE now()+interval '2 days' END,
                  blocked_until=opened+make_interval(secs=>CASE WHEN email_streak>0 THEN $7::integer ELSE $8::integer END)
                WHERE digest=$1 AND pending_id=$2""",row["digest"],rid,row["level"],row["pending_id"],
                row["email_streak"],row["penalty_email"],p["email_pause"],p["ip_pause"])


def _revision(row):
    return account_merge.proof("otp-reset",str(row["pending_id"]))


async def penalties(pool,page=1):
    page_size=20
    if type(page) is not int or not 1<=page<=100000:
        raise Invalid("Проверьте номер страницы.")
    rows=await pool.fetch("""SELECT penalty_email,email_streak,blocked_until,pending_id,
        email_streak>=$1 AND blocked_until<=now() AS banned,blocked_until>now() AS waiting
        FROM verification_budget WHERE penalty_email IS NOT NULL
        ORDER BY email_streak DESC,blocked_until,digest LIMIT $2 OFFSET $3""",
        len(EMAIL_STEPS),page_size+1,(page-1)*page_size,timeout=4)
    return dict(page=page,more=len(rows)>page_size,items=[
        dict(email=r["penalty_email"],count=r["email_streak"],banned=r["banned"],waiting=r["waiting"],
             until=r["blocked_until"].isoformat(),revision=_revision(r)) for r in rows[:page_size]])


async def reset_email(pool,email,revision,actor):
    from stores.subscriptions import audit
    if not isinstance(email,str) or len(email)>254 or "@" not in email or not isinstance(revision,str):
        raise Invalid("Проверьте адрес.")
    addr=account_merge.proof("otp-address",mailbox(email))
    async with pool.acquire(timeout=3) as c,c.transaction():
        await c.execute("SET LOCAL lock_timeout='2s'; SET LOCAL statement_timeout='4s'")
        row=await c.fetchrow("""SELECT pending_id,email_streak FROM verification_budget
            WHERE digest=$1 AND penalty_email IS NOT NULL FOR UPDATE""",addr)
        if not row or revision!=_revision(row):
            raise Invalid("Состояние изменилось. Обновите список штрафов.")
        await c.execute("""UPDATE verification_budget SET email_streak=0,penalty_email=NULL,
             level=0,pending_id=NULL,purge_at=now()+interval '2 days',
             blocked_until=least(blocked_until,opened+make_interval(secs=>$2))
             WHERE digest=$1""",addr,current()["email_pause"])
        await audit(c,actor,"auth.email.reset","mailbox:"+addr[:20],{"streak":row["email_streak"]})
