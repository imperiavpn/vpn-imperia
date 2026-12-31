"""Cold-start index, pre-SQL admission and bounded single-flight for signed /sub links."""
import asyncio
import hashlib
import hmac
import logging
import re
import time
from collections import OrderedDict

from starlette.responses import Response
from stores import slots, slot_json, hwid_connections
from panel import xray_json

log = logging.getLogger(__name__)
TOKEN = re.compile(r"s([1-9][0-9]{0,17})\.[0-9a-f]{64}")
HWID = re.compile(r"[a-zA-Z0-9._:@+/-]{1,64}")
# Limits per rolling window starting on first use: all, per device, no fingerprint.
LIMITS = (120, 12, 4)
WINDOW = 60
LUA = """
local n=tonumber(redis.call('GET',KEYS[1]) or '0')
if n>=tonumber(ARGV[1]) then return 0 end
if redis.call('INCR',KEYS[1])==1 then redis.call('EXPIRE',KEYS[1],ARGV[3]) end
if tonumber(redis.call('GET',KEYS[2]) or '0')>=tonumber(ARGV[2]) then return 0 end
if redis.call('INCR',KEYS[2])==1 then redis.call('EXPIRE',KEYS[2],ARGV[3]) end
return 1
"""
INDEX = """
local old=redis.call('HGET',KEYS[1],ARGV[1])
if not old or string.sub(old,1,20)<string.sub(ARGV[2],1,20) then
 redis.call('HSET',KEYS[1],ARGV[1],ARGV[2])
end
return 1
"""


def fail(status):
    headers = {"Cache-Control":"no-store"}
    if status in (429, 503):
        headers["Retry-After"] = str(WINDOW if status == 429 else 3)
    return Response(status_code=status, headers=headers)


def fingerprint(h):
    ua = h.get("user-agent","")[:350]
    raw = h.get("x-hwid","").strip()
    if not raw and (h.get("x-client","").strip().lower()=="incy" or ua.lower().startswith("incy/")):
        raw = h.get("x-device-id","").strip()
    return dict(hwid=raw if HWID.fullmatch(raw) else None,
                app_name=(h.get("x-client") or ua.partition("/")[0])[:50],
                device_os=h.get("x-device-os","")[:50], device_model=h.get("x-device-model","")[:128],
                os_version=h.get("x-ver-os","")[:32],
                app_version=h.get("x-app-version","")[:32] or hwid_connections.parse_app_version(ua))


class LocalBudget:
    """Bounded, single event-loop, fail closed when all buckets are live."""
    def __init__(self, maximum=16384):
        self.buckets = OrderedDict()
        self.maximum = maximum

    def take(self,key,limit,seconds=WINDOW):
        now = time.monotonic()
        while self.buckets and next(iter(self.buckets.values()))[0] <= now:
            self.buckets.popitem(last=False)
        if key not in self.buckets:
            if len(self.buckets) >= self.maximum:
                return False
            self.buckets[key] = [now+seconds,0]
        bucket = self.buckets[key]
        if bucket[1] >= limit:
            return False
        bucket[1] += 1
        return True


