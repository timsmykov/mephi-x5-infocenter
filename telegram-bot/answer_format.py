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


CITATION_MARKER = re.compile(r"\[\[[a-z0-9-]+#[0-9]+\]\]")
NUMBERED_CITATION = re.compile(r"(?<![\w\[])\[\d+(?:,\s*\d+)*\](?!\w|\])(?:\(https?://[^\s)]+\))?")
RANGE_UNIT = re.compile(
    r"\s*(?:°|℃|℉|%|‰|₽|(?:руб|кг|мг|км|см|мм|мл|шт|мин|мес)\.?(?![а-яёa-z]))",
    re.IGNORECASE,
)
LIST_ITEM = re.compile(r"^[ \t]*(?:([1-9][0-9]{0,2})[.)]|[-+*])[ \t]+(\S.*)$")
HEADING = re.compile(r"^#{1,6}\s+(.+)$")
INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)|(?P<bold>\*\*[^*\n]+\*\*|__[^_\n]+__)"
    r"|(?P<italic>(?<![\w*])\*[^*\s](?:[^*\n]*?[^*\s])?\*(?![\w*]))|(?:\*\*|__)"
)
TAGS = {"code": "code", "bold": "b", "italic": "i"}


def without_citations(text):
    text = CITATION_MARKER.sub("", text)

    def replace(match):
        value = match.group(0)
        bracket, _, suffix = value.partition("]")
        if not suffix and "," in bracket and RANGE_UNIT.match(text, match.end()):
            return value
        return ""

    return NUMBERED_CITATION.sub(replace, text)


def inline(value, *, rich):
    output = []
    position = 0
    literal = escape if rich else str
    for match in INLINE.finditer(value):
        output.append(literal(value[position:match.start()]))
        if match.lastgroup:
            delimiter = 2 if match.lastgroup == "bold" else 1
            content = literal(match[0][delimiter:-delimiter])
            tag = TAGS[match.lastgroup]
            output.append(f"<{tag}>{content}</{tag}>" if rich else content)
        position = match.end()
    output.append(literal(value[position:]))
    return "".join(output)


def render_body(text, *, rich):
    def formatted(value):
        return inline(value, rich=rich)

    blocks = []
    lines = without_citations(text).splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        index += 1
        if not stripped:
            continue
        item = LIST_ITEM.fullmatch(line)
        if item:
            numbered = item[1] is not None
            first = int(item[1]) if numbered else 1
            items = [item[2].strip()]
            while index < len(lines):
                next_line = lines[index]
                next_item = LIST_ITEM.fullmatch(next_line)
                if next_item:
                    if (next_item[1] is not None) != numbered:
                        break
                    if numbered and int(next_item[1]) <= first + len(items) - 1:
                        break
                    items.append(next_item[2].strip())
                elif next_line.startswith(("  ", "\t")) and next_line.strip():
                    items[-1] += " " + next_line.strip()
                elif next_line.strip():
                    break
                index += 1
            if rich:
                tag = "ol" if numbered else "ul"
                start = f' start="{first}"' if first != 1 else ""
                body = "".join(f"<li><p>{formatted(item)}</p></li>" for item in items)
                blocks.append(f"<{tag}{start}>{body}</{tag}>")
            else:
                blocks.extend(
                    f"{f'{number}.' if numbered else '•'} {formatted(item)}"
                    for number, item in enumerate(items, first)
                )
            continue
        if stripped.startswith("|"):
            table_lines = [stripped]
            while index < len(lines) and lines[index].strip().startswith("|"):
                table_lines.append(lines[index].strip())
                index += 1
            rows = [[cell.strip() for cell in row.strip("|").split("|")] for row in table_lines]
            columns = len(rows[0])
            if (rich and 3 <= len(rows) <= 10 and 2 <= columns <= 4 and
                    all(len(row) == columns for row in rows) and
                    all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])):
                head = "".join(f"<th>{formatted(cell)}</th>" for cell in rows[0])
                body = "".join(
                    "<tr>" + "".join(f"<td>{formatted(cell)}</td>" for cell in row) + "</tr>" for row in rows[2:]
                )
                blocks.append(f"<table bordered compact><tr>{head}</tr>{body}</table>")
            elif rich:
                blocks.extend(f"<p>{formatted(row)}</p>" for row in table_lines)
            else:
                blocks.append("\n".join(formatted(row) for row in table_lines))
            continue
        heading = HEADING.fullmatch(stripped)
        expression = re.fullmatch(r"\$\$(.{1,350})\$\$", stripped)
        if heading:
            content = formatted(heading[1])
            blocks.append(f"<h4>{content}</h4>" if rich else content)
        elif expression:
            content = expression[1].strip()
            blocks.append(f"<tg-math-block>{escape(content)}</tg-math-block>" if rich else content)
        else:
            content = formatted(stripped)
            if content:
                blocks.append(f"<p>{content}</p>" if rich else content)
    return ("" if rich else "\n\n").join(blocks)


def rich_body(text):
    return render_body(text, rich=True)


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

    def thinking(self, status="Ищу ответ в базе знаний"):
        if self.send(f"<tg-thinking>{escape(status)}</tg-thinking>"):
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
        preview = next(parts(without_citations(text), RICH_PART_CHARS), "")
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


