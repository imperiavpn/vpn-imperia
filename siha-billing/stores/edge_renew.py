"""Run from imperia-edge-renew.timer. Do not mix DNS sync and ACME work."""
import asyncio
from core import db
from stores import edge_flow


async def renew_due():
    pool=await db.get_pool()
    failed=0
    try:
        async with pool.acquire() as c:
            due=await c.fetch("""SELECT id FROM edge_domains WHERE enabled AND
                (delivery_pending OR renew_after<=now()) ORDER BY id""")
            for row in due:
                try:
                    await edge_flow.run(c,row['id'],'cert',actor='edge-renew')
                except ValueError:
                    failed+=1
            print(f'Access certificates due={len(due)} failures={failed}',flush=True)
    finally:
        await db.close_pool()
    return int(bool(failed))


if __name__=='__main__':
    raise SystemExit(asyncio.run(renew_due()))
