import json
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from dialog import DeliveryState, DialogContext
from interface import Interface
from question_backend import Answer
from source_reference import Citation
from telegram_api import ApiError

QUESTION_DATE = 100
ANSWER = "Ж" * 5025
SOURCE = Citation("src", "doc", 1, "Секрет")


class FakeApi:
    def __init__(self, retry_after=0.05):
        self.retry_after = retry_after
        self.failures = []
        self.calls = []
        self.rich = []
        self.plain = []
        self.edits = []
        self.date = 101
        self._message_id = 20

    def fail_once(self, method, predicate, error):
        self.failures.append((method, predicate, error))

    def call(self, method, fields=None, **options):
        fields = fields or {}
        self.calls.append((method, fields))
        for index, (failed_method, predicate, error) in enumerate(self.failures):
            if failed_method == method and predicate(fields):
                self.failures.pop(index)
                raise error
        if method == "sendRichMessage":
            body = fields["rich_message"]["html"]
            self.rich.append(body)
            self._message_id += 1
            return {"message_id": self._message_id, "date": self.date}
        if method == "editMessageText":
            self.edits.append(fields.get("rich_message", {}).get("html") or fields.get("text", ""))
            return True
        if method == "sendMessage":
            self.plain.append(fields["text"])
            self._message_id += 1
            return {"message_id": self._message_id, "date": self.date}
        if method in ("sendRichMessageDraft", "sendChatAction", "answerCallbackQuery"):
            return True
        raise AssertionError(method)


def make_backend(role="buyer", answers=(Answer(ANSWER),)):
    backend = Mock()
    backend.knowledge.registry.resolve.return_value = role
    backend.knowledge.open_chunk.return_value = {"window": {"text": "Документ"}}
    backend.answer.side_effect = list(answers)
    return backend


def make_update(message_id=77):
    return {
        "update_id": 7001,
        "message": {
            "message_id": message_id,
            "from": {"id": 42},
            "chat": {"id": 42, "type": "private"},
            "date": QUESTION_DATE,
            "text": "Расскажи подробно",
        },
    }


