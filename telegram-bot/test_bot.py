import json
import unittest
from unittest.mock import Mock, patch

from answer_models import AnswerModels, ModelRequestError

from interface import Interface, ROLES
from question_backend import QuestionBackend
from telegram_api import ApiError


class BotTests(unittest.TestCase):
    def test_role_menus_and_all_nine_topics(self):
        ui = Interface()
        for role_id, role in ROLES.items():
            text, buttons = ui.callback_page("role:" + role_id, 42)
            self.assertIn(role.label, text)
            self.assertEqual(len(buttons), 4)
            for topic in role.topics:
                text, _ = ui.callback_page(f"topic:{role_id}:{topic.key}", 42)
                self.assertIn(topic.questions[0], text)
                self.assertIn(topic.questions[1], text)
            _, roles = ui.callback_page("roles", 42)
            self.assertEqual(len(roles), 3)
            self.assertNotIn(42, ui.roles)

class AnswerLengthTests(unittest.TestCase):
    def test_api_budget_and_visible_token_limit(self):
        models = AnswerModels("test")
        evidence = [{"id": "test-source", "text": "Allowed content"}]
        for tokens in (5000, 5001):
            with self.subTest(tokens=tokens):
                answer = {"kind": "answer", "answer": "Текст", "sources": ["test-source"]}
                response = {
                    "status": "completed",
                    "reasoning": {"effort": "max"},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(answer)}]}],
                }
                stats = {"usage": {"output_tokens": tokens + 7500,
                                   "output_tokens_details": {"reasoning_tokens": 7500}}}
                with patch.object(models, "request", return_value=(response, stats)) as request:
                    if tokens == 5000:
                        self.assertEqual(models.generate("Question", evidence)[0], answer)
                    else:
                        with self.assertRaisesRegex(ModelRequestError, "visible token budget"):
                            models.generate("Question", evidence)
                endpoint, payload = request.call_args.args
                self.assertEqual(endpoint, "responses")
                self.assertEqual(payload["max_output_tokens"], 24576)

    def test_faq_probability_without_a_matching_card(self):
        models = AnswerModels("test")
        card = {"id": "pickup", "answer": "В зоне выдачи", "condition": "Оплата подтверждена"}
        data = {"answers": [{"name": "faq", "type": "choice", "choice": "pickup",
                             "probabilities": [{"value": "pickup", "probability": 0.59}]}]}
        with patch.object(models, "request", return_value=(data, {})):
            self.assertIsNone(models.choose_faq("Вопрос", [card], minimum_probability=0.60)[0])
            self.assertEqual(models.choose_faq("Вопрос", [card], minimum_probability=0.59)[0], card)


class TelegramAnswerTests(unittest.TestCase):
    def test_private_question_uses_backend_and_renders_safely(self):
        backend = Mock()
        backend.answer.return_value = ("Режим <обычный>", ["Регламент"])
        api = Mock()
        ui = Interface(backend)
        ui.callback_page("role:director", 42)
        update = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "Что с РЦ?"}}
        ui.handle(api, "bot", update)
        backend.answer.assert_called_once_with(update, "Что с РЦ?")
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("&lt;обычный&gt;", fields["rich_message"]["html"])
        self.assertIn("Регламент", fields["rich_message"]["html"])

    def test_rich_error_falls_back_to_plain_text(self):
        backend = Mock()
        backend.answer.return_value = ("Ответ", [])
        api = Mock()
        api.call.side_effect = [ApiError("sendRichMessage", 400), None]
        Interface(backend).handle(api, "bot", {
            "message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "Вопрос"}
        })
        self.assertEqual(api.call.call_args.args, ("sendMessage", {"chat_id": 42, "text": "Ответ"}))

    def test_timing_out_at_the_initial_budget_retries_with_high_effort(self):
        knowledge = Mock()
        knowledge.search.return_value = [{"slug": "one", "title": "Источник", "chunk_id": 1, "chunk_text": "Данные"}]
        models = Mock()
        models.choose_faq.return_value = (None, None)
        models.generate.side_effect = [
            ModelRequestError("responses: incomplete response", reason="max_output_tokens"),
            ({"answer": "Ответ", "sources": ["one#1"]}, {}),
        ]
        self.assertEqual(QuestionBackend(knowledge, models).answer({}, "Вопрос"), ("Ответ", ["Источник"]))
        self.assertEqual(models.generate.call_args.kwargs, {"effort": "high", "budget": 12000})


if __name__ == "__main__":
    unittest.main()
