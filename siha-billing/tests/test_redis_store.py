"""Unit-тесты core.redis_store — create_pubsub_client минует BlockingConnectionPool."""
from __future__ import annotations



def test_create_pubsub_client_no_pool():
    """Изолированный pubsub-клиент не должен использовать BlockingConnectionPool
    (иначе долгоживущая подписка выест общий пул и entry_tokens/sessions начнут
    валиться с «No connection available» — как было в инциденте после ed1eb6e)."""
    from core import redis_store
    from redis.asyncio.connection import BlockingConnectionPool

    c = redis_store.create_pubsub_client()
    # У Redis-клиента есть connection_pool. Проверяем — не Blocking*.
    assert c.connection_pool is not None
    assert not isinstance(c.connection_pool, BlockingConnectionPool), (
        "create_pubsub_client должен создавать выделенный Redis-клиент "
        "без BlockingConnectionPool — иначе теряется весь смысл helper'а."
    )


def test_create_pubsub_client_socket_keepalive_health_check():
    """socket_keepalive + health_check_interval нужны чтобы раньше замечать
    разрыв и не держать мёртвое соединение до TCP-таймаута."""
    from core import redis_store

    c = redis_store.create_pubsub_client()
    kwargs = c.connection_pool.connection_kwargs
    assert kwargs.get("socket_keepalive") is True
    # health_check_interval может лежать в разных местах в зависимости от версии
    # redis-py; проверяем через public API:
    hc = kwargs.get("health_check_interval")
    assert hc == 30, f"health_check_interval должен быть 30, получено {hc!r}"


def test_create_pubsub_client_uses_sessions_db_by_default():
    """SESSIONS DB — тот же слот что и у shared redis_store.get_redis().
    Мы делим DB, но не пул соединений."""
    from core import config, redis_store

    c = redis_store.create_pubsub_client()
    assert c.connection_pool.connection_kwargs.get("db") == config.REDIS_DB_SESSIONS


def test_create_pubsub_client_custom_db():
    """Можно указать другую DB (например ARQ) — параметр db учитывается."""
    from core import redis_store

    c = redis_store.create_pubsub_client(db=5)
    assert c.connection_pool.connection_kwargs.get("db") == 5
