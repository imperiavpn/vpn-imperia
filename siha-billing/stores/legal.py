"""Shared publication of the two account documents. Raw editor HTML is never rendered."""
import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from stores import project_settings as project
from stores.pricing import Invalid

DOCUMENTS = {"terms": "terms_of_service", "privacy": "privacy_policy"}
TITLES = {"terms": "Пользовательское соглашение", "privacy": "Политика конфиденциальности"}


class ConsentRequired(Invalid):
    def __init__(self, pending=None):
        super().__init__("Для регистрации примите Условия и Политику конфиденциальности.")
        self.pending = pending


def default(key):
    from bot import bot_content
    # The old inline menu marker belongs to the legacy bot, not the document.
    return bot_content.DEFAULT_MESSAGES[key]["text"].partition("[[")[0].strip()


async def seed(c):
    await c.executemany("""INSERT INTO bot_messages(key,title,text,placeholders)
        VALUES($1,$2,$3,$4) ON CONFLICT(key) DO NOTHING""",
        [(key, TITLES[page], default(key), "{refund_commission}" if page == "terms" else "")
         for page, key in DOCUMENTS.items()])


class _Markup(HTMLParser):
    """Emit only freshly built tags. Lists and paragraphs become portable text layout."""
    def __init__(self, web):
        super().__init__(convert_charrefs=True)
        self.web = web
        self.out = []
        self.stack = []
        self.number = 0

    def handle_data(self, data):
        self.out.append(html.escape(data, quote=False))

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            if len(attrs) != 1 or attrs[0][0] != "href" or "a" in self.stack:
                raise ValueError("У ссылки допустим только один атрибут href.")
            url = attrs[0][1] or ""
            try:
                parsed = urlsplit(url)
                valid = (parsed.scheme == "https" and parsed.hostname and not parsed.username
                         and not parsed.password and (parsed.port is None or parsed.port > 0))
            except ValueError:
                valid = False
            if not valid or re.search(r"""[\s\\<>"'\x00-\x1f\x7f]""", url):
                raise ValueError("Укажите полный адрес ссылки, начинающийся с https://.")
            rel = ' target="_blank" rel="noopener noreferrer"' if self.web else ""
            self.out.append(f'<a href="{html.escape(url)}"{rel}>')
        elif attrs:
            raise ValueError("Атрибуты допустимы только у ссылок.")
        elif tag in ("b", "i", "u"):
            self.out.append(f"<{tag}>")
        elif tag == "br":
            self.out.append("\n")
            return
        elif tag in ("p", "ol", "ul") and not self.stack:
            self.out.append("\n")
            self.number = 0
        elif tag == "li" and self.stack in (["ol"], ["ul"]):
            self.number += 1
            self.out.append(f"{self.number}. " if self.stack[-1] == "ol" else "• ")
        else:
            raise ValueError("Допустимы абзацы, простые списки, b, i, u и a. Проверьте вложенность.")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise ValueError("Проверьте порядок открывающих и закрывающих тегов.")
        self.out.append("\n" if tag in ("p", "li", "ul", "ol") else f"</{tag}>")

    def handle_comment(self, data):
        raise ValueError("Комментарии и служебная разметка не поддерживаются.")

    handle_decl = handle_pi = unknown_decl = handle_comment


def render(value, *, web, commission=""):
    if not isinstance(value, str) or not value.strip() or "[[" in value or len(value) > 16384:
        raise ValueError("Введите документ до 16 384 символов без кнопок бота.")
    parser = _Markup(web)
    # Substitutions can supply text, never new markup.
    value = project.PUBLIC.sub(lambda m: html.escape(project.expand(m[0])), value)
    parser.feed(value.replace("{refund_commission}", html.escape(commission)))
    parser.close()
    if parser.stack:
        raise ValueError("В документе есть незакрытый тег.")
    result = "".join(parser.out).strip()
    if not re.sub(r"<[^>]+>", "", result).strip():
        raise ValueError("Документ не может быть пустым.")
    return result


async def published(pool, page, *, web):
    import asyncio
    from core import config
    key = DOCUMENTS[page]
    raw = await pool.fetchval("SELECT text FROM bot_messages WHERE key=$1", key, timeout=3)
    commission = await asyncio.to_thread(lambda: f"{config.REFUND_COMMISSION_PERCENT:.0f}")
    return render((raw or default(key)).partition("[[")[0], web=web, commission=commission)
