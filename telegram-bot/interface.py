import logging
import re
from dataclasses import dataclass
from sqlite3 import Error as RegistryError, connect

from answer_format import AnswerDraft, send_answer, send_timed
from answer_models import ModelRequestError
from knowledge_backend import KnowledgeError
from source_reference import Citation, REFERENCE, excerpt_preview

LOGGER = logging.getLogger(__name__)

DEMO = "Это учебный прототип. Выбор сценария меняет меню. Доступ к документам определяется по вашему Telegram ID."
START = "Инфоцентр X5 × МИФИ\n\nНапишите вопрос о документах или рабочих процедурах."
HOME_ACTIONS = [[("Примеры", "examples"), ("Настройки", "settings")]]
ABOUT = (
    "Инфоцентр — учебный проект X5 × МИФИ. "
    "Инфоцентр ищет ответы в доступных вам документах учебной базы.\n\n"
    + DEMO
)


@dataclass(frozen=True)
class Topic:
    key: str
    label: str
    questions: tuple[str, str]
    tip: str


@dataclass(frozen=True)
class Role:
    label: str
    introduction: str
    question_tip: str
    topics: tuple[Topic, ...]


ROLES = {
    "buyer": Role(
        "Покупатель",
        "Здесь можно посмотреть, как задавать вопросы о покупках, чеках и возвратах.",
        "Для вопроса о покупке полезно указать, что произошло и когда.",
        (
            Topic(
                "return", "Возврат и обмен",
                ("Что делать, если дома заметил, что товар испорчен?",
                 "Как сформулировать вопрос о возврате, если бумажный чек потерялся?"),
                "Уточните тип товара, дату покупки и наличие электронного или бумажного чека.",
            ),
            Topic(
                "check", "Чек и оплата",
                ("Как найти электронный чек?",
                 "Куда обратиться, если по карте вижу два списания за одну покупку?"),
                "Укажите, оплачивали ли вы картой или наличными. Номер карты для примера не нужен.",
            ),
            Topic(
                "price", "Цена и скидка",
                ("Почему цена в чеке отличается от цены на полке?",
                 "Как уточнить причину, если скидка по акции не отразилась в чеке?"),
                "Укажите, где видели цену, и опишите условие акции, если оно известно.",
            ),
        ),
    ),
    "cashier": Role(
        "Кассир",
        "Здесь собраны примеры рабочих вопросов про оплату, возвраты и сбои на кассе.",
        "Для вопроса по кассе полезно указать операцию и этап, на котором возникла проблема.",
        (
            Topic(
                "payment", "Оплата и чек",
                ("Какая инструкция нужна, если покупатель хочет сменить способ оплаты?",
                 "Где искать порядок действий, если чек не напечатался после оплаты?"),
                "Уточните, успела ли пройти оплата и что показала касса.",
            ),
            Topic(
                "return", "Возврат товара",
                ("Где искать порядок действий для возврата после оплаты картой?",
                 "Где проверить, какие данные нужны при возврате без бумажного чека?"),
                "Уточните исходный способ оплаты и есть ли подтверждение покупки.",
            ),
            Topic(
                "incident", "Сбой на кассе",
                ("Терминал завис во время оплаты. Как найти инструкцию для этой ситуации?",
                 "Где искать порядок эскалации, если касса перестала открывать смену?"),
                "Опишите симптомы и укажите, успела ли начаться операция.",
            ),
        ),
    ),
    "director": Role(
        "Директор магазина",
        "Здесь можно посмотреть сценарии по работе магазина, инцидентам и подготовке смен.",
        "Для управленческого вопроса полезно указать процесс и что требуется найти.",
        (
            Topic(
                "operations", "Работа магазина",
                ("Где найти актуальный чек-лист открытия магазина?",
                 "Как найти порядок действий при расхождении в учёте при приёмке?"),
                "Укажите процесс и нужный этап, например начало смены или приёмка поставки.",
            ),
            Topic(
                "incident", "Инциденты и эскалация",
                ("Где искать матрицу эскалации при массовом сбое касс?",
                 "Как найти форму для фиксации нештатной ситуации в торговом зале?"),
                "Опишите тип события и охват: одна касса, несколько касс или весь магазин.",
            ),
            Topic(
                "team", "Смена и обучение",
                ("Где искать чек-лист подготовки нового кассира к первой смене?",
                 "Какие материалы нужны для передачи смены новому ответственному?"),
                "Укажите должность и этап обучения или передачи смены.",
            ),
        ),
    ),
}

