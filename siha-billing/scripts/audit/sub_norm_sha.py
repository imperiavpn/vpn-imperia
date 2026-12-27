"""sha256 тела ответа /sub после зануления самоменяющихся полей.

Зачем: побайтовая сверка «до/после» деплоя даёт ложные срабатывания. REALITY
`shortId` приходит из панели узла (код берёт `sids[0]` — panel/xray_api.py:1297
и :1428), значение меняется само и бывает разной длины (4-14 символов), из-за
чего «плывёт» и размер тела. Контрольный опыт 24.09.2026: два снимка подряд
БЕЗ единой правки кода дали 3 расхождения из 15, все только по sid.

Зануляем ровно эти поля и ничего больше: любое ДРУГОЕ изменение выдачи должно
ломать хеш, иначе инструмент перестанет ловить регрессии.

Вход: путь к файлу с телом (plain-подписка = base64 ссылок, json = сам конфиг).
Выход: первые 16 hex-символов sha256 нормализованного текста.
"""
import base64
import hashlib
import re
import sys

_SHORT_ID_JSON = re.compile(r'("shortId"\s*:\s*")[^"]*"')   # json-конфиг Xray
_SID_QUERY = re.compile(r'(\bsid=)[^&#\s]*')                # vless://…?sid=…


def normalized_sha(raw: bytes) -> str:
    body = raw
    if raw.lstrip()[:1] not in (b"{", b"["):
        # plain-подписка приходит как base64 списка ссылок
        try:
            body = base64.b64decode(raw, validate=False)
        except Exception:
            body = raw
    text = body.decode("utf-8", "replace")
    text = _SHORT_ID_JSON.sub(r'\1<norm>"', text)
    text = _SID_QUERY.sub(r'\1<norm>', text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: sub_norm_sha.py <файл-с-телом>")
    with open(sys.argv[1], "rb") as fh:
        print(normalized_sha(fh.read()))
