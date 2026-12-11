"""Render grounded replies without interpreting model-supplied markup."""
from html import escape
import re
from threading import Event, Lock, Thread
from time import monotonic, time

from source_reference import Citation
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


CITATION_MARKER = re.compile(r"\[\[([a-z0-9-]+#[0-9]+)\]\]")


def rich_body(text, citations=None):
    citations = citations or {}

    def inline(value):
        return CITATION_MARKER.sub(lambda match: citations.get(match[1], ""), escape(value))

    blocks = []
    items = []

    def end_list():
        if items:
            blocks.append("<ol>" + "".join(f"<li>{inline(item)}</li>" for item in items) + "</ol>")
            items.clear()

    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        item = re.fullmatch(r"([1-9][0-9]{0,2})\.\s+(.+)", line)
        if item and int(item[1]) == len(items) + 1:
            items.append(item[2])
        else:
            end_list()
            if stripped.startswith("|"):
                end = index
                while end < len(lines) and lines[end].strip().startswith("|"):
                    end += 1
                rows = [[cell.strip() for cell in row.strip().strip("|").split("|")] for row in lines[index:end]]
                columns = len(rows[0])
                if (3 <= len(rows) <= 10 and 2 <= columns <= 4 and
                    all(len(row) == columns for row in rows) and
                    all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
                    head = "".join(f"<th>{inline(cell)}</th>" for cell in rows[0])
                    body = "".join("<tr>" + "".join(f"<td>{inline(cell)}</td>" for cell in row) + "</tr>" for row in rows[2:])
                    blocks.append(f"<table bordered compact><tr>{head}</tr>{body}</table>")
                    index = end
                    continue
                blocks.extend(f"<p>{inline(row.strip())}</p>" for row in lines[index:end])
                index = end
                continue
            expression = re.fullmatch(r"\$\$(.{1,350})\$\$", stripped)
            if expression:
                blocks.append(f"<tg-math-block>{escape(expression[1].strip())}</tg-math-block>")
            elif stripped:
                blocks.append(f"<p>{inline(stripped)}</p>")
        index += 1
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
        text = re.sub(r"\[\[[^]]*$", "", text)
        preview = next(parts(text, RICH_PART_CHARS), "")
        self.send(rich_body(preview))


def send_timed(api, method, fields, question_date, render, *, uploads=None):
    options = {"uploads": uploads} if uploads else {}
    if type(question_date) is not int or question_date <= 0:
        return api.call(method, {**fields, **render("")}, **options)

    def elapsed(sent_at):
        return f"Ответ за {max(0, sent_at - question_date)} с"

    provisional = elapsed(int(time()))
    sent = api.call(method, {**fields, **render(provisional)}, **options)
    if isinstance(sent, dict) and type(sent.get("date")) is int and type(sent.get("message_id")) is int:
        measured = elapsed(sent["date"])
        if measured != provisional:
            try:
                api.call("editMessageText", {**fields, "message_id": sent["message_id"], **render(measured)}, **options)
            except ApiError:
                # The answer is already in the chat. The provisional timing stays visible.
                pass
    return sent


def send_answer(api, chat_id, text, sources, *, question_date=None, username=None, picture=None, preview_link=None):
    references = {}
    labels = []
    footer_links = []
    for index, source in enumerate(sources, 1):
        if isinstance(source, Citation):
            label = f"[{index}] {source.title}"
            url = source.url(username)
            if url:
                references[source.chunk_key] = f'<a href="{escape(url)}">[{index}]</a>'
                footer_links.append(f'<a href="{escape(url)}">{escape(label)}</a>')
                labels.append(f"{label} {url}")
            else:
                references[source.chunk_key] = f"[{index}]"
                footer_links.append(escape(label))
                labels.append(label)
        else:
            labels.append(source)
            footer_links.append(escape(source))
    if preview_link:
        footer_links.append(f'<a href="{escape(preview_link)}">Снимок фрагмента</a>')
        labels.append(f"Снимок фрагмента {preview_link}")

    footer = "Источники · " + " · ".join(labels) if labels else ""
    footer_html = "Источники · " + " · ".join(footer_links) if footer_links else ""
    footer_units = len(footer.encode("utf-16-le")) // 2
    body = list(parts(text, RICH_PART_CHARS)) or [""]
    timing_units = 40 if question_date else 0
    if footer_units + timing_units + len(body[-1].encode("utf-16-le")) // 2 > RICH_PART_CHARS:
        body.append("")

    for index, part in enumerate(body):
        last = index == len(body) - 1
        foot = footer if last else ""
        sent_at = question_date if last else None
        rich = rich_body(part, references)
        media = last and picture
        uploads = {"snapshot": ("fragment.png", "image/png", picture)} if media else None

        def rich_payload(timing):
            caption = " · ".join(filter(None, (footer_html if last else "", escape(timing))))
            html = rich
            if media:
                html += '<figure><img src="tg://photo?id=source"/><figcaption>Снимок фрагмента из базы знаний</figcaption></figure>'
            if caption:
                html += f"<footer>{caption}</footer>"
            message = {"html": html}
            if media:
                message["media"] = [{"id": "source", "media": {"type": "photo", "media": "attach://snapshot"}}]
            return {"rich_message": message}

        try:
            send_timed(api, "sendRichMessage", {"chat_id": chat_id}, sent_at, rich_payload, uploads=uploads)
        except ApiError as exc:
            if exc.code not in (400, 404):
                raise
            if media:
                try:
                    api.call("sendPhoto", {"chat_id": chat_id, "photo": "attach://snapshot",
                                           "caption": "Снимок фрагмента из базы знаний"}, uploads=uploads)
                except ApiError as photo_error:
                    if photo_error.code not in (400, 403, 404):
                        raise
            cleaned = CITATION_MARKER.sub("", part)
            plain = "\n\n".join(filter(None, (cleaned, foot)))
            fallback_parts = list(parts(plain, TEXT_PART_UNITS - timing_units))
            for block in fallback_parts[:-1]:
                api.call("sendMessage", {"chat_id": chat_id, "text": block})
            if fallback_parts or sent_at:
                tail = fallback_parts[-1] if fallback_parts else ""
                send_timed(api, "sendMessage", {"chat_id": chat_id}, sent_at,
                           lambda timing: {"text": "\n\n".join(filter(None, (tail, timing)))})
