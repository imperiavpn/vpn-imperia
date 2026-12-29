"""One service owns writes to the local Geo store. No access to panel or SSH keys."""
import asyncio
import logging
import os
from core import db
from stores import geo_files

log=logging.getLogger(__name__)


async def run():
    # Read a pre-initialized owner profile without starting the owner/bootstrap lifecycle.
    os.environ["IMPERIA_OWNER_DIR"]=os.environ["IMPERIA_GEO_PROFILE_DIR"]
    pool=await db.get_pool()
    async with pool.acquire() as lease:
        if not await lease.fetchval("SELECT pg_try_advisory_lock(520053)"):
            raise RuntimeError("another Geo worker is active")
        running=None
        while True:
            async with asyncio.timeout(8):
                due=await lease.fetchval("""UPDATE geo_heartbeat SET updated_at=now() WHERE id=1
                    RETURNING next_sync IS NULL OR next_sync<=now()""")
                if running is not None and running.done():
                    results=running.result()
                    bad=[name for name,result in zip(geo_files.NAMES,results) if result is not True]
                    for name,result in zip(geo_files.NAMES,results):
                        if isinstance(result,BaseException):
                            log.error("Geo file=%s cause=%s",name,type(result).__name__)
                    await lease.execute("""UPDATE geo_heartbeat SET error=$1,
                        next_sync=CASE WHEN $1::text IS NULL THEN next_sync
                         ELSE least(next_sync,now()+interval '10 minutes') END WHERE id=1""",
                        ",".join(bad) or None)
                    running=None
                if due and running is None:
                    await lease.execute("UPDATE geo_heartbeat SET next_sync=now()+interval '6 hours' WHERE id=1")
                    running=asyncio.gather(*(geo_files.sync(pool,n) for n in geo_files.NAMES),
                                            return_exceptions=True)
            await asyncio.sleep(4)


if __name__=="__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
