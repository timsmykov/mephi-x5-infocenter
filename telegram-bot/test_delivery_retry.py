import re
import time
import unittest
from unittest.mock import Mock

from interface import Interface
from question_backend import Answer
from telegram_api import ApiError


RETRY_AFTER = 1
QUESTION_DATE = 100
RETRY_DONE_DATE = 102
ANSWER = "Ж" * 5025
FOOTER = re.compile(r"<footer>.*?</footer>", re.S)


class TelegramApiMock:
    """Mock Telegram API that accepts the first part and rate-limits the second."""

    def __init__(self, retry_after):
        self.retry_after = retry_after
        self.accepted = []
        self.successful_parts = []
        self.html_history = []
        self.plain_messages = []
        self.failed_part = None
        self.retry_at = None
        self.early_retries = []
        self._message_id = 20

    @staticmethod
    def body(html):
        return FOOTER.sub("", html)

    def _message(self, date=RETRY_DONE_DATE):
        self._message_id += 1
        return {"message_id": self._message_id, "date": date}

    def call(self, method, fields=None, **options):
        fields = fields or {}
        if method == "sendRichMessage":
            html = fields["rich_message"]["html"]
            body = self.body(html)
            self.html_history.append((body, html))
            if body in self.accepted:
                self.successful_parts.append(body)
                return self._message(QUESTION_DATE + 1)
            if self.failed_part is not None and body == self.failed_part:
                now = time.monotonic()
                if now + 0.01 < self.retry_at:
                    self.early_retries.append(self.retry_at - now)
                self.accepted.append(body)
                self.successful_parts.append(body)
                return self._message(RETRY_DONE_DATE)
            if self.failed_part is None and self.accepted:
                self.failed_part = body
                self.retry_at = time.monotonic() + self.retry_after
                raise ApiError(method, 429, self.retry_after)
            self.accepted.append(body)
            self.successful_parts.append(body)
            return self._message(QUESTION_DATE + 1)
        if method == "editMessageText":
            html = fields.get("rich_message", {}).get("html", "")
            if html:
                self.html_history.append((self.body(html), html))
            return True
        if method == "sendMessage":
            self.plain_messages.append(fields)
            return self._message()
        if method in ("sendRichMessageDraft", "sendChatAction", "answerCallbackQuery"):
            return True
        raise AssertionError(f"unexpected Telegram method: {method}")


class DeliveryRetryTests(unittest.TestCase):
    def test_replayed_update_after_retry_after_generates_and_delivers_once(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "buyer"
        backend.answer.return_value = Answer(ANSWER)

        interface = Interface(backend)
        self.addCleanup(interface.preferences.close)

        api = TelegramApiMock(RETRY_AFTER)
        update = {
            "update_id": 7001,
            "message": {
                "message_id": 77,
                "from": {"id": 42},
                "chat": {"id": 42, "type": "private"},
                "date": QUESTION_DATE,
                "text": "Расскажи подробно",
            },
        }

        try:
            interface.handle(api, "bot", update)
        except ApiError as error:
            if error.code != 429:
                self.fail(f"неожиданная ошибка Telegram: {error}")
            self.assertEqual(error.retry_after, RETRY_AFTER)

        # Если обработчик не повторил доставку сам, Telegram присылает тот же
        # update после задержки retry_after.
        if api.failed_part not in api.accepted:
            time.sleep(RETRY_AFTER + 0.05)
        interface.handle(api, "bot", update)

        backend.answer.assert_called_once()
        self.assertIsNotNone(api.failed_part)
        self.assertEqual(api.early_retries, [], "повтор доставки должен учитывать retry_after")
        self.assertFalse([m for m in api.plain_messages if "Ж" in str(m.get("text", ""))])

        counts = {}
        for part in api.successful_parts:
            counts[part] = counts.get(part, 0) + 1
        self.assertEqual(len(counts), 2, "ответ из 5025 знаков должен доставляться двумя частями")
        self.assertTrue(all(count == 1 for count in counts.values()),
                        "уже принятая часть не должна отправляться повторно")
        self.assertEqual(sorted(part.count("Ж") for part in counts), [25, 5000])

        final_html = [html for body, html in api.html_history if body == api.failed_part][-1]
        self.assertIn("Ответ за 2 с", final_html,
                      "итоговое время ответа должно включать задержку retry_after")


if __name__ == "__main__":
    unittest.main()