class DeliveryRestartTests(unittest.TestCase):
    def make_interface(self, backend, preferences_path=":memory:"):
        interface = Interface(backend, preferences_path=preferences_path)
        self.addCleanup(interface.preferences.close)
        return interface

    def test_retry_after_restart_resumes_without_generation_or_duplicates(self):
        backend = make_backend()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = FakeApi(retry_after=0.05)
            api.fail_once("sendRichMessage", lambda f: "footer" in f["rich_message"]["html"],
                          ApiError("sendRichMessage", 429, api.retry_after))
            interface = self.make_interface(backend, path)
            update = make_update()
            with self.assertRaises(ApiError) as caught:
                interface.handle(api, "bot", update)
            self.assertEqual((caught.exception.code, caught.exception.retry_after), (429, 0.05))
            self.assertEqual(backend.answer.call_count, 1)
            interface.preferences.close()

            api.date = 102
            time.sleep(0.07)
            reopened = self.make_interface(backend, path)
            reopened.handle(api, "bot", update)
            self.assertTrue(reopened.dialog.already_answered((42, 42), 77))
            reopened.handle(api, "bot", update)

            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(len(api.rich), 2)
            self.assertEqual(sorted(body.count("Ж") for body in api.rich), [25, 5000])
            self.assertFalse([text for text in api.plain if "Ж" in text])
            self.assertTrue(any("Ответ за 2 с" in edit for edit in api.edits))

    def test_early_replay_raises_429_with_retry_after_and_no_extra_calls(self):
        backend = make_backend()
        api = FakeApi(retry_after=0.05)
        api.fail_once("sendRichMessage", lambda f: "footer" in f["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, api.retry_after))
        interface = self.make_interface(backend)
        update = make_update()
        with self.assertRaises(ApiError):
            interface.handle(api, "bot", update)
        calls_after_failure = len(api.calls)

        with self.assertRaises(ApiError) as caught:
            interface.handle(api, "bot", update)
        self.assertEqual(caught.exception.code, 429)
        self.assertGreaterEqual(caught.exception.retry_after, 1)
        self.assertEqual(len(api.calls), calls_after_failure)

        api.date = 102
        time.sleep(0.07)
        interface.handle(api, "bot", update)
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(sorted(body.count("Ж") for body in api.rich), [25, 5000])

    def test_network_error_marks_delivery_unknown_and_is_not_retried(self):
        backend = make_backend()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = FakeApi()
            api.fail_once("sendRichMessage", lambda f: True, ApiError("sendRichMessage"))
            interface = self.make_interface(backend, path)
            update = make_update()
            with self.assertRaises(ApiError) as caught:
                interface.handle(api, "bot", update)
            self.assertIsNone(caught.exception.code)
            calls_after_failure = len(api.calls)
            interface.preferences.close()

            reopened = self.make_interface(backend, path)
            reopened.handle(api, "bot", update)
            self.assertEqual(len(api.calls), calls_after_failure)
            self.assertEqual(api.rich, [])
            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(reopened.preferences.execute(
                "SELECT status FROM delivery_cache").fetchall(), [("unknown",)])

    def test_crash_between_send_and_record_is_not_retried(self):
        backend = make_backend()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = FakeApi()
            interface = self.make_interface(backend, path)
            update = make_update()
            with patch.object(DeliveryState, "finish", side_effect=RuntimeError("crash")):
                with self.assertRaises(RuntimeError):
                    interface.handle(api, "bot", update)
            self.assertEqual(len(api.rich), 1)
            calls_after_crash = len(api.calls)
            interface.preferences.close()

            reopened = self.make_interface(backend, path)
            reopened.handle(api, "bot", update)
            self.assertEqual(len(api.calls), calls_after_crash)
            self.assertEqual(len(api.rich), 1)
            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(reopened.preferences.execute(
                "SELECT status FROM delivery_cache").fetchall(), [("unknown",)])

    def test_retry_rechecks_role_and_source_access(self):
        for scenario in ("role", "source"):
            with self.subTest(scenario=scenario):
                backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)), Answer("Новый ответ")))
                api = FakeApi(retry_after=0.05)
                api.fail_once("sendRichMessage", lambda f: "footer" in f["rich_message"]["html"],
                              ApiError("sendRichMessage", 429, api.retry_after))
                interface = self.make_interface(backend)
                update = make_update()
                with self.assertRaises(ApiError):
                    interface.handle(api, "bot", update)
                if scenario == "role":
                    backend.knowledge.registry.resolve.return_value = "buyer"
                else:
                    backend.knowledge.open_chunk.return_value = None
                time.sleep(0.07)
                interface.handle(api, "bot", update)

                self.assertEqual(backend.answer.call_count, 1)
                self.assertEqual(len([body for body in api.rich if body.count("Ж") == 25]), 0)
                self.assertEqual(len(api.rich), 1)

    def test_fallback_400_resumes_after_restart_without_duplicates(self):
        answer = "Ж" * 4200
        backend = make_backend(answers=(Answer(answer),))
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = FakeApi(retry_after=0.05)
            api.fail_once("sendRichMessage", lambda f: True, ApiError("sendRichMessage", 400))
            api.fail_once("sendMessage", lambda f: "Ответ за" in f["text"],
                          ApiError("sendMessage", 429, api.retry_after))
            interface = self.make_interface(backend, path)
            update = make_update()
            with self.assertRaises(ApiError) as caught:
                interface.handle(api, "bot", update)
            self.assertEqual(caught.exception.code, 429)
            self.assertEqual(len(api.plain), 1)
            interface.preferences.close()

            api.date = 102
            time.sleep(0.07)
            reopened = self.make_interface(backend, path)
            reopened.handle(api, "bot", update)
            reopened.handle(api, "bot", update)

            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(sum(1 for method, _ in api.calls if method == "sendRichMessage"), 1)
            self.assertEqual(sorted(text.count("Ж") for text in api.plain), [144, 4056])
            self.assertTrue(any("Ответ за 2 с" in edit for edit in api.edits))

    def test_retry_rechecks_reply_context_sources_and_deduplicates_access_sources(self):
        cases = (
            ("context_only", (), (SOURCE,)),
            ("deduplicated", (SOURCE,), (SOURCE,)),
        )
        for scenario, result_sources, context_sources in cases:
            with self.subTest(scenario=scenario):
                backend = make_backend(role="staff",
                                       answers=(Answer(ANSWER, result_sources), Answer("Новый ответ")))
                api = FakeApi(retry_after=0.05)
                api.fail_once("sendRichMessage", lambda f: True,
                              ApiError("sendRichMessage", 429, api.retry_after))
                interface = self.make_interface(backend)
                context = DialogContext("staff", ("Вопрос",), "Ответ", (), context_sources)
                interface.dialog.record((42, 42), 1, [2], context, pending=False)
                update = make_update()
                update["message"]["reply_to_message"] = {"message_id": 2}
                with self.assertRaises(ApiError):
                    interface.handle(api, "bot", update)
                payload = json.loads(interface.preferences.execute(
                    "SELECT payload FROM delivery_cache").fetchone()[0])
                self.assertEqual(payload["access_sources"], [["src", "doc", 1, "Секрет"]])

                backend.knowledge.open_chunk.return_value = None
                time.sleep(0.07)
                interface.handle(api, "bot", update)
                self.assertEqual(backend.answer.call_count, 1)
                self.assertEqual(api.rich, [])
                self.assertEqual(interface.preferences.execute(
                    "SELECT status FROM delivery_cache").fetchall(), [("unknown",)])

    def test_429_does_not_extend_ttl_and_does_not_retry_before_retry_after(self):
        backend = make_backend(answers=(Answer(ANSWER), Answer("Новый ответ")))
        interface = self.make_interface(backend)
        api = FakeApi(retry_after=2000)
        api.fail_once("sendRichMessage", lambda f: True,
                      ApiError("sendRichMessage", 429, api.retry_after))
        update = make_update()
        with patch("interface.time", return_value=1000.0), patch("dialog.time", return_value=1000.0):
            with self.assertRaises(ApiError) as caught:
                interface.handle(api, "bot", update)
            self.assertEqual(caught.exception.retry_after, 2000)
            state = interface.deliveries.load((42, 42), 77)
            self.assertEqual((state.retry_at, state.expires_at), (3000.0, 1900.0))
            self.assertIn("Ж", json.dumps(state.payload, ensure_ascii=False))
            with patch("interface.time", return_value=1100.0):
                with self.assertRaises(ApiError) as early:
                    interface.handle(api, "bot", update)
                self.assertEqual(early.exception.code, 429)
                self.assertEqual(early.exception.retry_after, 1900)

        with patch("interface.time", return_value=1901.0), patch("dialog.time", return_value=1901.0):
            interface.deliveries.prepare((43, 43), 78, "buyer", {"text": "Другой чат"})
            with self.assertRaises(ApiError) as early:
                interface.handle(api, "bot", update)
            self.assertEqual(early.exception.code, 429)
            self.assertEqual(early.exception.retry_after, 1099)
            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(api.rich, [])
            payload = interface.preferences.execute(
                "SELECT payload FROM delivery_cache WHERE chat_id=42").fetchone()[0]
            self.assertNotIn("Ж", payload)

        with patch("interface.time", return_value=3000.0), patch("dialog.time", return_value=3000.0):
            interface.handle(api, "bot", update)
            self.assertEqual(backend.answer.call_count, 2)
            self.assertEqual(len(api.rich), 1)
            self.assertIn("Новый ответ", api.rich[0])

    def test_repeated_429_keeps_creation_expiry(self):
        backend = make_backend()
        interface = self.make_interface(backend)
        with patch("dialog.time", return_value=1000.0):
            state = interface.deliveries.prepare((42, 42), 77, "buyer", {"text": "секрет"})
        with patch("dialog.time", return_value=1100.0):
            state.rate_limited(50)
        with patch("dialog.time", return_value=1150.0):
            state.rate_limited(100)
        self.assertEqual((state.retry_at, state.expires_at), (1250.0, 1900.0))
        with patch("dialog.time", return_value=1901.0):
            self.assertIsNone(interface.deliveries.load((42, 42), 77))
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache").fetchone(), (0,))

    def test_delivery_cache_expires_with_ttl(self):
        backend = make_backend()
        interface = self.make_interface(backend)
        interface.deliveries.prepare((42, 42), 77, "buyer", {"text": "Ответ"})
        self.assertIsNotNone(interface.deliveries.load((42, 42), 77))
        with patch("dialog.time", return_value=10**12):
            self.assertIsNone(interface.deliveries.load((42, 42), 77))
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
