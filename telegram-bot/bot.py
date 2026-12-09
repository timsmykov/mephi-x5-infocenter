import json
import os
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from interface import Interface

NAME = "Инфоцентр · X5 × МИФИ"
DESCRIPTION = (
    "Учебный прототип Инфоцентра X5 × МИФИ. "
    "Выберите роль покупателя, кассира или директора магазина и пройдите демосценарии. "
    "Поиск по документам пока не подключён."
)
SHORT_DESCRIPTION = (
    "Прототип X5 × МИФИ. Сценарии покупателя, кассира и директора магазина."
)
COMMANDS = [
    {"command": "start", "description": "Выбрать или сменить роль"},
    {"command": "help", "description": "Как пользоваться ботом"},
    {"command": "examples", "description": "Посмотреть примеры вопросов"},
    {"command": "about", "description": "Узнать о проекте"},
]
HEARTBEAT = Path("/tmp/telegram-poll")


class ApiError(Exception):
    def __init__(self, method, code=None, retry_after=0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"{method}: HTTP {code}" if code else f"{method}: ошибка соединения")


class Telegram:
    def __init__(self, token):
        self.api = f"https://api.telegram.org/bot{token}"

    def call(self, method, fields=None, photo=None, timeout=12):
        if photo is None:
            data = json.dumps(fields or {}, ensure_ascii=False).encode()
            content_type = "application/json"
        else:
            boundary = uuid4().hex
            data = (
                f'--{boundary}\r\nContent-Disposition: form-data; name="photo"\r\n\r\n'
                f'{json.dumps({"type": "static", "photo": "attach://avatar"})}\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="avatar"; filename="avatar.jpg"\r\n'
                "Content-Type: image/jpeg\r\n\r\n"
            ).encode() + photo + f"\r\n--{boundary}--\r\n".encode()
            content_type = f"multipart/form-data; boundary={boundary}"

        request = Request(f"{self.api}/{method}", data=data, headers={"Content-Type": content_type})
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
        except HTTPError as error:
            retry_after = 0
            if error.code == 429:
                try:
                    retry_after = json.load(error).get("parameters", {}).get("retry_after", 0)
                except (ValueError, OSError):
                    pass
            raise ApiError(method, error.code, retry_after) from None
        except (URLError, OSError, ValueError):
            raise ApiError(method) from None

        if not payload.get("ok"):
            raise ApiError(method, payload.get("error_code"))
        return payload["result"]


def identity(api):
    info = api.call("getMe")
    hook = api.call("getWebhookInfo")
    if hook["url"]:
        raise SystemExit("У бота настроен webhook. Запуск опроса остановлен.")
    return info


def poll(api):
    info = identity(api)
    username = info["username"].casefold()
    interface = Interface()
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
                offset = update["update_id"] + 1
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
    api.call("setMyProfilePhoto", photo=Path(__file__).with_name("avatar.jpg").read_bytes())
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
