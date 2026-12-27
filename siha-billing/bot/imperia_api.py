"""In-process adapters for trusted aiogram handlers. No polling, HTTP impersonation or delivery."""
from contextlib import asynccontextmanager

from aiogram.types import CallbackQuery, Message

from stores.cabinet import account, telegram_user


@asynccontextmanager
async def private_account(pool, event: Message | CallbackQuery):
    """Call only with a private update delivered by the bot dispatcher."""
    message = event.message if isinstance(event, CallbackQuery) else event
    sender = event.from_user
    if (not sender or sender.is_bot or not message or message.chat.type != "private"
            or message.chat.id != sender.id):
        raise PermissionError
    async with pool.acquire() as conn:
        uid = await telegram_user(conn, sender.id)
        yield await account(conn, uid, channel="tg")


@asynccontextmanager
async def private_support(pool, event: Message | CallbackQuery):
    async with private_account(pool, event) as cabinet:
        yield cabinet.support
