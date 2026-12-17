"""Static navigation and examples for the Telegram interface."""
from dataclasses import dataclass
from pathlib import Path

from answer_format import render_body


DEMO = "Это учебный прототип. Выбор сценария меняет меню. Доступ к документам определяется по вашему Telegram ID."
START = (
    "Инфоцентр X5 × МИФИ\n\nНапишите вопрос или пришлите фото либо PDF с вопросом в подписи. "
    "Закройте имена, контакты и платёжные данные. Для распознавания без поиска укажите /ocr в подписи."
)
HOME_ACTIONS = [[("Новый вопрос", "new_question")], [("Примеры", "examples"), ("Настройки", "settings")], [("Об Инфоцентре", "help")]]
GUIDE = render_body(Path(__file__).with_name("user-guide.md").read_text(encoding="utf-8"), rich=False)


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

CHANGE_ROLE = ("Другие примеры", "roles")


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


def help_page():
    return GUIDE, [[("Примеры", "examples"), ("Настройки", "settings")], [("Назад", "home")]]


def reply_markup(rows):
    return {
        "inline_keyboard": [
            [{"text": title, **(data if isinstance(data, dict) else {"callback_data": data})} for title, data in row] for row in rows
        ]
    }


def message_page(text, key):
    if text == "/start":
        return START, HOME_ACTIONS
    if text in ("/help", "/about"):
        return help_page()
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
