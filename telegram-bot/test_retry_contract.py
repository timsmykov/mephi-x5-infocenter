"""Contract tests for delivery retries after 429, registry outages and OCR."""
import json
import sqlite3
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from sqlite3 import Error as RegistryError
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from attachments import Attachment
from chat_queue import ChatQueue
from dialog import DELIVERY_CLEANUP_LIMIT, DELIVERY_TOMBSTONE_TTL
from interface import (DELIVERY_INTERRUPTED, DELIVERY_UNAVAILABLE, REGISTRY_RETRY_DELAY,
                       REGISTRY_RETRY_LIMIT, TRANSCRIPT_INTERRUPTED, Interface)
from question_backend import Answer
from source_reference import Citation
from telegram_api import ApiError

QUESTION_DATE = 100
ANSWER = "Ж" * 5025
SOURCE = Citation("src", "doc", 1, "Регламент")
OCR_TEXT = "Ц" * 4500


class ContractApi:
    """Thread-safe synthetic Telegram API with optional one-shot failures."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.rich = []
        self.plain = []
        self.edits = []
        self.rich_failures = []
        self.message_failures = []
        self.next_message_id = 20
        self.date = 101

    def fail_rich(self, predicate, error):
        self.rich_failures.append((predicate, error))

    def fail_message(self, predicate, error):
        self.message_failures.append((predicate, error))

    def _next_id(self):
        self.next_message_id += 1
        return self.next_message_id

    def _failure(self, failures, payload):
        for index, (predicate, error) in enumerate(failures):
            if predicate(payload):
                failures.pop(index)
                return error
        return None

    def call(self, method, fields=None, **options):
        fields = dict(fields or {})
        with self.lock:
            self.calls.append((method, fields))
            if method == "sendRichMessage":
                html = fields["rich_message"]["html"]
                error = self._failure(self.rich_failures, fields)
                if error is not None:
                    raise error
                self.rich.append(html)
                return {"message_id": self._next_id(), "date": self.date}
            if method == "sendMessage":
                text = fields.get("text", "")
                error = self._failure(self.message_failures, fields)
                if error is not None:
                    raise error
                self.plain.append(text)
                return {"message_id": self._next_id(), "date": self.date}
            if method == "editMessageText":
                self.edits.append(fields.get("rich_message", {}).get("html") or fields.get("text", ""))
                return True
            if method in ("sendRichMessageDraft", "sendChatAction", "answerCallbackQuery"):
                return True
            raise AssertionError(method)


def make_backend(role="staff", answers=None):
    backend = Mock()
    backend.knowledge.registry.resolve.return_value = role
    backend.knowledge.open_chunk.return_value = {"window": {"text": "Документ"}}
    if answers is None:
        backend.answer.return_value = Answer("Ответ")
    else:
        backend.answer.side_effect = list(answers)
    return backend


def make_update(message_id=77, text="Расскажи подробно"):
    return {
        "update_id": 7001,
        "message": {
            "message_id": message_id,
            "from": {"id": 42},
            "chat": {"id": 42, "type": "private"},
            "date": QUESTION_DATE,
            "text": text,
        },
    }


def make_ocr_update(message_id=10):
    return {
        "update_id": 7100,
        "message": {
            "message_id": message_id,
            "from": {"id": 42},
            "chat": {"id": 42, "type": "private"},
            "date": QUESTION_DATE,
            "caption": "/ocr",
            "document": {"mime_type": "image/png", "file_id": "ocr-file"},
        },
    }


class RetryContractTests(unittest.TestCase):
    def make_interface(self, backend, preferences_path=":memory:"):
        interface = Interface(backend, preferences_path=preferences_path)
        self.addCleanup(interface.preferences.close)
        return interface

    def assert_no_ocr_on_disk(self, path):
        self.assertNotIn(OCR_TEXT[:120].encode(), Path(path).read_bytes())
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dialog_turns").fetchone(), (0,))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM delivery_cache").fetchone(), (0,))

    def test_13_registry_outage_keeps_citation_cache_until_recovery(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)),))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()

        with self.assertRaises(ApiError) as failed:
            interface.handle(api, "bot", update)
        self.assertEqual((failed.exception.code, failed.exception.retry_after), (429, 0.05))
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(len(api.rich), 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)

        backend.knowledge.registry.resolve.side_effect = RegistryError("registry is locked")
        time.sleep(0.07)
        with self.assertRaises(ApiError) as outage:
            interface.handle(api, "bot", update)
        self.assertEqual(outage.exception.code, 429)
        self.assertEqual(outage.exception.retry_after, REGISTRY_RETRY_DELAY)
        self.assertEqual(len(api.rich), 1, "кэш нельзя отправлять до успешной проверки")
        self.assertEqual(backend.answer.call_count, 1)
        state = interface.deliveries.load((42, 42), 77)
        self.assertEqual(state.status, "retry")
        self.assertIn("Ж", state.payload["text"])
        self.assertEqual(state.payload["access_sources"], [["src", "doc", 1, "Регламент"]])

        backend.knowledge.registry.resolve.side_effect = None
        backend.knowledge.registry.resolve.return_value = "staff"
        interface.handle(api, "bot", update)
        interface.handle(api, "bot", update)

        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(sorted(body.count("Ж") for body in api.rich), [25, 5000])
        self.assertEqual(len(api.rich), 2)
        self.assertIn("Источники · Регламент", api.rich[-1])
        self.assertTrue(interface.dialog.already_answered((42, 42), 77))

    def test_13_single_registry_error_rechecks_before_sending(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)),))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()
        with self.assertRaises(ApiError):
            interface.handle(api, "bot", update)

        backend.knowledge.registry.resolve.side_effect = [RegistryError("locked"), "staff"]
        time.sleep(0.07)
        interface.handle(api, "bot", update)

        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(len(api.rich), 2)
        self.assertEqual(sorted(body.count("Ж") for body in api.rich), [25, 5000])
        self.assertGreaterEqual(backend.knowledge.open_chunk.call_count, 1)

    def test_13_revoked_access_does_not_reveal_cached_citation(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)),))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()
        with self.assertRaises(ApiError):
            interface.handle(api, "bot", update)

        backend.knowledge.registry.resolve.return_value = "buyer"
        time.sleep(0.07)
        interface.handle(api, "bot", update)
        calls = len(api.calls)
        interface.handle(api, "bot", update)

        self.assertEqual(len(api.calls), calls)
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(len(api.rich), 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)
        self.assertEqual(api.plain, [DELIVERY_UNAVAILABLE])
        self.assertNotIn("Регламент", api.plain[-1])
        self.assertNotIn("Ж", api.plain[-1])
        self.assertEqual(interface.preferences.execute(
            "SELECT status FROM delivery_cache").fetchall(), [("unknown",)])

    def test_13_expired_cached_delivery_notifies_interruption_without_text(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)), Answer("Новый ответ")))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 2000))
        interface = self.make_interface(backend)
        update = make_update()
        with patch("interface.time", return_value=1000.0), patch("dialog.time", return_value=1000.0):
            with self.assertRaises(ApiError):
                interface.handle(api, "bot", update)
            backend.knowledge.registry.resolve.side_effect = RegistryError("registry down")
            with patch("interface.time", return_value=1901.0), patch("dialog.time", return_value=1901.0):
                with self.assertRaises(ApiError):
                    interface.handle(api, "bot", update)
                payload = interface.preferences.execute(
                    "SELECT payload FROM delivery_cache WHERE chat_id=42").fetchone()[0]
                self.assertEqual(payload, "{}")
                self.assertEqual(len(api.rich), 1)
            with patch("interface.time", return_value=3000.0), patch("dialog.time", return_value=3000.0):
                interface.handle(api, "bot", update)
                calls = len(api.calls)
                interface.handle(api, "bot", update)
                self.assertEqual(len(api.calls), calls)

        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(len(api.rich), 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)
        notices = [text for text in api.plain if "прервана" in text]
        self.assertEqual(notices, [DELIVERY_INTERRUPTED])
        self.assertNotIn("Ж", notices[0])
        self.assertNotIn("Регламент", notices[0])
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache").fetchone(), (0,))

    def test_16_ocr_4500_chars_resumes_on_another_worker_without_disk_text(self):
        backend = make_backend(role="buyer")
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = ContractApi()
            api.fail_message(lambda fields: len(fields.get("text", "")) == 500,
                             ApiError("sendMessage", 429, 0.05))
            interface = self.make_interface(backend, path)
            update = make_ocr_update()

            with patch.object(Attachment, "read", return_value={"text": OCR_TEXT}) as read:
                with self.assertRaises(ApiError) as failed:
                    interface.handle(api, "bot", update)
                self.assertEqual((failed.exception.code, failed.exception.retry_after), (429, 0.05))
                self.assertEqual(read.call_count, 1)
                self.assertEqual(len(api.plain), 1)
                self.assertEqual(len(api.plain[0]), 4000)
                self.assert_no_ocr_on_disk(path)

                # A retry may be served by a different worker with its own Interface.
                queue = ChatQueue(Mock(), "bot", lambda: None, database_path=":memory:")
                self.addCleanup(queue.journal.close)
                queue._save_chat_state(interface, 42)
                self.assertIsNone(interface.dialog.transcript((42, 42), 10))
                fresh = self.make_interface(backend, path)
                queue._restore_chat_state(fresh, 42)
                progress = fresh.dialog.transcript((42, 42), 10)
                self.assertIsNotNone(progress)
                self.assertEqual(progress.confirmed, 1)
                self.assertEqual(progress.parts, (OCR_TEXT[:4000], OCR_TEXT[4000:]))

                with self.assertRaises(ApiError) as early:
                    fresh.handle(api, "bot", update)
                self.assertEqual(early.exception.code, 429)
                self.assertGreaterEqual(early.exception.retry_after, 1)
                self.assertEqual(read.call_count, 1)
                self.assertEqual(len(api.plain), 1)

                time.sleep(0.07)
                fresh.handle(api, "bot", update)
                fresh.handle(api, "bot", update)

                self.assertEqual(read.call_count, 1)
                self.assertEqual(backend.answer.call_count, 0)
                self.assertEqual(len(api.plain), 2)
                self.assertEqual(sorted(len(text) for text in api.plain), [500, 4000])
                self.assertEqual(sum(text.count("Ц") for text in api.plain), 4500)
                self.assertEqual(len(set(api.plain)), 2)
                self.assert_no_ocr_on_disk(path)

    def test_13_permanent_registry_error_does_not_mean_eternal_429(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)),))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()
        with patch("interface.time", return_value=1000.0), patch("dialog.time", return_value=1000.0):
            with self.assertRaises(ApiError):
                interface.handle(api, "bot", update)

        backend.knowledge.registry.resolve.side_effect = RegistryError("permanent outage")
        with patch("interface.time", return_value=1000.1), patch("dialog.time", return_value=1000.1):
            for _ in range(REGISTRY_RETRY_LIMIT):
                with self.assertRaises(ApiError) as outage:
                    interface.handle(api, "bot", update)
                self.assertEqual((outage.exception.code, outage.exception.retry_after),
                                 (429, REGISTRY_RETRY_DELAY))
            # No time jump to the TTL: the bounded retry budget ends with one
            # neutral notice and a terminal state instead of an endless 429.
            interface.handle(api, "bot", update)
            calls = len(api.calls)
            interface.handle(api, "bot", update)
            self.assertEqual(len(api.calls), calls)
            self.assertEqual(interface.preferences.execute(
                "SELECT status FROM delivery_cache").fetchall(), [("unknown",)])

        self.assertEqual(api.plain, [DELIVERY_INTERRUPTED])
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)

    def test_15_retry_preserves_visible_citation_order_type_and_chunk_ids(self):
        from answer_format import send_answer as original_send_answer

        sources = (
            Citation("src", "doc", 7, "Приёмка"),
            Citation("src", "doc", 42, "Приёмка"),
            Citation("src", "doc", 9, "Возврат"),
            "Памятка",
        )
        backend = make_backend(role="staff", answers=(Answer(ANSWER, sources),))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()
        seen = []

        def capture(api_, chat_id, text, visible, **options):
            seen.append((text, visible))
            return original_send_answer(api_, chat_id, text, visible, **options)

        with patch("answer_format.time", return_value=QUESTION_DATE + 1), \
                patch("interface.send_answer", side_effect=capture):
            with self.assertRaises(ApiError):
                interface.handle(api, "bot", update)
            payload = json.loads(interface.preferences.execute(
                "SELECT payload FROM delivery_cache WHERE chat_id=42").fetchone()[0])
            self.assertEqual(payload["sources"], [
                {"source_id": "src", "slug": "doc", "chunk_id": 7, "title": "Приёмка"},
                {"source_id": "src", "slug": "doc", "chunk_id": 42, "title": "Приёмка"},
                {"source_id": "src", "slug": "doc", "chunk_id": 9, "title": "Возврат"},
                "Памятка",
            ])
            time.sleep(0.07)
            interface.handle(api, "bot", update)

        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[1][1], seen[0][1])
        self.assertEqual(len(seen[1][1]), 4)
        self.assertIsInstance(seen[1][1][0], Citation)
        self.assertIsInstance(seen[1][1][1], Citation)
        self.assertIsInstance(seen[1][1][2], Citation)
        self.assertIsInstance(seen[1][1][3], str)
        self.assertEqual([source.chunk_id for source in seen[1][1][:3]], [7, 42, 9])
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(sorted(body.count("Ж") for body in api.rich), [25, 5000])
        import answer_format

        if hasattr(answer_format, "source_footer"):
            expected_footer = (
                "Источники · 1. Приёмка (фрагмент 7) · 2. Приёмка (фрагмент 42)"
                " · 3. Возврат · Памятка"
            )
        else:
            expected_footer = "Источники · Приёмка · Возврат · Памятка"
        self.assertIn(expected_footer, api.rich[-1])

        def footer_html(html):
            start = html.index("<footer>")
            end = html.index("</footer>", start) + len("</footer>")
            return html[start:end]

        rejected_html = next(
            fields["rich_message"]["html"]
            for method, fields in api.calls
            if method == "sendRichMessage" and "footer" in fields["rich_message"]["html"]
        )
        rejected_footer = footer_html(rejected_html)
        delivered_footer = footer_html(api.rich[-1])
        self.assertIn(expected_footer, rejected_footer)
        self.assertEqual(rejected_footer, delivered_footer)

    def test_15_hidden_sources_stay_empty_in_cache_and_on_retry(self):
        from answer_format import send_answer as original_send_answer

        backend = make_backend(role="buyer", answers=(Answer(ANSWER, (SOURCE,)),))
        api = ContractApi()
        api.fail_rich(lambda fields: fields["rich_message"]["html"].count("Ж") == 25,
                      ApiError("sendRichMessage", 429, 0.05))
        interface = self.make_interface(backend)
        update = make_update()
        seen = []

        def capture(api_, chat_id, text, visible, **options):
            seen.append(visible)
            return original_send_answer(api_, chat_id, text, visible, **options)

        with patch("interface.send_answer", side_effect=capture):
            with self.assertRaises(ApiError):
                interface.handle(api, "bot", update)
            payload = json.loads(interface.preferences.execute(
                "SELECT payload FROM delivery_cache WHERE chat_id=42").fetchone()[0])
            self.assertEqual(payload["sources"], [])
            time.sleep(0.07)
            interface.handle(api, "bot", update)

        self.assertEqual(seen, [(), ()])
        self.assertEqual(backend.answer.call_count, 1)
        self.assertNotIn("Регламент", "".join(api.rich))
        self.assertEqual(api.plain, [])

    def test_15_legacy_cache_rows_with_string_sources_still_render(self):
        from answer_format import send_answer as original_send_answer

        backend = make_backend(role="staff", answers=(Answer("Новый ответ"),))
        api = ContractApi()
        interface = self.make_interface(backend)
        payload = {
            "text": "Старый ответ",
            "sources": ["Старый источник", "Второй источник"],
            "question_date": QUESTION_DATE,
            "reply_markup": None,
            "picture": None,
            "access_sources": [],
            "dialog": {"role": "staff", "questions": ["Вопрос"], "answer": "Старый ответ",
                       "choices": [], "sources": [], "pending": False},
        }
        interface.deliveries.prepare((42, 42), 77, "staff", payload)
        seen = []

        def capture(api_, chat_id, text, visible, **options):
            seen.append(visible)
            return original_send_answer(api_, chat_id, text, visible, **options)

        with patch("interface.send_answer", side_effect=capture):
            interface.handle(api, "bot", make_update())

        self.assertEqual(seen, [("Старый источник", "Второй источник")])
        self.assertEqual(backend.answer.call_count, 0)
        self.assertIn("Источники · Старый источник · Второй источник", api.rich[-1])

    def test_16_ocr_retry_after_beyond_ttl_keeps_pause_and_notifies_once(self):
        backend = make_backend(role="buyer")
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            api = ContractApi()
            api.fail_message(lambda fields: len(fields.get("text", "")) == 500,
                             ApiError("sendMessage", 429, 2000))
            interface = self.make_interface(backend, path)
            update = make_ocr_update()

            with patch.object(Attachment, "read", return_value={"text": OCR_TEXT}) as read:
                with patch("interface.time", return_value=1000.0), patch("dialog.time", return_value=1000.0):
                    with self.assertRaises(ApiError) as failed:
                        interface.handle(api, "bot", update)
                self.assertEqual((failed.exception.code, failed.exception.retry_after), (429, 2000))
                self.assertEqual(read.call_count, 1)
                self.assertEqual(api.plain, [OCR_TEXT[:4000]])
                self.assert_no_ocr_on_disk(path)

                queue = ChatQueue(Mock(), "bot", lambda: None, database_path=":memory:")
                self.addCleanup(queue.journal.close)
                queue._save_chat_state(interface, 42)
                fresh = self.make_interface(backend, path)
                queue._restore_chat_state(fresh, 42)

                with patch("dialog.monotonic", return_value=10**12):
                    metadata = fresh.dialog.transcript((42, 42), 10)
                    self.assertIsNotNone(metadata)
                    self.assertTrue(metadata.expired)
                    self.assertEqual(metadata.parts, ())
                    self.assertEqual(metadata.confirmed, 1)
                    self.assertEqual(metadata.retry_at, 3000.0)

                    with patch("interface.time", return_value=1901.0), \
                            patch("dialog.time", return_value=1901.0):
                        with self.assertRaises(ApiError) as early:
                            fresh.handle(api, "bot", update)
                        self.assertEqual(early.exception.code, 429)
                        self.assertEqual(early.exception.retry_after, 1099)
                    self.assertEqual(len(api.plain), 1)
                    self.assertEqual(read.call_count, 1)

                    with patch("interface.time", return_value=3000.0), \
                            patch("dialog.time", return_value=3000.0):
                        fresh.handle(api, "bot", update)
                        calls = len(api.calls)
                        fresh.handle(api, "bot", update)
                        self.assertEqual(len(api.calls), calls)

                self.assertEqual(read.call_count, 1)
                self.assertEqual(backend.answer.call_count, 0)
                self.assertEqual(len(api.plain), 2)
                self.assertEqual(len(api.plain[0]), 4000)
                self.assertEqual(api.plain[1], TRANSCRIPT_INTERRUPTED)
                self.assertNotIn("Ц", api.plain[1])
                self.assertEqual(sum(text.count("Ц") for text in api.plain), 4000)
                self.assert_no_ocr_on_disk(path)

    def test_17_delivery_cleanup_is_bounded_and_respects_retry_at(self):
        interface = self.make_interface(make_backend())
        old_ids = "chat_id BETWEEN 100 AND 339"
        with patch("dialog.time", return_value=1000.0):
            for index in range(40):
                partial = interface.deliveries.prepare((100 + index, 100 + index), 1, "buyer",
                                                       {"text": "частичный"})
                partial.finish(500 + index)
                unknown = interface.deliveries.prepare((200 + index, 200 + index), 1, "buyer",
                                                       {"text": "неизвестный"})
                unknown.unknown()
            for index in range(40):
                gate = interface.deliveries.prepare((300 + index, 300 + index), 1, "buyer",
                                                    {"text": "секрет"})
                gate.rate_limited(2000)

            with patch("dialog.time", return_value=2000.0):
                interface.deliveries.prepare((999, 999), 1, "buyer", {"text": "новый"})
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids}").fetchone(), (120,))
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids} "
                    "AND payload != '{}'").fetchone(), (120 - DELIVERY_CLEANUP_LIMIT,))
                for step in range(5):
                    interface.deliveries.prepare((1000 + step, 1000 + step), 1, "buyer",
                                                 {"text": "фон"})
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids} "
                    "AND payload != '{}'").fetchone(), (0,))
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids}").fetchone(), (120,))
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids} AND status = 'retry'"
                ).fetchone(), (40,))

            reap_at = 3000.0 + DELIVERY_TOMBSTONE_TTL + 1
            with patch("dialog.time", return_value=reap_at):
                interface.deliveries.prepare((2000, 2000), 1, "buyer", {"text": "после"})
                after_one = interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids}").fetchone()[0]
                self.assertEqual(after_one, 120 - DELIVERY_CLEANUP_LIMIT)
                for step in range(1, 5):
                    interface.deliveries.prepare((2000 + step, 2000 + step), 1, "buyer",
                                                 {"text": "после"})
                self.assertEqual(interface.preferences.execute(
                    f"SELECT COUNT(*) FROM delivery_cache WHERE {old_ids}").fetchone(), (0,))

    def test_17_prepare_keeps_expired_partial_metadata_for_late_replay(self):
        backend = make_backend(role="staff", answers=(Answer(ANSWER, (SOURCE,)), Answer("Новый ответ")))
        api = ContractApi()
        api.fail_rich(lambda fields: "footer" in fields["rich_message"]["html"],
                      ApiError("sendRichMessage", 429, 2000))
        interface = self.make_interface(backend)
        update = make_update()

        with patch("interface.time", return_value=0.0), patch("dialog.time", return_value=0.0):
            with self.assertRaises(ApiError) as failed:
                interface.handle(api, "bot", update)
            self.assertEqual((failed.exception.code, failed.exception.retry_after), (429, 2000))
        self.assertEqual(len(api.rich), 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)

        # Another chat prepares a delivery after A's retry_at but before A is replayed.
        with patch("dialog.time", return_value=2001.0):
            interface.deliveries.prepare((43, 43), 78, "buyer", {"text": "Другой чат"})
            row = interface.preferences.execute(
                "SELECT status, payload, progress FROM delivery_cache WHERE chat_id=42").fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "retry")
            self.assertEqual(row[1], "{}")
            self.assertEqual(len(json.loads(row[2])["parts"]), 1)

            # A permanent registry outage must not turn A's replay into an endless 429
            # or a regenerated answer: the preserved tombstone yields one interruption.
            backend.knowledge.registry.resolve.side_effect = RegistryError("permanent outage")
            interface.handle(api, "bot", update)
            calls = len(api.calls)
            interface.handle(api, "bot", update)
            self.assertEqual(len(api.calls), calls)

        self.assertEqual(api.plain, [DELIVERY_INTERRUPTED])
        self.assertEqual(backend.answer.call_count, 1)
        self.assertEqual(len(api.rich), 1)
        self.assertEqual(api.rich[0].count("Ж"), 5000)
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache WHERE chat_id=42").fetchone(), (0,))
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache WHERE chat_id=43").fetchone(), (1,))

    def test_17_expired_partial_delivery_not_duplicated_or_regenerated(self):
        backend = make_backend(role="buyer", answers=(Answer(ANSWER), Answer("Новый ответ")))
        api = ContractApi()
        api.fail_rich(lambda fields: fields["rich_message"]["html"].count("Ж") == 25,
                      ApiError("sendRichMessage", 429, 2000))
        interface = self.make_interface(backend)
        update = make_update()

        with patch("interface.time", return_value=1000.0), patch("dialog.time", return_value=1000.0):
            with self.assertRaises(ApiError) as failed:
                interface.handle(api, "bot", update)
            self.assertEqual((failed.exception.code, failed.exception.retry_after), (429, 2000))
            self.assertEqual(backend.answer.call_count, 1)
            self.assertEqual(len(api.rich), 1)
            self.assertEqual(api.rich[0].count("Ж"), 5000)
            progress = interface.preferences.execute(
                "SELECT payload, progress FROM delivery_cache WHERE chat_id=42").fetchone()
            self.assertIn("Ж", progress[0])
            self.assertEqual(interface.deliveries.load((42, 42), 77).retry_at, 3000.0)

            with patch("interface.time", return_value=1901.0), patch("dialog.time", return_value=1901.0):
                with self.assertRaises(ApiError) as expired:
                    interface.handle(api, "bot", update)
                self.assertEqual(expired.exception.code, 429)
                self.assertEqual(expired.exception.retry_after, 1099)
                payload, progress = interface.preferences.execute(
                    "SELECT payload, progress FROM delivery_cache WHERE chat_id=42").fetchone()
                self.assertNotIn("Ж", payload)
                self.assertEqual(len(json.loads(progress)["parts"]), 1)

            with patch("interface.time", return_value=3000.0), patch("dialog.time", return_value=3000.0):
                interface.handle(api, "bot", update)
                calls = len(api.calls)
                interface.handle(api, "bot", update)
                self.assertEqual(len(api.calls), calls)

        self.assertEqual(backend.answer.call_count, 1, "просроченный текст нельзя генерировать заново")
        self.assertEqual(len(api.rich), 1, "первая часть не должна дублироваться")
        self.assertEqual(api.rich[0].count("Ж"), 5000)
        self.assertEqual(api.plain, [DELIVERY_INTERRUPTED])
        self.assertNotIn("Ж", api.plain[0])
        self.assertEqual(interface.preferences.execute(
            "SELECT COUNT(*) FROM delivery_cache").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
