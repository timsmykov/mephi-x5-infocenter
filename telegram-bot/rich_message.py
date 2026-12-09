import logging
from pathlib import Path

from telegram_api import ApiError


DEMO_HTML = r"""
<h2>Сверка остатков</h2>
<p>Учебный пример. В таблице ниже условные значения.</p>
<table>
<tr><th>Товар</th><th>По учёту</th><th>По факту</th><th>Разница</th></tr>
<tr><td>Позиция А</td><td>12</td><td>11</td><td>−1</td></tr>
<tr><td>Позиция Б</td><td>8</td><td>8</td><td>0</td></tr>
</table>
<tg-math-block>\Delta = N_{\text{факт}} - N_{\text{учёт}}</tg-math-block>
<figure><img src="tg://photo?id=demo"><figcaption>Иллюстрация к примеру</figcaption></figure>
"""

DEMO_TEXT = (
    "Сверка остатков. Учебный пример.\n\n"
    "Позиция А: по учёту 12, по факту 11, разница −1.\n"
    "Позиция Б: по учёту 8, по факту 8, разница 0.\n\n"
    "Разница = количество по факту − количество по учёту."
)


def send_demo(api, chat_id):
    illustration = Path(__file__).with_name("avatar.jpg").read_bytes()
    try:
        api.call(
            "sendRichMessage",
            {"chat_id": chat_id, "rich_message": {
                "html": DEMO_HTML,
                "media": [{"id": "demo", "media": {"type": "photo", "media": "attach://illustration"}}],
            }},
            uploads={"illustration": ("avatar.jpg", "image/jpeg", illustration)},
        )
    except ApiError as error:
        if error.code in (400, 404):
            try:
                api.call("sendMessage", {"chat_id": chat_id, "text": DEMO_TEXT})
            except ApiError as fallback:
                if fallback.code is not None and fallback.code < 500:
                    raise
                logging.warning("Не удалось подтвердить доставку запасного текста: %s", fallback)
        elif error.code is None or error.code >= 500:
            logging.warning("Не удалось подтвердить доставку Rich Message: %s", error)
        else:
            raise
