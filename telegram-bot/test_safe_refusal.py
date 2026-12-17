import json
import unittest
from unittest.mock import Mock, patch

from answer_models import AnswerModels, ModelRequestError, grounded_preview
from interface import Interface
from question_backend import Answer, NO_EVIDENCE, QuestionBackend


class SafeRefusalTests(unittest.TestCase):
    def setUp(self):
        self.question = "Можно ли вернуть товар без чека?"
        self.advice = "Возврат разрешён без проверки товара."
        self.other_advice = "Другой выдуманный совет."
        self.hours_row = {
            "slug": "hours", "title": "Часы работы магазина", "source_id": "test",
            "chunk_id": 1, "chunk_text": "Часы работы магазина: с 9:00 до 21:00.",
        }
        self.returns_row = {
            "slug": "returns", "title": "Правила возврата", "source_id": "test",
            "chunk_id": 2, "chunk_text": "Возврат возможен при наличии чека.",
        }
        self.knowledge = Mock()
        self.knowledge.source_id = "test"
        self.knowledge.registry.resolve.return_value = "buyer"
        self.knowledge.search.return_value = [self.hours_row]
        self.knowledge.open.return_value = None
        self.knowledge.open_chunk.return_value = None
        self.models = Mock()
        self.models.choose_faq.return_value = (None, None)
        self.models.generate.return_value = (self.model_result(), {})
        self.backend = QuestionBackend(self.knowledge, self.models)

    def model_result(self, **overrides):
        result = {
            "kind": "no_evidence", "sources": [], "choices": [],
            "search_query": "", "answer": self.advice,
        }
        result.update(overrides)
        return result

    @staticmethod
    def streaming_request(test, model_result):
        payload = json.dumps(model_result, ensure_ascii=False)
        response = {
            "status": "completed",
            "reasoning": {"effort": "high"},
            "output": [{"content": [{"type": "output_text", "text": payload}]}],
        }
        stats = {
            "model": "gpt-6-luna",
            "usage": {"output_tokens": 100,
                      "output_tokens_details": {"reasoning_tokens": 40}},
        }

        def fake_request(endpoint, request_payload, *, on_text=None):
            test.assertEqual(endpoint, "responses")
            test.assertIsNotNone(on_text)
            for boundary in (40, 80, len(payload)):
                on_text(payload[:boundary])
            return response, stats

        return fake_request

    def test_no_evidence_without_sources_returns_neutral_constant(self):
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer, Answer(NO_EVIDENCE, (), "no_evidence", ()))
        self.assertNotIn(self.advice, answer.text)
        self.knowledge.search.assert_called_once_with({}, self.question, types=["note"])
        self.models.generate.assert_called_once()
        self.assertTrue(self.models.generate.call_args.kwargs["allow_followup"])

    def test_no_evidence_with_source_preserves_confirmed_part(self):
        partial = ("Возврат возможен при наличии чека.\n\n"
                   "Не удалось подтвердить: срок возврата.")
        self.models.generate.return_value = (
            self.model_result(sources=["hours#1"], answer=partial), {},
        )
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.kind, "no_evidence")
        self.assertEqual(answer.text, partial)
        self.assertNotIn(self.advice, answer.text)
        self.assertEqual([(ref.slug, ref.chunk_id) for ref in answer.sources],
                         [("hours", 1)])

    def test_grounded_preview_never_exposes_no_evidence_advice(self):
        payload = json.dumps(self.model_result(), ensure_ascii=False)
        allowed = {"hours#1"}
        self.assertEqual(grounded_preview(payload, allowed), "")
        for length in range(len(payload) + 1):
            self.assertEqual(grounded_preview(payload[:length], allowed), "",
                             payload[:length])

    def test_answer_models_accepts_payload_and_preview_stays_empty(self):
        models = AnswerModels("test")
        model_result = self.model_result()
        preview_values = []
        evidence = [{"id": "hours#1", "text": self.hours_row["chunk_text"]}]
        with patch.object(models, "request",
                          side_effect=self.streaming_request(self, model_result)):
            result, _ = models.generate(
                self.question, evidence, effort="high", budget=12000,
                allow_followup=True, on_preview=preview_values.append,
            )
        self.assertEqual(result, model_result)
        self.assertTrue(preview_values)
        self.assertEqual(set(preview_values), {""})
        self.assertNotIn(self.advice, "".join(preview_values))

    def test_interface_message_history_and_support_stay_safe_for_all_roles(self):
        for role in ("buyer", "staff", "management"):
            with self.subTest(role=role):
                self.knowledge.registry.resolve.return_value = role
                models = AnswerModels("test")
                model_result = self.model_result()
                backend = QuestionBackend(self.knowledge, models)
                ui = Interface(backend)
                self.addCleanup(ui.preferences.close)
                api = Mock()

                def api_call(method, fields, **kwargs):
                    if method == "sendRichMessage":
                        return {"message_id": 26}
                    return True

                api.call.side_effect = api_call
                event = {"message": {
                    "chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                    "message_id": 100, "text": self.question,
                }}
                with patch.object(models, "request",
                                  side_effect=self.streaming_request(self, model_result)):
                    ui.handle(api, "bot", event)

                calls = api.call.call_args_list
                self.assertTrue(calls)
                self.assertNotIn(self.advice, str(calls))
                rich_calls = [call for call in calls if call.args[0] == "sendRichMessage"]
                self.assertEqual(len(rich_calls), 1)
                fields = rich_calls[0].args[1]
                html = fields["rich_message"]["html"]
                self.assertIn(NO_EVIDENCE, html)
                self.assertNotIn(self.advice, html)
                buttons = [button for row in fields["reply_markup"]["inline_keyboard"]
                           for button in row]
                self.assertIn("Обратиться в поддержку", [button["text"] for button in buttons])
                self.assertTrue(any(button["callback_data"].startswith("support:")
                                    for button in buttons))

                context = ui.dialog.context((42, 42), 26)
                self.assertIsNotNone(context)
                self.assertEqual(context.role, role)
                self.assertEqual(context.answer, NO_EVIDENCE)
                self.assertEqual(context.choices, ())
                self.assertEqual(context.sources, ())
                self.assertEqual(context.questions, (self.question,))
                serialized = [row[0] for row in ui.preferences.execute(
                    "SELECT context FROM dialog_turns").fetchall()]
                self.assertTrue(serialized)
                for row in serialized:
                    self.assertNotIn(self.advice, row)
                    self.assertIn(NO_EVIDENCE, row)

    def test_followup_no_evidence_is_neutral_and_does_not_leak(self):
        self.knowledge.search.side_effect = [
            [self.hours_row], [self.hours_row, self.returns_row],
        ]
        self.models.generate.side_effect = [
            (self.model_result(search_query="Возврат товара"), {}),
            (self.model_result(answer=self.other_advice), {}),
        ]
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer, Answer(NO_EVIDENCE, (), "no_evidence", ()))
        self.assertNotIn(self.advice, answer.text)
        self.assertNotIn(self.other_advice, answer.text)
        self.knowledge.search.assert_called()
        self.assertEqual(self.knowledge.search.call_count, 2)
        self.assertEqual(self.models.generate.call_count, 2)
        second_call = self.models.generate.call_args_list[1]
        self.assertNotIn("allow_followup", second_call.kwargs)
        self.assertEqual([row["id"] for row in second_call.args[1]],
                         ["hours#1", "returns#2"])

    def test_followup_grounded_partial_answer_keeps_source(self):
        self.knowledge.search.side_effect = [
            [self.hours_row], [self.hours_row, self.returns_row],
        ]
        partial = ("Возврат возможен при наличии чека.\n\n"
                   "Не удалось подтвердить: срок возврата.")
        self.models.generate.side_effect = [
            (self.model_result(search_query="Правила возврата"), {}),
            ({"kind": "answer", "sources": ["returns#2"], "choices": [],
              "answer": partial, "search_query": ""}, {}),
        ]
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.kind, "answer")
        self.assertEqual(answer.text, partial)
        self.assertNotIn(self.advice, answer.text)
        self.assertEqual([(ref.source_id, ref.slug, ref.chunk_id, ref.title)
                          for ref in answer.sources],
                         [("test", "returns", 2, "Правила возврата")])

    def test_followup_failure_keeps_neutral_refusal(self):
        self.knowledge.search.side_effect = [
            [self.hours_row], [self.hours_row, self.returns_row],
        ]
        self.models.generate.side_effect = [
            (self.model_result(search_query="Возврат товара"), {}),
            ModelRequestError("unavailable"),
        ]
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer, Answer(NO_EVIDENCE, (), "no_evidence", ()))
        self.assertEqual(self.models.generate.call_count, 2)

    def test_ordinary_answer_and_clarify_are_unchanged(self):
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Возврат возможен при наличии чека.",
             "sources": ["hours#1"], "choices": [], "search_query": ""}, {},
        )
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.kind, "answer")
        self.assertEqual(answer.text, "Возврат возможен при наличии чека.")
        self.assertEqual([ref.slug for ref in answer.sources], ["hours"])

        self.models.generate.return_value = (
            {"kind": "clarify", "answer": "Уточните, что именно вернуть?",
             "sources": [], "choices": ["Товар", "Упаковка"], "search_query": ""}, {},
        )
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.kind, "clarify")
        self.assertEqual(answer.text, "Уточните, что именно вернуть?")
        self.assertEqual(answer.choices, ("Товар", "Упаковка"))
        self.assertEqual(answer.sources, ())

    def test_empty_evidence_uses_safe_constant_without_model_call(self):
        self.knowledge.search.return_value = []
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer, Answer(NO_EVIDENCE, (), "no_evidence", ()))
        self.models.generate.assert_not_called()

    def test_cash_protection_bypasses_generic_model_and_keeps_refusal(self):
        answer = self.backend.answer({}, "Недостача 600 рублей при пересменке.")
        self.assertEqual(answer, Answer(NO_EVIDENCE, (), "no_evidence", ()))
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()
        self.knowledge.search.assert_not_called()

    def test_cash_confirmed_rules_still_answer_with_citation(self):
        source_text = (
            "При расхождении более 50 рублей проводится внеплановая сверка с использованием видеозаписи.\n"
            "1.  **Расхождение по кассе > 500 рублей:**\n"
            "    *   Уведомление управляющего магазином.\n"
            "    *   Создание заявки в службу внутреннего аудита с приоритетом «Высокий»."
        )
        self.knowledge.open.side_effect = lambda update, slug: {
            "source_id": "test", "slug": slug, "type": "note", "compiled_truth": source_text,
        } if slug == "x5-1129-whole" else None
        answer = self.backend.answer({}, "Недостача 600 рублей при пересменке.")
        self.assertEqual(answer.kind, "answer")
        self.assertIn("видеозаписи", answer.text)
        self.assertIn("аудита", answer.text)
        self.assertEqual([ref.slug for ref in answer.sources], ["x5-1129-whole"])
        self.models.generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
