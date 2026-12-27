"""Redis readiness only. Never cache or reuse an issued subscription."""
import logging
from redis.asyncio import Redis
from redis.asyncio.connection import BlockingConnectionPool
from core import config

log = logging.getLogger(__name__)
_pool: BlockingConnectionPool | None = None
_redis: Redis | None = None


async def _get_redis() -> Redis:
    global _pool, _redis
    if _redis is None:
        _pool = BlockingConnectionPool(
            host=config.REDIS_HOST,
            port=config.REDIS_PORT, password=config.REDIS_PASSWORD,
            db=config.REDIS_DB_SUB_CACHE,
            max_connections=20,
            timeout=2,
            decode_responses=True,
            socket_timeout=2,
            socket_connect_timeout=2,
        )
        _redis = Redis(connection_pool=_pool)
        log.info("Sub-cache Redis ready (db=%d)", config.REDIS_DB_SUB_CACHE)
    return _redis
