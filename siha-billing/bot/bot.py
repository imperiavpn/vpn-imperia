"""Offline bot presentation helpers. Account actions live in bot.imperia_api."""
import io
from stores.landing_store import message
import qrcode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup


def _make_qr_png(text: str) -> bytes:
    """Генерирует PNG-байты QR-кода для подписочной ссылки."""
    qr = qrcode.QRCode(box_size=10, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _pay_kb(url: str, amount: float) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=message("pay_button",amount=f"{amount:.2f}"), url=url)],
        [InlineKeyboardButton(text=message("menu_button"), callback_data="menu")],
    ])


async def main():
    """The offline profile never starts polling or changes webhooks."""
    return None
