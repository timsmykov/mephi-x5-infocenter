import os
import sys
from contextlib import contextmanager
from pathlib import Path

from chat_queue import ChatQueue, MemoryDatabase
from interface import Interface
from question_backend import from_environment
from telegram_api import ApiError, Telegram

NAME = "Инфоцентр · X5 × МИФИ"
DESCRIPTION = (
    "Учебный прототип Инфоцентра X5 × МИФИ. "
    "Задайте вопрос по учебным документам или откройте примеры. "
    "Доступ к документам определяется по Telegram ID."
)
SHORT_DESCRIPTION = (
    "Прототип X5 × МИФИ. Сценарии покупателя, кассира и директора магазина."
)
COMMANDS = [
    {"command": "start", "description": "Открыть Инфоцентр"},
    {"command": "settings", "description": "Настроить показ ответа и источников"},
    {"command": "help", "description": "Как пользоваться ботом"},
    {"command": "examples", "description": "Посмотреть примеры вопросов"},
    {"command": "about", "description": "Узнать о проекте"},
]
HEARTBEAT = Path("/tmp/telegram-poll")


def identity(api):
    info = api.call("getMe")
    hook = api.call("getWebhookInfo")
    if hook["url"]:
        raise SystemExit("У бота настроен webhook. Запуск опроса остановлен.")
    return info


@contextmanager
def preferences_database():
    """Yield the configured file or one strictly in-memory store per poll."""
    configured = os.environ.get("X5_PREFERENCES_DB")
    if configured and configured != ":memory:":
        yield configured
        return
    yield MemoryDatabase()


def interface_factory(backend, preferences_path):
    return lambda: Interface(backend, preferences_path)


def poll(api):
    info = identity(api)
    username = info["username"].casefold()
    backend = from_environment()
    if backend and os.getenv("X5_DOCS_URL"):
        from docs_api import start
        start(backend.knowledge, os.environ["TELEGRAM_BOT_TOKEN"])
    with preferences_database() as preferences_path:
        queue = ChatQueue(
            api,
            username,
            interface_factory(backend, preferences_path),
            database_path=preferences_path,
            heartbeat=HEARTBEAT.touch,
        )
        try:
            queue.run()
        finally:
            queue.stop()



def configure(api, upload_avatar):
    info = identity(api)
    for endpoint, field, desired in (
        ("Name", "name", NAME),
        ("Description", "description", DESCRIPTION),
        ("ShortDescription", "short_description", SHORT_DESCRIPTION),
        ("Commands", None, COMMANDS),
    ):
        method = f"getMy{endpoint}"
        actual = api.call(method)
        if field:
            actual = actual[field]
        if actual != desired:
            params = {field or "commands": desired}
            api.call(f"setMy{endpoint}", params)
            actual = api.call(method)
            if field:
                actual = actual[field]
        if actual != desired:
            raise SystemExit(f"Telegram не подтвердил изменение {endpoint}.")
        print(f"{endpoint}: подтверждено")

    if not upload_avatar:
        current = api.call("getUserProfilePhotos", {"user_id": info["id"], "limit": 1})
        if not current["photos"]:
            raise SystemExit("В профиле Telegram отсутствует аватар.")
        print(f"@{info['username']}: аватар на месте")
        return

    previous = api.call("getUserProfilePhotos", {"user_id": info["id"], "limit": 1})
    avatar = Path(__file__).with_name("avatar.jpg").read_bytes()
    api.call("setMyProfilePhoto",
             {"photo": {"type": "static", "photo": "attach://avatar"}},
             uploads={"avatar": ("avatar.jpg", "image/jpeg", avatar)})
    current = api.call("getUserProfilePhotos", {"user_id": info["id"], "limit": 1})
    if not current["photos"] or current["photos"] == previous["photos"]:
        raise SystemExit("Telegram не подтвердил новый аватар.")
    print(f"@{info['username']}: аватар подтверждён ({current['total_count']} фото)")


if __name__ == "__main__":
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("Не задан TELEGRAM_BOT_TOKEN.")
    telegram = Telegram(token)
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "configure":
            configure(telegram, upload_avatar="--avatar" in sys.argv[2:])
        else:
            poll(telegram)
    except ApiError as error:
        raise SystemExit(str(error)) from None