def source_footer(sources):
    entries = []
    seen = set()
    for source in sources:
        key = ("citation", source) if isinstance(source, Citation) else ("text", source)
        if key not in seen:
            seen.add(key)
            entries.append(source)
    if not entries:
        return ""
    citation_titles = {}
    for entry in entries:
        if isinstance(entry, Citation):
            citation_titles[entry.title] = citation_titles.get(entry.title, 0) + 1
    fragments = {}
    for entry in entries:
        if isinstance(entry, Citation) and citation_titles[entry.title] > 1:
            fragment = entry.chunk_id if entry.chunk_id is not None else "page"
            fragments[(entry.title, fragment)] = fragments.get((entry.title, fragment), 0) + 1
    labels = []
    number = 0
    for entry in entries:
        if isinstance(entry, Citation):
            number += 1
            label = entry.title
            if citation_titles[entry.title] > 1:
                fragment = entry.chunk_id if entry.chunk_id is not None else "page"
                if fragments[(entry.title, fragment)] > 1:
                    fragment = f"{entry.source_id}/{entry.chunk_key}"
                label += f" (фрагмент {fragment})"
            if len(entries) > 1:
                label = f"{number}. {label}"
            labels.append(label)
        else:
            labels.append(str(entry))
    return "Источники · " + " · ".join(labels)


def send_answer(api, chat_id, text, sources, *, question_date=None, picture=None, reply_markup=None,
                delivery=None):
    footer = source_footer(sources)
    footer_html = escape(footer)
    footer_units = len(footer.encode("utf-16-le")) // 2
    body = list(parts(without_citations(text), RICH_PART_CHARS)) or [""]
    timing_units = 40 if question_date else 0
    if footer_units + timing_units + len(body[-1].encode("utf-16-le")) // 2 > RICH_PART_CHARS:
        body.append("")

    delivered = list(delivery.ids()) if delivery is not None else []

    def remember(message):
        if isinstance(message, dict) and type(message.get("message_id")) is int:
            delivered.append(message["message_id"])
            return message["message_id"]
        return None

    def rejected(exc, known=False):
        if delivery is not None:
            if known:
                delivery.rate_limited(exc.retry_after)
            else:
                delivery.unknown()
        raise exc

    def send_fallback(part, fields, foot, sent_at, media, uploads):
        if media and (delivery is None or not delivery.photo_done):
            if delivery is not None:
                delivery.begin("photo")
            skipped = False
            try:
                message = api.call("sendPhoto", {"chat_id": chat_id, "photo": "attach://snapshot",
                                                "caption": "Снимок фрагмента из базы знаний"},
                                   uploads=uploads)
            except ApiError as photo_error:
                if photo_error.code == 429:
                    rejected(photo_error, known=True)
                if photo_error.code not in (400, 403, 404):
                    rejected(photo_error)
                message = None
                skipped = True
            message_id = remember(message) if not skipped else None
            if delivery is not None:
                if not skipped and message_id is None:
                    delivery.unknown()
                    return False
                delivery.photo_confirmed(message_id)
        cleaned = render_body(part, rich=False)
        plain = "\n\n".join(filter(None, (cleaned, foot)))
        fallback_parts = list(parts(plain, TEXT_PART_UNITS - timing_units))
        blocks = fallback_parts[:-1]
        start = delivery.plain_done if delivery is not None and delivery.route == "fallback" else 0
        for block_index in range(start, len(blocks)):
            if delivery is not None:
                delivery.begin("plain", block_index)
            try:
                message = api.call("sendMessage", {"chat_id": chat_id, "text": blocks[block_index]})
            except ApiError as exc:
                if exc.code == 429:
                    rejected(exc, known=True)
                rejected(exc)
            message_id = remember(message)
            if delivery is not None:
                if message_id is None:
                    delivery.unknown()
                    return False
                delivery.plain_confirmed(message_id, block_index + 1)
        if fallback_parts or sent_at:
            if delivery is not None:
                delivery.begin("plain_tail")
            tail = fallback_parts[-1] if fallback_parts else ""
            try:
                message = send_timed(api, "sendMessage", fields, sent_at,
                                     lambda timing: {"text": "\n\n".join(filter(None, (tail, timing)))})
            except ApiError as exc:
                if exc.code == 429:
                    rejected(exc, known=True)
                rejected(exc)
            message_id = remember(message)
            if delivery is not None:
                if message_id is None:
                    delivery.unknown()
                    return False
                delivery.finish(message_id)
        elif delivery is not None:
            delivery.finish()
        return True

    start_index = len(delivery.parts) if delivery is not None else 0
    for index, part in enumerate(body):
        if delivery is not None and index < start_index:
            continue
        if delivery is not None and delivery.inflight is not None:
            delivery.unknown()
            return delivered
        last = index == len(body) - 1
        foot = footer if last else ""
        sent_at = question_date if last else None
        fields = {"chat_id": chat_id}
        if last and reply_markup:
            fields["reply_markup"] = reply_markup
        rich = rich_body(part)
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

        if delivery is not None and delivery.route == "fallback":
            if not send_fallback(part, fields, foot, sent_at, media, uploads):
                return delivered
            continue

        if delivery is not None:
            delivery.begin("rich")
        try:
            message = send_timed(api, "sendRichMessage", fields, sent_at, rich_payload, uploads=uploads)
        except ApiError as exc:
            if exc.code == 429:
                rejected(exc, known=True)
            if exc.code not in (400, 404):
                rejected(exc)
            if delivery is not None:
                delivery.fallback()
            if not send_fallback(part, fields, foot, sent_at, media, uploads):
                return delivered
            continue
        message_id = remember(message)
        if delivery is not None:
            if message_id is None:
                delivery.unknown()
                return delivered
            delivery.finish(message_id)

    if delivery is not None:
        delivery.done = True
    return delivered
