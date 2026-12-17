import logging
from math import ceil
import re
from sqlite3 import Error as RegistryError, connect
from time import monotonic, time

from attachments import Attachment, AttachmentError, MAX_QUESTION, check_input
from answer_format import AnswerDraft, parts, send_answer, send_timed
from answer_models import ModelRequestError
from chat_queue import MemoryDatabase, open_memory_database
from dialog import DeliveryStore, DialogContext, DialogStore, TranscriptProgress
from knowledge_backend import KnowledgeError, ReaderRegistry
from docs_api import DOCS_URL, LABELS, document_button
from menus import (HOME_ACTIONS, ROLES, START, help_page, message_page, reply_markup, role_menu,
                   role_picker, topic_page)
from source_reference import Citation, REFERENCE, excerpt_preview
from support import Support
from telegram_api import ApiError

LOGGER = logging.getLogger(__name__)
SOURCE_ROLES = ("staff", "management")
FILE_MARKER = "\nВложение пользователя:\n"
TRANSCRIPT_COMMANDS = ("/ocr", "распознай текст", "прочитай текст")
REGISTRY_RETRY_DELAY = 1
REGISTRY_RETRY_LIMIT = 2
DELIVERY_UNAVAILABLE = "Не удалось доставить ответ: доступ к материалам изменился. Задайте вопрос ещё раз."
DELIVERY_INTERRUPTED = ("Отправка ответа прервана: часть сообщения уже отправлена, "
                        "а оставшийся текст устарел. Задайте вопрос ещё раз.")
TRANSCRIPT_INTERRUPTED = "Не удалось подтвердить доставку распознанного текста. Пришлите файл ещё раз."


def encode_visible_sources(sources):
    """Serialize the exact visible sources sequence as JSON-compatible values."""
    encoded = []
    for source in sources:
        if isinstance(source, Citation):
            encoded.append({"source_id": source.source_id, "slug": source.slug,
                            "chunk_id": source.chunk_id, "title": source.title})
        else:
            encoded.append(source)
    return encoded


def decode_visible_sources(values):
    """Restore visible sources, accepting legacy cache rows containing strings."""
    if isinstance(values, str):
        values = (values,)
    sources = []
    for value in values or ():
        if isinstance(value, dict) and {"source_id", "slug", "chunk_id", "title"} <= value.keys():
            sources.append(Citation(value["source_id"], value["slug"],
                                    value["chunk_id"], value["title"]))
        elif isinstance(value, (list, tuple)) and len(value) == 4:
            sources.append(Citation(*value))
        else:
            sources.append(value)
    return tuple(sources)

GUIDE_REQUEST = re.compile(
    r"(?:что (?:это (?:вообще )?за|такое) (?:система|бот|инфоцентр|база знаний)(?: [xх]5(?: мифи)?)?"
    r"(?: и зачем (?:она нужна|он нужен))?(?: (?:и )?как (?:этим|им|ей) пользоваться)?"
    r"|как пользоваться (?:этим ботом|ботом|инфоцентром(?: [xх]5)?)"
    r"|расскажи(?:те)?(?: мне)?(?: пожалуйста)? (?:о себе|"
    r"(?:об инфоцентре|про инфоцентр)(?: [xх]5(?: мифи)?)?"
    r"(?: (?:и )?как (?:им|этим) пользоваться)?)"
    r"|кто ты|что ты умеешь|зачем нужен инфоцентр(?: [xх]5)?"
    r"|система которой я сейчас пользуюсь инфоцентр(?: [xх]5)?)"
)


