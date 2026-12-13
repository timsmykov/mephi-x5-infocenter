import os
import sys
import time
from pathlib import Path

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


def poll(api):
    info = identity(api)
    username = info["username"].casefold()
    interface = Interface(from_environment(), os.environ.get("X5_PREFERENCES_DB", ":memory:"))
    if interface.backend and os.getenv("X5_DOCS_URL"):
        from docs_api import start
        start(interface.backend.knowledge, os.environ["TELEGRAM_BOT_TOKEN"])
    offset = 0
    ready = False
    while True:
        try:
            updates = api.call(
                "getUpdates",
                {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]},
                timeout=35,
            )
            HEARTBEAT.touch()
            if not ready:
                print(f"@{username}: Telegram принял запрос getUpdates", flush=True)
                ready = True
            for update in updates:
                try:
                    interface.handle(api, username, update)
                except ApiError as error:
                    if error.code not in (400, 403):
                        raise
                    print(error, file=sys.stderr, flush=True)
                except Exception as error:
                    # A malformed update or dependency response must not block
                    # the polling offset. Never log the payload or the file URL.
                    print(f"Update failed ({type(error).__name__})", file=sys.stderr, flush=True)
                    chat = update.get("message", {}).get("chat", {})
                    if chat.get("type") == "private" and chat.get("id"):
                        try:
                            api.call("sendMessage", {"chat_id": chat["id"],
                                                     "text": "Не удалось обработать сообщение. Попробуйте ещё раз."})
                        except ApiError:
                            pass
                offset = update["update_id"] + 1
                HEARTBEAT.touch()
        except ApiError as error:
            if error.code == 409:
                print("Опрос остановлен: Telegram сообщил о конфликте получателей.", file=sys.stderr)
                return
            if error.code in (401, 404):
                raise
            print(error, file=sys.stderr, flush=True)
            time.sleep(max(5, error.retry_after))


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