CHANGE_ROLE = ("Сменить роль", "roles")


def role_picker(text=START):
    return text, [[(role.label, f"role:{key}")] for key, role in ROLES.items()]


def role_menu(key, examples=False):
    role = ROLES[key]
    intro = (
        "Выберите тему, чтобы посмотреть примеры вопросов." if examples else role.introduction
    )
    text = f"{role.label}\n\n{intro}\n\n{DEMO}"
    rows = [[(topic.label, f"topic:{key}:{topic.key}")] for topic in role.topics]
    return text, rows + [[("Помощь", "help"), CHANGE_ROLE]]


def topic_page(key, topic):
    questions = "\n".join(f"• {question}" for question in topic.questions)
    text = (
        f"{ROLES[key].label} · {topic.label}\n\n"
        f"Примеры вопросов\n{questions}\n\n{topic.tip}\n\n{DEMO}"
    )
    return text, [[("К меню роли", f"role:{key}"), CHANGE_ROLE]]


def help_page(key):
    return (
        "Напишите вопрос обычным сообщением. Для точного ответа укажите процесс, магазин или РЦ, если это важно.\n\n"
        "В «Примерах» можно посмотреть, о чём спросить. В «Настройках» можно управлять показом ответа и источников.",
        HOME_ACTIONS,
    )


def reply_markup(rows):
    return {
        "inline_keyboard": [
            [{"text": title, "callback_data": data} for title, data in row] for row in rows
        ]
    }


def message_page(text, key):
    if text == "/start":
        return START, HOME_ACTIONS
    if text == "/help":
        return help_page(key)
    if text == "/about":
        if key:
            return ABOUT, [[("К меню роли", f"role:{key}"), CHANGE_ROLE]]
        return role_picker(ABOUT)
    if text == "/examples":
        if key:
            return role_menu(key, examples=True)
        return role_picker("Выберите роль, чтобы посмотреть примеры вопросов.\n\n" + DEMO)
    if key:
        role = ROLES[key]
        return (
            f"{DEMO}\n\n{role.question_tip}",
            [[("Посмотреть примеры", f"role:{key}"), CHANGE_ROLE]],
        )
    return role_picker(f"{DEMO}\n\nВыберите роль, чтобы посмотреть примеры вопросов.")


class Interface:
    def __init__(self, backend=None, preferences_path=":memory:"):
        self.roles = {}
        self.backend = backend
        self.preferences = connect(preferences_path)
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

    def open_reference(self, api, username, update, chat_id, date, payload):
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
            send_answer(api, chat_id, title, [ref], question_date=date, username=username,
                        picture=excerpt_preview(title, body))
        else:
            send_answer(api, chat_id, title + "\n\n" + body, [], question_date=date, username=username,
                        preview_link=ref.url(username, snapshot=True))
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
                if self.backend and self.open_reference(api, username, update, chat_id, message.get("date"), payload.strip()):
                    return
                self.roles.pop(chat_id, None)
        elif text and self.backend:
            streaming, show_sources = self.preferences_for(chat_id)
            draft = AnswerDraft(api, chat_id, message.get("message_id") or update.get("update_id") or 1)
            options = {}
            if streaming:
                draft.thinking()
                if draft.available:
                    options["on_preview"] = draft.preview
            try:
                answer, sources = self.backend.answer(update, text, **options)
            except (KnowledgeError, ModelRequestError, RegistryError) as error:
                LOGGER.warning("Question backend unavailable (%s)", type(error).__name__)
                answer, sources = "Не удалось получить ответ. Попробуйте позже.", []
            finally:
                draft.stop()
            picture = self.picture_for(update, text, sources)
            send_answer(api, chat_id, answer, sources if show_sources else [], question_date=message.get("date"),
                        username=username, picture=picture)
            return
        answer, rows = self.settings_page(chat_id) if text == "/settings" else message_page(text, self.roles.get(chat_id))
        send_timed(api, "sendMessage", {"chat_id": chat_id, "reply_markup": reply_markup(rows)}, message.get("date"),
                   lambda timing: {"text": answer + (f"\n\n{timing}" if timing else "")})
