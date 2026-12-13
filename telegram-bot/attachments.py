"""Telegram file selection, local OCR and limits on untrusted input."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys

from telegram_api import ApiError

MAX_BYTES = 10 * 1024 * 1024
MAX_QUESTION = 5000
FORMATS = "Пришлите фото, JPEG, PNG, WebP или PDF до 10 МБ."
TOO_LARGE = "Файл больше 10 МБ. Уменьшите его или отправьте нужную страницу отдельно."
ERRORS = {
    "pixels": "Пришлите одно изображение до 20 мегапикселей без анимации.",
    "large": "Слишком много текста. Выберите нужный фрагмент до 5 000 знаков.",
    "pages": "Пришлите до пяти нужных страниц PDF за раз.",
    "timeout": "Распознавание заняло слишком много времени. Пришлите одну страницу или более чёткий снимок.",
    "missing": "Распознавание сейчас недоступно. Напишите вопрос текстом.",
    "invalid": "Не удалось открыть файл. Проверьте формат и снимите пароль с PDF. " + FORMATS,
}
SENSITIVE = re.compile(
    r"[\w.+-]+@[\w.-]+\.\w+|(?<!\d)(?:\d[ ()\-]*){10,}|"
    r"\b(?:пароль|паспорт|снилс|фио|телефон|карта|номер карты|cvv|cvc|пин-код|табельный номер)"
    r"(?:\s*[:№=]\s*\S+|\s+\d{3,})",
    re.I,
)


class AttachmentError(ValueError):
    pass


@dataclass(frozen=True)
class Attachment:
    file_id: str
    caption: str

    @classmethod
    def select(cls, message):
        photos = message.get("photo")
        if photos:
            file = max(photos, key=lambda p: p["width"] * p["height"])
        else:
            file = message.get("document") or {}
            mime = file.get("mime_type", "").lower()
            name = file.get("file_name", "").lower()
            if mime not in ("application/pdf", "image/jpeg", "image/png", "image/webp") and not (
                mime in ("", "application/octet-stream") and name.endswith((".jpg", ".jpeg", ".png", ".webp", ".pdf"))
            ):
                raise AttachmentError(FORMATS)
        if file.get("file_size", 0) > MAX_BYTES:
            raise AttachmentError(TOO_LARGE)
        if not file.get("file_id"):
            raise AttachmentError(FORMATS)
        return cls(file["file_id"], message.get("caption", "").strip())

    def read(self, api, *, vision=False):
        try:
            content = api.download(self.file_id, MAX_BYTES)
        except ApiError as exc:
            if exc.code == 413:
                raise AttachmentError(TOO_LARGE) from None
            raise AttachmentError("Не удалось скачать файл из Telegram. Отправьте его ещё раз.") from None
        command = [sys.executable, "-I", str(Path(__file__).with_name("ocr_worker.py"))]
        if vision:
            command.append("--vision")
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={"PATH": os.defpath, "OMP_THREAD_LIMIT": "1", "RAYON_NUM_THREADS": "1",
                                   "MALLOC_ARENA_MAX": "2", "LC_ALL": "C.UTF-8"},
                              start_new_session=True) as worker:
            try:
                output, error = worker.communicate(content, timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(worker.pid, signal.SIGKILL)
                worker.communicate()
                raise AttachmentError(ERRORS["timeout"]) from None
            if worker.returncode:
                code = error.decode(errors="replace").strip()
                raise AttachmentError(ERRORS.get(code, ERRORS["invalid"]))
        return output if vision else json.loads(output)


def check_input(text):
    if len(text) > MAX_QUESTION:
        raise AttachmentError(ERRORS["large"])
    if SENSITIVE.search(text):
        raise AttachmentError("Вижу возможные личные или платёжные данные. Закройте их и отправьте вопрос ещё раз.")