class Guard:
    def __init__(self, pool, redis):
        self.pool, self.redis = pool, redis
        self.entries = {}
        self.watermark = 0
        self.sync_lock = asyncio.Lock()
        self.next_full = 0
        self.pending = {}
        self.budget = LocalBudget()
        self.redis_retry = 0
        self.last_sync = 0
        self.redis_failures = 0
        self.cache_key = "sub:versions:v1"

    def degraded(self,exc):
        self.redis_failures += 1
        if self.redis_retry <= time.monotonic():
            log.warning("Subscription guard using local limits: %s",type(exc).__name__)
        self.redis_retry = time.monotonic()+3
        self.next_full = 0

    async def accept_batch(self,rows):
        updates = []
        for sid,version,event in rows:
            if event >= self.entries.get(sid,(-1,-1))[1]:
                self.entries[sid] = (version,event)
                updates.append((sid,version,event))
        if not updates or time.monotonic()<self.redis_retry:
            return
        try:
            async with asyncio.timeout(1):
                async with self.redis.pipeline(transaction=False) as pipe:
                    for sid,version,event in updates:
                        pipe.eval(INDEX,1,self.cache_key,str(sid),f"{event:020d}:{version}")
                    await pipe.execute()
        except Exception as exc:
            self.degraded(exc)

    async def sync(self):
        async with self.sync_lock:
            start = time.monotonic()
            since = self.watermark if start < self.next_full else 0
            if not since:
                self.next_full = start+300
            # Snapshot xmin is a safe low-water mark even if transactions commit out of order.
            floor = await self.pool.fetchval("SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint",timeout=3)
            stamp, last = since, 0
            while True:
                rows = await self.pool.fetch("""SELECT sid,version,event,stamp FROM sub_link_versions
                    WHERE (stamp,sid)>($1,$2) ORDER BY stamp,sid LIMIT 500""",stamp,last,timeout=4)
                if not rows:
                    break
                await self.accept_batch([tuple(r)[:3] for r in rows])
                stamp,last = rows[-1]["stamp"], rows[-1]["sid"]
                if len(rows)<500:
                    break
            self.watermark = floor
            self.last_sync = time.monotonic()

    async def follow(self):
        while True:
            await asyncio.sleep(1)
            try:
                await self.sync()
            except Exception as exc:
                log.error("Subscription registry refresh failed: %s",type(exc).__name__)

    async def expose(self,sid,version):
        # Called by the authenticated cabinet before disclosing a freshly issued URL.
        if self.entries.get(sid,(-1,))[0] != version:
            r = await self.pool.fetchrow("SELECT sid,version,event FROM sub_link_versions WHERE sid=$1",sid,timeout=3)
            if r:
                await self.accept_batch([r])
        return self.entries.get(sid,(-1,))[0]==version

    async def allowed(self,sid,hwid):
        key = "guard:{"+str(sid)+"}"
        child = key+":"+(slots.digest(hwid) if hwid else "missing")
        limit = LIMITS[1 if hwid else 2]
        if time.monotonic() >= self.redis_retry:
            try:
                async with asyncio.timeout(.45):
                    return bool(await self.redis.eval(LUA,2,key,child,LIMITS[0],limit,WINDOW))
            except Exception as exc:
                self.degraded(exc)
        return self.budget.take(key,LIMITS[0]//4) and self.budget.take(child,max(1,limit//3))

    def verify(self,token):
        m = TOKEN.fullmatch(token)
        if not m:
            return None
        sid = int(m[1])
        version = self.entries.get(sid,(-1,))[0]
        if version<0 or not hmac.compare_digest(token,slots.link(sid,version)):
            return None
        return sid,version

    async def serve(self,token,headers):
        matched = self.verify(token)
        if not matched:
            return fail(404)
        sid, version = matched
        fp = fingerprint(headers)
        if not await self.allowed(sid,fp["hwid"]):
            return fail(429)
        ua = headers.get("user-agent","")[:350]
        client=headers.get("x-client","").strip().lower()
        from stores.monthly_traffic import CLIENT_LINKS
        if client in CLIENT_LINKS and xray_json.client_kind_from_ua(ua)=="generic" and not ua.lower().startswith(client):
            ua=client+"/"+ua
        kind = xray_json.client_kind_from_ua(ua)
        variant = "generic+geo" if kind=="generic" and xray_json.ua_keeps_geo(ua) else kind
        key = (sid,version,variant,hashlib.sha256(repr((ua,fp)).encode()).digest())
        task = self.pending.get(key)
        if not task:
            if len(self.pending) >= (4 if time.monotonic()<self.redis_retry else 24):
                return fail(503)
            task = asyncio.create_task(self._respond(token,fp,ua,variant,sid,version))
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key,None))
        return await asyncio.shield(task)

    async def _respond(self,token,fp,ua,variant,sid,version):
        try:
            async with asyncio.timeout(10):
                out = await slot_json.serve(self.pool,token,fp,ua,variant)
                if out.status_code==200 and not await self.pool.fetchval(
                    "SELECT 1 FROM subscriptions WHERE id=$1 AND slot_mode AND link_version=$2",
                    sid,version,timeout=2):
                    return fail(404)
                if self.entries[sid][0]!=version:
                    return fail(404)
                return out
        except Exception as exc:
            log.error("Subscription response failed: %s",type(exc).__name__)
            return fail(503)
