from html import escape
import logging
from pathlib import Path
from textwrap import wrap

from telegram_api import ApiError


FIXTURES = Path(__file__).with_name("fixtures")
SCREENSHOTS = ("inventory-1.png", "inventory-2.png")

DEMO_HTML = r"""
<h2>Сверка остатков на складе</h2>
<p>Учебная карточка ДЕМО-РЦ-001 · Условные данные</p>
<table>
<tr><th>Товар</th><th>По учёту</th><th>По факту</th><th>Разница</th></tr>
<tr><td>Позиция А</td><td>12</td><td>11</td><td>−1</td></tr>
<tr><td>Позиция Б</td><td>8</td><td>8</td><td>0</td></tr>
</table>
<tg-math-block>\Delta = N_{\text{факт}} - N_{\text{учёт}}</tg-math-block>
<figure><img src="tg://photo?id=page1"><figcaption>Страница 1 · Лист сверки</figcaption></figure>
<figure><img src="tg://photo?id=page2"><figcaption>Страница 2 · Чек-лист оформления</figcaption></figure>
<p><a href="https://core.telegram.org/bots/api#rich-messages">Формат Telegram Rich Messages</a></p>
"""

DEMO_TEXT = (
    "Сверка остатков на складе. Учебная карточка ДЕМО-РЦ-001.\n\n"
    "Позиция А: по учёту 12, по факту 11, разница −1.\n"
    "Позиция Б: по учёту 8, по факту 8, разница 0.\n\n"
    "Разница = количество по факту − количество по учёту."
)


def sample_rows():
    return [
        f"Участок {number:02d}. По учёту {40 + number} коробок, при обходе найдено "
        f"{39 + number}. В учебном листе сверки записана разница −1. "
        "Перед подведением итогов проверьте дату пересчёта и единицу измерения. "
        "Если данные для строки расходятся, отметьте её в списке для повторного пересчёта."
        for number in range(1, 17)
    ]


def plain_parts(text, limit=4096):
    current = ""
    for paragraph in text.split("\n\n"):
        if len(paragraph) > limit:
            if current:
                yield current
                current = ""
            yield from wrap(paragraph, width=limit)
            continue
        combined = f"{current}\n\n{paragraph}" if current else paragraph
        if len(combined) > limit:
            yield current
            current = paragraph
        else:
            current = combined
    if current:
        yield current


def send_demo(api, chat_id, *, long=False):
    html = DEMO_HTML
    text = DEMO_TEXT
    if long:
        rows = sample_rows()
        html += "<h3>Приложение · Результаты по участкам</h3>"
        html += "".join(f"<p>{escape(row)}</p>" for row in rows)
        html += "<p><b>Конец учебного приложения</b></p>"
        text += "\n\n" + "\n\n".join(rows) + "\n\nКонец учебного приложения"

    media = []
    uploads = {}
    for number, filename in enumerate(SCREENSHOTS, 1):
        field = f"document_page_{number}"
        media.append({"id": f"page{number}", "media": {"type": "photo", "media": f"attach://{field}"}})
        uploads[field] = (filename, "image/png", (FIXTURES / filename).read_bytes())
    try:
        api.call("sendRichMessage", {"chat_id": chat_id, "rich_message": {"html": html, "media": media}},
                 uploads=uploads)
    except ApiError as error:
        if error.code in (400, 404):
            try:
                for part in plain_parts(text):
                    api.call("sendMessage", {"chat_id": chat_id, "text": part})
            except ApiError as fallback:
                if fallback.code is not None and fallback.code < 500:
                    raise
                logging.warning("Не удалось подтвердить доставку запасного текста: %s", fallback)
        elif error.code is None or error.code >= 500:
            logging.warning("Не удалось подтвердить доставку Rich Message: %s", error)
        else:
            raise
