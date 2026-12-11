import logging
import re
from sqlite3 import Error as RegistryError, connect

from answer_format import AnswerDraft, send_answer, send_timed
from answer_models import ModelRequestError
from dialog import DialogContext, DialogStore
from knowledge_backend import KnowledgeError
from menus import (HOME_ACTIONS, ROLES, START, help_page, message_page, reply_markup, role_menu,
                   role_picker, topic_page)
from source_reference import Citation, REFERENCE, excerpt_preview

LOGGER = logging.getLogger(__name__)

class Interface:
    def __init__(self, backend=None, preferences_path=":memory:"):
        self.roles = {}
        self.backend = backend
        self.preferences = connect(preferences_path)
        self.dialog = DialogStore(self.preferences)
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

    def settings_page(self, chat_id):
        streaming, sources = self.preferences_for(chat_id)
        return "Настройки ответа", [
            [("Показ по мере набора: " + ("вкл" if streaming else "выкл"), "settings:streaming")],
            [("Подпись с источниками: " + ("вкл" if sources else "выкл"), "settings:sources")],
            [("Назад", "home")],
        ]

    def callback_page(self, data, chat_id):
        key = self.roles.get(chat_id)
        if data == "home":
            return START, HOME_ACTIONS
        if data == "examples":
            return message_page("/examples", key)
        if data == "settings":
            return self.settings_page(chat_id)
        if data in ("settings:streaming", "settings:sources"):
            streaming, sources = self.preferences_for(chat_id)
            if data == "settings:streaming":
                streaming = not streaming
            else:
                sources = not sources
            with self.preferences:
                self.preferences.execute("""
                    INSERT INTO preferences VALUES (?, ?, ?)
                    ON CONFLICT(chat_id) DO UPDATE SET streaming=excluded.streaming, sources=excluded.sources
                """, (chat_id, streaming, sources))
            return self.settings_page(chat_id)
        if data == "roles":
            self.roles.pop(chat_id, None)
            return role_picker()
        if data == "help":
            return help_page(key)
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
        title = page.get("title") or slug
        body = page["window"]["text"]
        ref = Citation(source_id, slug, int(chunk_id), title)
        if mode == "snap":
            send_answer(api, chat_id, title, [ref], question_date=date, picture=excerpt_preview(title, body))
        else:
            send_answer(api, chat_id, title + "\n\n" + body, [], question_date=date)
        return True

    def picture_for(self, update, question, sources):
        if not re.search(r"\b(?:скриншот\w*|снимок\s+(?:документ\w*|фрагмент\w*))", question, re.I):
            return None
        for ref in sources:
            if isinstance(ref, Citation):
                try:
                    page = self.backend.knowledge.open_chunk(update, ref.source_id, ref.slug, ref.chunk_id)
                except (KnowledgeError, RegistryError):
                    continue
                if page:
                    return excerpt_preview(ref.title, page["window"]["text"])
        return None

    def answer_question(self, api, update, message, text):
        chat_id = message["chat"]["id"]
        sender_id = message.get("from", {}).get("id")
        message_id = message.get("message_id")
        key = (chat_id, sender_id)
        can_record = type(sender_id) is int and type(message_id) is int
        if can_record and self.dialog.already_answered(key, message_id):
            return

        reply_id = message.get("reply_to_message", {}).get("message_id")
        context = self.dialog.context(key, reply_id) if can_record else None
        streaming, show_sources = self.preferences_for(chat_id)
        draft = AnswerDraft(api, chat_id, message_id or update.get("update_id") or 1)
        options = {}
        if streaming:
            draft.thinking()
            if draft.available:
                options["on_preview"] = draft.preview
        try:
            role = self.backend.knowledge.registry.resolve(update) if can_record else None
            if context and context.role == role:
                options["context"] = context
            else:
                context = None
            result = self.backend.answer(update, text, **options)
        except (KnowledgeError, ModelRequestError, RegistryError) as error:
            LOGGER.warning("Question backend unavailable (%s)", type(error).__name__)
            result = None
        finally:
            draft.stop()

        date = message.get("date")
        if result is None:
            send_answer(api, chat_id, "Не удалось получить ответ. Попробуйте позже.", [], question_date=date)
            return
        answer = result.text
        if result.choices:
            choices = "\n".join(f"{number}. {choice}" for number, choice in enumerate(result.choices, 1))
            answer += f"\n\n{choices}\n\nОтветьте номером или напишите свой вариант."
        picture = self.picture_for(update, text, result.sources)
        sent = send_answer(api, chat_id, answer, result.sources if show_sources else [],
                           question_date=date, picture=picture)
        if can_record and sent:
            questions = context.questions if context else ()
            entry = text if result.context_input is None else result.context_input
            if entry:
                questions = (*questions, entry)
            questions = (questions[0], *questions[1:][-3:])
            self.dialog.record(
                key, message_id, sent,
                DialogContext(role, questions, result.text[:3000], result.choices, result.sources),
                pending=result.kind == "clarify",
            )

    def handle(self, api, username, update):
        callback = update.get("callback_query", {})
        message = callback.get("message", {}) if callback else update.get("message", {})
        chat = message.get("chat", {})
        if chat.get("type") != "private":
            return

        chat_id = chat["id"]
        if callback:
            api.call("answerCallbackQuery", {"callback_query_id": callback["id"]})
            text, rows = self.callback_page(callback.get("data", ""), chat_id)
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
        elif text and self.backend:
            self.answer_question(api, update, message, text)
            return
        answer, rows = self.settings_page(chat_id) if text == "/settings" else message_page(text, self.roles.get(chat_id))
        send_timed(api, "sendMessage", {"chat_id": chat_id, "reply_markup": reply_markup(rows)}, message.get("date"),
                   lambda timing: {"text": answer + (f"\n\n{timing}" if timing else "")})
