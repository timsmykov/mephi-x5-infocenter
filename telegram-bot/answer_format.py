"""Render grounded replies without interpreting model-supplied markup."""
from html import escape
import re
from threading import Event, Lock, Thread
from time import monotonic, time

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


def rich_body(text):
    blocks = []
    items = []

    def end_list():
        if items:
            blocks.append("<ol>" + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ol>")
            items.clear()

    for line in text.splitlines():
        item = re.fullmatch(r"([1-9][0-9]*)\.\s+(.+)", line)
        if item and int(item[1]) == len(items) + 1:
            items.append(item[2])
        else:
            end_list()
            if line.strip():
                blocks.append(f"<p>{escape(line.strip())}</p>")
    end_list()
    return "".join(blocks)


class AnswerDraft:
    def __init__(self, api, chat_id, draft_id):
        self.api = api
        self.chat_id = chat_id
        self.draft_id = draft_id
        self.last_sent = 0.0
        self.previous = ""
        self.available = True
        self.lock = Lock()
        self.stopped = Event()
        self.worker = None

    def send(self, html, *, refresh=False):
        with self.lock:
            if refresh:
                if monotonic() - self.last_sent < 20:
                    return False
                html = self.previous
            if self.stopped.is_set() or not self.available or (html == self.previous and not refresh):
                return False
            try:
                self.api.call("sendRichMessageDraft", {
                    "chat_id": self.chat_id, "draft_id": self.draft_id, "rich_message": {"html": html},
                }, timeout=3)
            except ApiError as exc:
                if exc.code != 429:
                    self.available = False
                self.last_sent = monotonic()
                return False
            self.previous = html
            self.last_sent = monotonic()
            return True

    def renew(self):
        while not self.stopped.wait(5):
            if self.available and monotonic() - self.last_sent >= 20:
                self.send(None, refresh=True)

    def thinking(self):
        if self.send("<tg-thinking>Ищу ответ в базе знаний</tg-thinking>"):
            self.worker = Thread(target=self.renew, daemon=True)
            self.worker.start()
        else:
            try:
                self.api.call("sendChatAction", {"chat_id": self.chat_id, "action": "typing"}, timeout=3)
            except ApiError:
                pass

    def stop(self):
        self.stopped.set()
        if self.worker:
            self.worker.join()

    def preview(self, text):
        if not text.strip() or monotonic() - self.last_sent < 0.6:
            return
        preview = next(parts(text, RICH_PART_CHARS), "")
        self.send(rich_body(preview))


def send_timed(api, method, fields, question_date, render):
    if type(question_date) is not int or question_date <= 0:
        return api.call(method, {**fields, **render("")})

    def elapsed(sent_at):
        return f"Ответ за {max(0, sent_at - question_date)} с"

    provisional = elapsed(int(time()))
    sent = api.call(method, {**fields, **render(provisional)})
    if isinstance(sent, dict) and type(sent.get("date")) is int and type(sent.get("message_id")) is int:
        measured = elapsed(sent["date"])
        if measured != provisional:
            try:
                api.call("editMessageText", {**fields, "message_id": sent["message_id"], **render(measured)})
            except ApiError:
                # The answer is already in the chat. The provisional timing stays visible.
                pass
    return sent


def send_answer(api, chat_id, text, sources, *, question_date=None):
    footer = "Источники · " + " · ".join(sources) if sources else ""
    footer_units = len(footer.encode("utf-16-le")) // 2
    body = list(parts(text, RICH_PART_CHARS)) or [""]
    timing_units = 40 if question_date else 0
    if footer_units + timing_units + len(body[-1].encode("utf-16-le")) // 2 > RICH_PART_CHARS:
        body.append("")

    for index, part in enumerate(body):
        last = index == len(body) - 1
        foot = footer if last else ""
        sent_at = question_date if last else None
        rich = rich_body(part)

        def rich_payload(timing):
            caption = " · ".join(filter(None, (foot, timing)))
            html = rich + (f"<footer>{escape(caption)}</footer>" if caption else "")
            return {"rich_message": {"html": html}}

        try:
            send_timed(api, "sendRichMessage", {"chat_id": chat_id}, sent_at, rich_payload)
        except ApiError as exc:
            if exc.code not in (400, 404):
                raise
            plain = "\n\n".join(filter(None, (part, foot)))
            fallback_parts = list(parts(plain, TEXT_PART_UNITS - timing_units))
            for block in fallback_parts[:-1]:
                api.call("sendMessage", {"chat_id": chat_id, "text": block})
            if fallback_parts or sent_at:
                tail = fallback_parts[-1] if fallback_parts else ""
                send_timed(api, "sendMessage", {"chat_id": chat_id}, sent_at,
                           lambda timing: {"text": "\n\n".join(filter(None, (tail, timing)))})
