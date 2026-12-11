import json
import unittest
from unittest.mock import patch

from answer_models import AnswerModels, ModelRequestError

from interface import Interface, ROLES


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
    def test_api_budget_and_rich_text_limit(self):
        models = AnswerModels("test")
        evidence = [{"id": "test-source", "text": "Allowed content"}]
        for length in (5000, 5001):
            with self.subTest(length=length):
                answer = {"kind": "answer", "answer": "а" * length, "sources": ["test-source"]}
                response = {
                    "status": "completed",
                    "reasoning": {"effort": "max"},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(answer)}]}],
                }
                with patch.object(models, "request", return_value=(response, {})) as request:
                    if length == 5000:
                        self.assertEqual(models.generate("Question", evidence)[0], answer)
                    else:
                        with self.assertRaisesRegex(ModelRequestError, "Rich Message text budget"):
                            models.generate("Question", evidence)
                endpoint, payload = request.call_args.args
                self.assertEqual(endpoint, "responses")
                self.assertEqual(payload["max_output_tokens"], 24576)
                self.assertEqual(payload["text"]["format"]["schema"]["properties"]["answer"]["maxLength"], 5000)


if __name__ == "__main__":
    unittest.main()
