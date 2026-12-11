"""Render grounded replies without interpreting model-supplied markup."""
from html import escape
import re
from threading import Event, Lock, Thread
from time import monotonic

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


def send_answer(api, chat_id, text, sources):
    footer = "Источники · " + " · ".join(sources) if sources else ""
    footer_units = len(footer.encode("utf-16-le")) // 2
    body = list(parts(text, RICH_PART_CHARS)) or [""]
    if footer and footer_units + len(body[-1].encode("utf-16-le")) // 2 > RICH_PART_CHARS:
        body.append("")
    for index, part in enumerate(body):
        foot = footer if index == len(body) - 1 else ""
        rich = rich_body(part)
        if foot:
            rich += f"<footer>{escape(foot)}</footer>"
        try:
            api.call("sendRichMessage", {"chat_id": chat_id, "rich_message": {"html": rich}})
        except ApiError as exc:
            if exc.code not in (400, 404):
                raise
            plain = "\n\n".join(filter(None, (part, foot)))
            for fallback in parts(plain, TEXT_PART_UNITS):
                api.call("sendMessage", {"chat_id": chat_id, "text": fallback})
