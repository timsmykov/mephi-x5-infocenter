import unittest
from unittest.mock import Mock, patch

from answer_models import AnswerModels, ModelRequestError
from dialog import DialogContext
from interface import Interface
from knowledge_backend import GBrainClient, KnowledgeError
from question_backend import NO_EVIDENCE


class RegressionTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.ui = Interface(self.backend)
        self.addCleanup(self.ui.preferences.close)
        self.key = (12, 12)
        self.previous = DialogContext("buyer", ("О доставке",), "Где?", (), ())
        self.pending = DialogContext("buyer", ("О бонусах",), "Когда?", (), ())
        self.ui.dialog.record(self.key, 1, [2], self.previous, pending=False)
        self.ui.dialog.record(self.key, 3, [4], self.pending, pending=True)

    def test_explicit_reply_wins_over_pending(self):
        self.assertEqual(self.ui.dialog.context(self.key, 2), self.previous)
        self.assertIsNone(self.ui.dialog.context(self.key, 99))

    def test_start_resets_pending(self):
        self.ui.handle(Mock(), "bot", {"message": {"chat": {"type": "private", "id": 12},
                                                   "from": {"id": 12}, "text": "/start"}})
        self.assertIsNone(self.ui.dialog.context(self.key, None))

    def test_malformed_decision_is_handled_as_model_failure(self):
        model = AnswerModels("test")
        card = {"id": "test", "answer": "ответ", "condition": "условие"}
        with patch.object(model, "request", return_value=({"answers": []}, {})):
            with self.assertRaises(ModelRequestError):
                model.choose_faq("вопрос", [card])

    def test_expired_mcp_session_reinitializes_once(self):
        client = GBrainClient("https://example.test", "test")
        client.initialized = True
        client.session = "expired"
        with patch.object(client, "send", side_effect=[KnowledgeError("http_404"),
                          {"protocolVersion": "2025-03-26"}, None, {"structuredContent": []}]) as send:
            self.assertEqual(client.call("query", {}), [])
            self.assertIsNone(client.session)
            self.assertEqual(send.call_count, 4)

    def test_attachment_does_not_open_role_menu(self):
        api = Mock()
        self.ui.handle(api, "bot", {"message": {"chat": {"type": "private", "id": 12},
                                               "from": {"id": 12}, "message_id": 5,
                                               "document": {"file_id": "doc", "mime_type": "audio/mp3"}}})
        self.assertIn("PDF", str(api.call.call_args))
        api.download.assert_not_called()


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        from question_backend import QuestionBackend
        self.knowledge = Mock()
        self.knowledge.search.return_value = [
            {"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Правило"},
        ]
        self.knowledge.open.side_effect = lambda update, slug: {
            "source_id": "test", "slug": slug, "type": "note",
            "compiled_truth": (
                "При расхождении более 50 рублей проводится внеплановая сверка с использованием видеозаписи.\n"
                "1.  **Расхождение по кассе > 500 рублей:**\n"
                "    *   Уведомление управляющего магазином.\n"
                "    *   Создание заявки в службу внутреннего аудита с приоритетом «Высокий»."
            )
        } if slug == "x5-1129-whole" else None
        self.models = Mock()
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Составьте акт.", "sources": ["one#1"]}, {}
        )
        self.backend = QuestionBackend(self.knowledge, self.models)

    def test_strict_thresholds_and_citations(self):
        for amount in (30, 50, 60, 500, 600):
            with self.subTest(amount=amount):
                answer = self.backend.answer({}, f"Недостача {amount} рублей при передаче смены.")
                self.assertEqual("видеозаписи" in answer.text, amount > 50)
                self.assertEqual("аудита" in answer.text, amount > 500)
                self.assertEqual([s.slug for s in answer.sources], ["x5-1129-whole"])
        self.models.choose_faq.assert_not_called()
        self.models.generate.assert_not_called()

    def test_grouped_amount(self):
        answer = self.backend.answer({}, "При пересменке недостача 1 000 рублей.")
        self.assertIn("аудита", answer.text)

    def test_no_supplement_when_source_unavailable_or_historical(self):
        self.knowledge.open.side_effect = None
        for page in (None, {"type": "historical_edition", "slug": "x5-1129-whole"}):
            with self.subTest(page=page):
                self.knowledge.open.return_value = page
                answer = self.backend.answer({}, "Недостача 600 рублей при пересменке в праздник.")
                self.assertEqual(answer.kind, "no_evidence")
                self.assertEqual(answer.text, NO_EVIDENCE)
                self.assertNotIn("Составьте акт.", answer.text)
                self.assertEqual(answer.sources, ())
        self.models.generate.assert_not_called()

    def test_quantity_question_bypasses_generic_faq(self):
        self.backend.answer({}, "Сколько бонусов начисляется за покупку алкоголя?")
        self.models.choose_faq.assert_not_called()
        self.models.generate.assert_called_once()
