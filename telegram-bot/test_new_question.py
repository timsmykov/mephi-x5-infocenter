"""RED tests for the new-question flow and the dialog behavior it must preserve."""
import unittest
from unittest.mock import Mock, patch

from attachments import Attachment
from dialog import DialogContext
from question_backend import Answer, QuestionBackend
import test_regressions


class NewQuestionTests(unittest.TestCase):
    # RegressionTests already records an explicit reply (buyer / "О доставке")
    # and a pending clarification (buyer / "О бонусах") for chat and sender 12.
    setUp = test_regressions.RegressionTests.setUp

    def callback(self, data):
        return {
            "callback_query": {
                "id": "callback-1",
                "data": data,
                "from": {"id": 12},
                "message": {"chat": {"id": 12, "type": "private"}, "message_id": 21},
            }
        }

    def click(self, data):
        api = Mock()
        self.ui.handle(api, "bot", self.callback(data))
        return api

    def message(self, text, message_id=10, *, reply_to=None, **extra):
        message = {
            "chat": {"id": 12, "type": "private"},
            "from": {"id": 12},
            "message_id": message_id,
            "text": text,
            **extra,
        }
        if reply_to is not None:
            message["reply_to_message"] = {"message_id": reply_to}
        return {"message": message}

    @staticmethod
    def buttons(api):
        fields = api.call.call_args.args[1]
        return [
            (button["text"], button.get("callback_data"))
            for row in fields["reply_markup"]["inline_keyboard"]
            for button in row
        ]

    def test_home_callback_clears_pending_like_start(self):
        self.assertIsNotNone(self.ui.dialog.context(self.key, None))
        self.click("home")
        self.assertIsNone(self.ui.dialog.context(self.key, None))

    def test_new_question_callback_clears_pending_like_start(self):
        self.assertIsNotNone(self.ui.dialog.context(self.key, None))
        self.click("new_question")
        self.assertIsNone(self.ui.dialog.context(self.key, None))

    def test_menu_contains_new_question_button(self):
        for label, event in (("start", self.message("/start", 30)), ("home", self.callback("home"))):
            with self.subTest(menu=label):
                api = Mock()
                self.ui.handle(api, "bot", event)
                self.assertIn(("Новый вопрос", "new_question"), self.buttons(api))

    def test_reply_uses_context_only_for_matching_role(self):
        self.backend.answer.return_value = Answer("Ответ")
        api = Mock()

        self.backend.knowledge.registry.resolve.return_value = "staff"
        self.ui.handle(api, "bot", self.message("Проверить", 10, reply_to=2))
        self.assertNotIn("context", self.backend.answer.call_args.kwargs)

        self.backend.knowledge.registry.resolve.return_value = "buyer"
        self.ui.handle(api, "bot", self.message("Проверить", 11, reply_to=2))
        context = self.backend.answer.call_args.kwargs.get("context")
        self.assertIsNotNone(context)
        self.assertEqual(context.questions, ("О доставке",))

    def test_explicit_reply_to_old_branch_after_menu_reset_is_role_checked(self):
        self.backend.answer.return_value = Answer("Ответ")
        for index, action in enumerate(("home", "new_question")):
            with self.subTest(action=action):
                self.ui.dialog.record(
                    self.key, 20 + index * 2, [21 + index * 2], self.pending, pending=True,
                )
                self.assertIsNotNone(self.ui.dialog.context(self.key, None))
                self.click(action)
                self.assertIsNone(self.ui.dialog.context(self.key, None))
                self.assertEqual(self.ui.dialog.context(self.key, 2), self.previous)

                self.backend.knowledge.registry.resolve.return_value = "buyer"
                self.ui.handle(Mock(), "bot", self.message("Проверить", 30 + index * 2, reply_to=2))
                self.assertEqual(self.backend.answer.call_args.kwargs.get("context"), self.previous)

                self.backend.knowledge.registry.resolve.return_value = "staff"
                self.ui.handle(Mock(), "bot", self.message("Проверить", 31 + index * 2, reply_to=2))
                self.assertNotIn("context", self.backend.answer.call_args.kwargs)

    def test_number_choice_uses_pending_context(self):
        knowledge = Mock()
        knowledge.registry.resolve.return_value = "buyer"
        knowledge.search.return_value = [
            {"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Правило"},
        ]
        models = Mock()
        models.generate.return_value = ({"kind": "answer", "answer": "Детали", "sources": ["one#1"]}, {})
        self.ui.backend = QuestionBackend(knowledge, models)
        self.ui.dialog.record(
            self.key, 5, [6],
            DialogContext("buyer", ("Оформить возврат",), "Какой вариант?", ("По чеку", "По карте"), ()),
            pending=True,
        )

        self.ui.handle(Mock(), "bot", self.message("1", 7))

        self.assertEqual(models.generate.call_args.args[0], "По чеку")
        self.assertEqual(knowledge.search.call_args.args[1], "Оформить возврат По чеку")

    def test_attachment_does_not_use_pending_context(self):
        self.backend.answer.return_value = Answer("Ответ")
        self.backend.knowledge.registry.resolve.return_value = "buyer"
        event = {
            "message": {
                "chat": {"id": 12, "type": "private"},
                "from": {"id": 12},
                "message_id": 10,
                "caption": "Что на фото?",
                "photo": [{"file_id": "photo-1", "width": 640, "height": 480}],
            }
        }
        with patch.object(Attachment, "read", return_value={"text": "Распознанный текст"}):
            self.ui.handle(Mock(), "bot", event)

        self.backend.answer.assert_called_once()
        self.assertNotIn("context", self.backend.answer.call_args.kwargs)
        self.assertIn("Распознанный текст", self.backend.answer.call_args.args[1])

    def test_new_question_clears_pending_attachment_question(self):
        self.backend.answer.return_value = Answer("Ответ")
        self.backend.knowledge.registry.resolve.return_value = "buyer"
        api = Mock()
        api.call.return_value = {"message_id": 45}
        event = {
            "message": {
                "chat": {"id": 12, "type": "private"},
                "from": {"id": 12},
                "message_id": 10,
                "photo": [{"file_id": "photo-1", "width": 640, "height": 480}],
            }
        }
        with patch.object(Attachment, "read", return_value={"text": "Недостача 600"}):
            self.ui.handle(api, "bot", event)

        self.assertIsNotNone(self.ui.dialog.context(self.key, None))
        self.backend.answer.assert_not_called()
        self.click("new_question")
        self.assertIsNone(self.ui.dialog.context(self.key, None))


if __name__ == "__main__":
    unittest.main()