class Interface:
    def __init__(self, backend=None, preferences_path=":memory:"):
        self.roles = {}
        self.photos = {}
        self.backend = backend
        if isinstance(preferences_path, MemoryDatabase):
            self.preferences = open_memory_database(preferences_path)
        elif preferences_path in (None, "", ":memory:"):
            self.preferences = open_memory_database(MemoryDatabase())
        else:
            self.preferences = connect(preferences_path)
        self.dialog = DialogStore(self.preferences)
        self.deliveries = DeliveryStore(self.preferences)
        self.support = Support(self.preferences, backend.models) if backend else None
        with self.preferences:
            self.preferences.execute("""
                CREATE TABLE IF NOT EXISTS preferences (
                    chat_id INTEGER PRIMARY KEY,
                    streaming INTEGER NOT NULL,
                    sources INTEGER NOT NULL
                )
            """)

    def preferences_for(self, chat_id):
        row = self.preferences.execute(
            "SELECT streaming, sources FROM preferences WHERE chat_id=?", (chat_id,),
        ).fetchone()
        return row or (True, True)

    def reader_role(self, update):
        if self.backend:
            try:
                return self.backend.knowledge.registry.resolve(update)
            except RegistryError:
                LOGGER.warning("Role registry unavailable while rendering Telegram response")
        return "buyer"

    def manager(self, update):
        if self.backend and isinstance(self.backend.knowledge.registry, ReaderRegistry):
            try:
                return self.backend.knowledge.registry.assigned(update) == "management"
            except RegistryError:
                return False
        return False

    def navigation(self, update, text, rows):
        if self.manager(update):
            name = LABELS[self.reader_role(update)]
            rows = [[(f"Сменить роль · {name}", "simulate:menu")], *rows]
        if DOCS_URL and self.backend:
            rows = [*rows, [("База знаний", document_button())]]
        return text, rows

    def simulation(self, update, chat_id, role):
        if not self.manager(update):
            return "Переключать роли может только менеджер.", [[("Назад", "home")]]
        registry = self.backend.knowledge.registry
        previous = registry.resolve(update)
        restored = False
        if role != "menu":
            if not registry.switch(update, role):
                return "Роль недоступна.", [[("Назад", "home")]]
            sender = registry.sender(update)
            self.roles.pop(chat_id, None)
            self.dialog.clear_pending((chat_id, sender))
            self.photos = {k: v for k, v in self.photos.items() if k[:2] != (chat_id, sender)}
            restored = role == "management" and previous != "management"
        active = registry.resolve(update)
        rows = [[(("✓ " if key == active else "") + label, "simulate:" + key)] for key, label in LABELS.items()]
        if active != "management":
            rows.append([("Вернуться к роли менеджера", "simulate:management")])
        rows.append([("В меню", "home")])
        lines = []
        if restored:
            lines.append("Роль менеджера восстановлена.")
        lines.append(f"Сейчас вы задаёте вопросы как {LABELS[active].lower()}.")
        lines.append("Роль меняет доступ к документам и ответам.")
        if active == "management":
            lines.append("Деморежим выключен. /role открывает список ролей, чтобы включить его снова.")
        else:
            lines.append("Деморежим включён. /role открывает список ролей для переключения; "
                         "вернуться к менеджеру можно кнопкой «Вернуться к роли менеджера» или ролью «Менеджер».")
        lines.append("Выбор примеров в разделе «Примеры» меняет только примеры вопросов "
                     "и не меняет роль и доступ к документам.")
        return "\n".join(lines), rows

    def settings_page(self, chat_id, role):
        streaming, sources = self.preferences_for(chat_id)
        rows = [[("Показ по мере набора: " + ("вкл" if streaming else "выкл"), "settings:streaming")]]
        if role in SOURCE_ROLES:
            rows.append([("Подпись с источниками: " + ("вкл" if sources else "выкл"), "settings:sources")])
        rows.append([("Назад", "home")])
        return "Настройки ответа", rows

    def callback_page(self, data, chat_id, *, role="buyer"):
        key = self.roles.get(chat_id)
        if data in ("home", "new_question"):
            return START, HOME_ACTIONS
        if data == "examples":
            return message_page("/examples", key)
        if data == "settings":
            return self.settings_page(chat_id, role)
        if data in ("settings:streaming", "settings:sources"):
            streaming, sources = self.preferences_for(chat_id)
            if data == "settings:streaming":
                streaming = not streaming
            elif role in SOURCE_ROLES:
                sources = not sources
            else:
                return self.settings_page(chat_id, role)
            with self.preferences:
                self.preferences.execute("""
                    INSERT INTO preferences VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET streaming=excluded.streaming, sources=excluded.sources
                """, (chat_id, streaming, sources))
            return self.settings_page(chat_id, role)
        if data == "roles":
            self.roles.pop(chat_id, None)
            return role_picker()
        if data == "help":
            return help_page()
        parts = data.split(":")
        if len(parts) == 2 and parts[0] == "role" and parts[1] in ROLES:
            self.roles[chat_id] = parts[1]
            return role_menu(parts[1])
        if len(parts) == 3 and parts[0] == "topic" and parts[1] == key:
            for topic in ROLES[key].topics:
                if topic.key == parts[2]:
                    return topic_page(key, topic)
        # Buttons in an old message can refer to an earlier choice.
        return role_menu(key) if key else role_picker()

    def open_reference(self, api, update, chat_id, date, payload):
        match = REFERENCE.fullmatch(payload)
        if not match or len(payload) > 64:
            return False
        mode, source_id, slug, chunk_id = match.groups()
        try:
            page = self.backend.knowledge.open_chunk(update, source_id, slug, int(chunk_id))
        except (KnowledgeError, RegistryError):
            page = None
        if not page:
            send_answer(api, chat_id, "Фрагмент недоступен. Возможно, изменились права или редакция документа.",
                        [], question_date=date)
            return True
        can_show_sources = self.reader_role(update) in SOURCE_ROLES
        title = (page.get("title") or slug) if can_show_sources else "Фрагмент документа"
        body = page["window"]["text"]
        ref = Citation(source_id, slug, int(chunk_id), title)
        if mode == "snap":
            sources = [ref] if can_show_sources and self.preferences_for(chat_id)[1] else []
            send_answer(api, chat_id, title, sources, question_date=date, picture=excerpt_preview(title, body))
        else:
            send_answer(api, chat_id, title + "\n\n" + body, [], question_date=date)
        return True

    def picture_for(self, update, question, sources, *, disclose_source, strict_registry=False):
        if not re.search(r"\b(?:скриншот\w*|снимок\s+(?:документ\w*|фрагмент\w*))", question, re.I):
            return None
        for ref in sources:
            if isinstance(ref, Citation):
                try:
                    page = self.backend.knowledge.open_chunk(update, ref.source_id, ref.slug, ref.chunk_id)
                except RegistryError:
                    if strict_registry:
                        raise
                    continue
                except KnowledgeError:
                    continue
                if page:
                    title = ref.title if disclose_source else "Фрагмент документа"
                    return excerpt_preview(title, page["window"]["text"])
        return None

    def offer_vision(self, api, message, attachment, notice):
        chat_id = message["chat"]["id"]
        sender = message["from"]["id"]
        message_id = message["message_id"]
        self.photos = {key: pair for key, pair in self.photos.items() if pair[0] > monotonic()}
        self.photos[chat_id, sender, message_id] = (monotonic() + 600, attachment)
        if len(self.photos) > 128:
            del self.photos[next(iter(self.photos))]
        return api.call("sendMessage", {
            "chat_id": chat_id,
            "link_preview_options": {"is_disabled": True},
            "text": notice + "\n\nДля анализа предметов на фото можно отправить снимок в OpenAI. "
                    "Используйте только учебные фото без людей, личных данных и реквизитов.",
            "reply_markup": reply_markup([[("Отправить фото в OpenAI", f"vision:{message_id}")]]),
        })

    def analyze_photo(self, api, update, chat_id, original_id):
        callback = update["callback_query"]
        sender = callback["from"]["id"]
        saved = self.photos.pop((chat_id, sender, original_id), None)
        if not saved or saved[0] <= monotonic():
            api.call("sendMessage", {"chat_id": chat_id, "text": "Пришлите фото ещё раз для нового анализа."})
            return
        attachment = saved[1]
        # Use the button's message as a new turn, distinct from the original OCR result.
        message = {"chat": callback["message"]["chat"], "from": callback["from"],
                   "message_id": callback["message"]["message_id"]}
        self.answer_question(api, update, message, "", vision=attachment)

    def prepare_attachment(self, api, message, role, context, vision):
        attachment = vision or Attachment.select(message)
        check_input(attachment.caption)
        chat_id = message["chat"]["id"]
        sender_id = message.get("from", {}).get("id")
        message_id = message.get("message_id")
        key = (chat_id, sender_id)
        track = type(sender_id) is int and type(message_id) is int
        transcript = not vision and attachment.caption.casefold() in TRANSCRIPT_COMMANDS
        if transcript and track:
            progress = self.dialog.transcript(key, message_id)
            if progress is not None:
                remaining = progress.retry_at - time()
                if remaining > 0:
                    raise ApiError("sendMessage", 429, max(1, ceil(remaining)))
                if progress.expired:
                    self._abort_transcript(api, chat_id, key, message_id, progress)
                    return None
                self.send_transcript(api, chat_id, key, message_id, progress=progress)
                return None
        if vision:
            content = self.backend.models.describe_photo(attachment.read(api, vision=True))
            if not content:
                raise AttachmentError("Не удалось определить, что на фото. Опишите ситуацию текстом.")
            photo = False
        else:
            details = attachment.read(api)
            if details.get("skipped"):
                pages = ", ".join(map(str, details["skipped"]))
                raise AttachmentError(f"Не удалось прочитать страницы PDF ({pages}). "
                                      "Пришлите нужную страницу отдельно или скопируйте её текст.")
            content = details["text"]
            photo = details.get("photo")
        check_input(content)
        if photo and attachment.caption.split(maxsplit=1)[:1] == ["/vision"]:
            question = attachment.caption.removeprefix("/vision").strip()
            self.offer_vision(api, message, Attachment(attachment.file_id, question),
                              "Чтобы разобрать само изображение, подтвердите отправку снимка.")
            return None
        if not content:
            self.offer_vision(api, message, attachment,
                              "Не удалось уверенно прочитать текст. Пришлите более чёткий снимок.")
            return None
        if transcript:
            self.send_transcript(api, chat_id, key if track else None, message_id if track else None,
                                 content=content)
            return None
        if not attachment.caption and "?" not in content and not context:
            notice = ("На фото вижу" if vision else "Распознал текст") + ":\n" + content[:600]
            if len(content) > 600:
                notice += "…"
            notice += "\n\nЧто нужно узнать? Напишите вопрос следующим сообщением."
            if photo:
                sent = self.offer_vision(api, message, attachment, notice)
            else:
                sent = api.call("sendMessage", {"chat_id": chat_id, "text": notice,
                                               "link_preview_options": {"is_disabled": True}})
            self.dialog.record(key, message_id, [sent["message_id"]],
                               DialogContext(role, (FILE_MARKER + content,), "", (), (), True), pending=True)
            return None
        if len(attachment.caption) + len(content) > MAX_QUESTION:
            raise AttachmentError("Сократите вопрос и текст вложения до 5 000 знаков.")
        prefix = "На фото вижу: " + content + "\n\n" if vision else "По тексту вложения\n\n"
        return attachment.caption + FILE_MARKER + content, prefix

    def cached_delivery_status(self, update, state):
        """Return allowed, denied, or unavailable after rechecking access."""
        if not self.backend:
            return "denied"
        for attempt in range(2):
            try:
                role = self.backend.knowledge.registry.resolve(update)
                if role != state.role:
                    return "denied"
                for ref in state.payload.get("access_sources", []):
                    page = self.backend.knowledge.open_chunk(update, ref[0], ref[1], ref[2])
                    if not page:
                        return "denied"
                return "allowed"
            except RegistryError:
                if attempt:
                    LOGGER.warning("Role registry unavailable while verifying cached delivery")
                    return "unavailable"
            except KnowledgeError:
                return "denied"
        return "unavailable"

    def cached_delivery_allowed(self, update, state):
        return self.cached_delivery_status(update, state) == "allowed"

    def registry_unavailable(self, api, state):
        """Retry a temporary registry outage a bounded number of times, then stop."""
        if state.note_registry_failure() <= REGISTRY_RETRY_LIMIT:
            raise ApiError("sendRichMessage", 429, REGISTRY_RETRY_DELAY)
        notice = DELIVERY_INTERRUPTED if state.ids() else DELIVERY_UNAVAILABLE
        api.call("sendMessage", {
            "chat_id": state.key[0],
            "text": notice,
            "link_preview_options": {"is_disabled": True},
        })
        self.dialog.record(state.key[:2], state.key[2], state.ids(),
                           DialogContext(state.role, (), "", (), ()), pending=False)
        state.unknown()

    def reject_cached_delivery(self, api, state):
        api.call("sendMessage", {
            "chat_id": state.key[0],
            "text": DELIVERY_UNAVAILABLE,
            "link_preview_options": {"is_disabled": True},
        })
        state.unknown()

    def notify_interrupted(self, api, state):
        api.call("sendMessage", {
            "chat_id": state.key[0],
            "text": DELIVERY_INTERRUPTED,
            "link_preview_options": {"is_disabled": True},
        })
        self.dialog.record(state.key[:2], state.key[2], state.ids(),
                           DialogContext(state.role, (), "", (), ()), pending=False)
        state.delete()

    def finish_delivery(self, state):
        data = state.payload["dialog"]
        sent = state.ids()
        if sent:
            context = DialogContext(
                data["role"], tuple(data["questions"]), data["answer"], tuple(data["choices"]),
                tuple(Citation(*ref) for ref in data["sources"]),
            )
            self.dialog.record(state.key[:2], state.key[2], sent, context, pending=data["pending"])
        state.delete()

    def answer_question(self, api, update, message, text, *, vision=None):
        chat_id = message["chat"]["id"]
        sender_id = message.get("from", {}).get("id")
        message_id = message.get("message_id")
        key = (chat_id, sender_id)
        can_record = type(sender_id) is int and type(message_id) is int
        if can_record and not vision:
            if self.dialog.already_answered(key, message_id):
                return
            state = self.deliveries.load(key, message_id)
            if state is not None:
                if state.status == "expired":
                    self.notify_interrupted(api, state)
                    return
                if state.interrupted() or state.status == "unknown":
                    return
                now = time()
                if state.retry_at > now:
                    raise ApiError("sendRichMessage", 429, max(1, ceil(state.retry_at - now)))
                verification = self.cached_delivery_status(update, state)
                if verification == "unavailable":
                    self.registry_unavailable(api, state)
                    return
                if verification != "allowed":
                    self.reject_cached_delivery(api, state)
                    return
                spec = state.payload.get("picture")
                picture = None
                if spec is not None:
                    refs = tuple(Citation(*ref) for ref in spec["sources"])
                    try:
                        picture = self.picture_for(update, spec["question"], refs,
                                                   disclose_source=spec["disclose_source"],
                                                   strict_registry=True)
                    except RegistryError:
                        self.registry_unavailable(api, state)
                        return
                    if picture is None:
                        self.reject_cached_delivery(api, state)
                        return
                send_answer(api, chat_id, state.payload["text"],
                            decode_visible_sources(state.payload.get("sources")),
                            question_date=state.payload.get("question_date"),
                            picture=picture, reply_markup=state.payload.get("reply_markup"),
                            delivery=state)
                if state.done:
                    self.finish_delivery(state)
                return

        reply_id = message.get("reply_to_message", {}).get("message_id")
        context = self.dialog.context(key, reply_id) if can_record else None
        has_file = "photo" in message or "document" in message or vision is not None
        if has_file and reply_id is None:
            context = None
        streaming, show_sources = self.preferences_for(chat_id)
        draft = AnswerDraft(api, chat_id, message_id or update.get("update_id") or 1)
        options = {}
        prefix = ""
        try:
            check_input(text)
            if streaming:
                draft.thinking("Читаю вложение" if has_file else "Ищу ответ в базе знаний")
                if draft.available:
                    options["on_preview"] = draft.preview
            role = self.backend.knowledge.registry.resolve(update)
            if context and context.role == role:
                options["context"] = context
            else:
                context = None
            if has_file:
                prepared = self.prepare_attachment(api, message, role, context, vision)
                if prepared is None:
                    return
                text, prefix = prepared
            result = self.backend.answer(update, text, **options)
        except AttachmentError as error:
            api.call("sendMessage", {"chat_id": chat_id, "text": str(error)})
            return
        except (KnowledgeError, ModelRequestError, RegistryError) as error:
            LOGGER.warning("Question backend unavailable (%s)", type(error).__name__)
            result = None
        finally:
            draft.stop()

        date = message.get("date")
        if result is None:
            send_answer(api, chat_id, "Не удалось получить ответ. Попробуйте позже.", [], question_date=date)
            return
        answer = prefix + result.text
        if result.choices:
            choices = "\n".join(f"{number}. {choice}" for number, choice in enumerate(result.choices, 1))
            answer += f"\n\n{choices}\n\nОтветьте номером или напишите свой вариант."
        disclose_source = role in SOURCE_ROLES
        picture = self.picture_for(update, text.partition(FILE_MARKER)[0], result.sources, disclose_source=disclose_source)
        visible_sources = tuple(result.sources) if disclose_source and show_sources else ()
        questions = context.questions if context else ()
        entry = text if result.context_input is None else result.context_input
        if entry:
            questions = (*questions, entry)
        questions = (questions[0], *questions[1:][-3:])
        markup = None
        transient = has_file or bool(context and context.transient)
        if can_record and self.support and result.kind == "no_evidence":
            ticket_questions = [q.partition(FILE_MARKER)[0] for q in questions]
            ticket_id = self.support.offer(key, message_id, role, [q for q in ticket_questions if q] or
                                           ["Пользователь просит уточнить вопрос по вложению."])
            markup = reply_markup([[("Обратиться в поддержку", f"support:{ticket_id}")]])
        if DOCS_URL and result.kind == "answer" and show_sources:
            refs = list(dict.fromkeys(r for r in result.sources if isinstance(r, Citation)))
            if refs:
                markup = reply_markup([[(f"Открыть источник {i}" if len(refs) > 1 else "Открыть источник",
                                         document_button(ref))] for i, ref in enumerate(refs, 1)])
        if self.manager(update) and role != "management":
            answer = f"Режим проверки · {LABELS[role]}\n\n" + answer
            markup = markup or {"inline_keyboard": []}
            markup["inline_keyboard"].append([{"text": "Сменить роль", "callback_data": "simulate:menu"}])
        state = None
        if can_record and not transient:
            refs = [(r.source_id, r.slug, r.chunk_id, r.title)
                    for r in result.sources if isinstance(r, Citation)]
            context_refs = [(r.source_id, r.slug, r.chunk_id, r.title)
                            for r in (context.sources if context else ()) if isinstance(r, Citation)]
            access_refs = list(dict.fromkeys((*refs, *context_refs)))
            payload = {
                "text": answer,
                "sources": encode_visible_sources(visible_sources),
                "question_date": date if type(date) is int else None,
                "reply_markup": markup,
                "picture": ({"question": text.partition(FILE_MARKER)[0],
                             "sources": refs, "disclose_source": disclose_source}
                            if picture is not None else None),
                "access_sources": access_refs,
                "dialog": {"role": role, "questions": list(questions), "answer": result.text[:3000],
                           "choices": list(result.choices), "sources": refs,
                           "pending": result.kind == "clarify"},
            }
            state = self.deliveries.prepare(key, message_id, role, payload)
        sent = send_answer(api, chat_id, answer, visible_sources,
                           question_date=date, picture=picture, reply_markup=markup, delivery=state)
        if state is not None:
            if state.done:
                self.finish_delivery(state)
            return
        if can_record and sent:
            self.dialog.record(
                key, message_id, sent,
                DialogContext(role, questions, result.text[:3000], result.choices, result.sources, transient),
                pending=result.kind == "clarify",
            )

    def _abort_transcript(self, api, chat_id, key, message_id, progress):
        api.call("sendMessage", {
            "chat_id": chat_id,
            "text": TRANSCRIPT_INTERRUPTED,
            "link_preview_options": {"is_disabled": True},
        })
        self.dialog.mark_transient(key, message_id, progress.message_ids)

    def send_transcript(self, api, chat_id, key=None, message_id=None, *, content=None, progress=None):
        if key is None or message_id is None:
            for part in parts(content or "", 4000):
                api.call("sendMessage", {"chat_id": chat_id, "text": part,
                                         "link_preview_options": {"is_disabled": True}})
            return
        if progress is None:
            progress = TranscriptProgress(parts=tuple(parts(content or "", 4000)))
            self.dialog.save_transcript(key, message_id, progress)
        if progress.expired:
            remaining = progress.retry_at - time()
            if remaining > 0:
                raise ApiError("sendMessage", 429, max(1, ceil(remaining)))
            self._abort_transcript(api, chat_id, key, message_id, progress)
            return
        if progress.inflight is not None:
            self._abort_transcript(api, chat_id, key, message_id, progress)
            return
        remaining = progress.retry_at - time()
        if remaining > 0:
            raise ApiError("sendMessage", 429, max(1, ceil(remaining)))
        while progress.confirmed < len(progress.parts):
            index = progress.confirmed
            progress.inflight = index
            self.dialog.save_transcript(key, message_id, progress)
            try:
                message = api.call("sendMessage", {
                    "chat_id": chat_id, "text": progress.parts[index],
                    "link_preview_options": {"is_disabled": True},
                })
            except ApiError as exc:
                if exc.code == 429:
                    progress.inflight = None
                    progress.retry_at = time() + max(0, exc.retry_after or 0)
                    self.dialog.save_transcript(key, message_id, progress)
                raise
            message_ids = progress.message_ids
            sent_id = message.get("message_id") if isinstance(message, dict) else None
            if type(sent_id) is int:
                message_ids = (*message_ids, sent_id)
            progress.message_ids = message_ids
            progress.confirmed = index + 1
            progress.inflight = None
            progress.retry_at = 0.0
            self.dialog.save_transcript(key, message_id, progress)
        self.dialog.mark_transient(key, message_id, progress.message_ids)

    def handle(self, api, username, update):
        callback = update.get("callback_query", {})
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return

        chat_id = chat["id"]
        if callback:
            api.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            data = callback.get("data", "")
            if data in ("home", "new_question"):
                sender_id = callback.get("from", {}).get("id")
                if type(sender_id) is int:
                    self.dialog.clear_pending((chat_id, sender_id))
                self.roles.pop(chat_id, None)
            if self.backend and (photo := re.fullmatch(r"vision:(\d{1,15})", data)):
                self.analyze_photo(api, update, chat_id, int(photo[1]))
                return
            if self.support and (ticket := re.fullmatch(r"support:([1-9][0-9]{0,17})", data)):
                sender_id = callback.get("from", {}).get("id")
                if type(sender_id) is int:
                    notice = self.support.submit((chat_id, sender_id), int(ticket[1]), self.reader_role(update))
                    api.call("sendMessage", {"chat_id": chat_id, "text": notice})
                return
            role = self.reader_role(update) if data.startswith("settings") else "buyer"
            if data.startswith("simulate:"):
                text, rows = self.simulation(update, chat_id, data[9:])
            else:
                text, rows = self.callback_page(data, chat_id, role=role)
                if data in ("home", "new_question") or data.startswith("settings"):
                    text, rows = self.navigation(update, text, rows)
            if text == message.get("text") and reply_markup(rows) == message.get("reply_markup"):
                return
            api.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message["message_id"],
                    "text": text,
                    "reply_markup": reply_markup(rows),
                },
            )
            return

        if "photo" in message or "document" in message:
            if self.backend:
                self.answer_question(api, update, message, "")
            else:
                api.call("sendMessage", {"chat_id": chat_id, "text": "В этом режиме доступны только примеры."})
            return
        text = message.get("text", "").strip()
        if text.startswith("/"):
            command, _, payload = text.partition(" ")
            command = command.casefold()
            text, _, recipient = command.partition("@")
            if recipient and recipient != username:
                return
            if text == "/start":
                if self.backend and self.open_reference(api, update, chat_id, message.get("date"), payload.strip()):
                    return
                self.roles.pop(chat_id, None)
                sender = message.get("from", {}).get("id")
                if type(sender) is int:
                    self.dialog.clear_pending((chat_id, sender))
        elif text:
            normalized = " ".join(re.findall(r"[а-яёa-z0-9]+", text.casefold()))
            if GUIDE_REQUEST.fullmatch(normalized):
                sender = message.get("from", {}).get("id")
                if type(sender) is int:
                    self.dialog.clear_pending((chat_id, sender))
                text = "/about"
            elif self.backend:
                self.answer_question(api, update, message, text)
                return
        if text == "/role":
            answer, rows = self.simulation(update, chat_id, "menu")
        elif text == "/settings":
            answer, rows = self.settings_page(chat_id, self.reader_role(update))
        else:
            answer, rows = message_page(text, self.roles.get(chat_id))
        if text in ("/start", "/settings"):
            answer, rows = self.navigation(update, answer, rows)
        send_timed(api, "sendMessage", {"chat_id": chat_id, "reply_markup": reply_markup(rows)}, message.get("date"),
                   lambda timing: {"text": answer + (f"\n\n{timing}" if timing else "")})
