"""Render grounded replies without interpreting model-supplied markup."""
from html import escape

from telegram_api import ApiError

RICH_PART_CHARS = 5000
TEXT_PART_UNITS = 4096


def parts(text, maximum):
    # UTF-16 units keep supplementary characters within either transport limit.
    while text:
        if len(text.encode("utf-16-le")) // 2 <= maximum:
            yield text
            return
        boundary = len(text.encode("utf-16-le")[: maximum * 2].decode("utf-16-le", errors="ignore"))
        end = text.rfind("\n", boundary // 2, boundary)
        if end == -1:
            end = text.rfind(" ", boundary // 2, boundary)
        if end == -1:
            end = boundary
        yield text[:end].rstrip()
        text = text[end:].lstrip()


def send_answer(api, chat_id, text, sources):
    if sources:
        text += "\n\nИсточники\n" + "\n".join(f"• {source}" for source in sources)
    for part in parts(text, RICH_PART_CHARS):
        rich = "<p>" + escape(part).replace("\n", "<br>") + "</p>"
        try:
            api.call("sendRichMessage", {"chat_id": chat_id, "rich_message": {"html": rich}})
        except ApiError as exc:
            if exc.code not in (400, 404):
                raise
            for fallback in parts(part, TEXT_PART_UNITS):
                api.call("sendMessage", {"chat_id": chat_id, "text": fallback})
