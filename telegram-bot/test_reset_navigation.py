"""Navigation after the «Новый вопрос» reset must match the home screen."""
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from dialog import DialogContext
from interface import Interface
from knowledge_backend import ReaderRegistry

DOCS = "https://docs.example.test/app"


class ResetNavigationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = sqlite3.connect(tmp.name + "/roles")
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE telegram_assignments(telegram_user_id, role, revoked_at, expires_at)"
        )
        self.db.executemany(
            "INSERT INTO telegram_assignments VALUES (?, ?, NULL, NULL)",
            [(42, "management"), (43, "staff"), (44, "buyer")],
        )
        self.db.commit()
        knowledge = Mock()
        self.registry = knowledge.registry = ReaderRegistry(tmp.name + "/roles")
        self.addCleanup(self.registry.modes.close)
        self.ui = Interface(Mock(knowledge=knowledge))
        self.addCleanup(self.ui.preferences.close)

    def callback(self, data, user_id=42):
        return {
            "callback_query": {
                "id": "callback-1",
                "data": data,
                "from": {"id": user_id},
                "message": {
                    "chat": {"id": user_id, "type": "private"},
                    "message_id": 21,
                },
            }
        }

    def click(self, data, user_id=42):
        api = Mock()
        self.ui.handle(api, "bot", self.callback(data, user_id))
        return api

    @staticmethod
    def fields(api):
        method, fields = api.call.call_args.args
        assert method == "editMessageText", method
        return fields

    @staticmethod
    def buttons(api):
        return [
            (button["text"], button.get("callback_data"), button.get("web_app"))
            for row in ResetNavigationTests.fields(api)["reply_markup"]["inline_keyboard"]
            for button in row
        ]

    def assert_new_question_matches_home(self, user_id=42):
        home = self.click("home", user_id)
        fresh = self.click("new_question", user_id)
        self.assertEqual(self.fields(fresh)["text"], self.fields(home)["text"])
        self.assertEqual(self.fields(fresh)["reply_markup"], self.fields(home)["reply_markup"])
        return fresh

    def test_manager_keeps_role_switch_and_docs_buttons_after_new_question(self):
        with patch("interface.DOCS_URL", DOCS), patch("docs_api.DOCS_URL", DOCS):
            api = self.assert_new_question_matches_home(42)
        buttons = self.buttons(api)
        self.assertIn(("Сменить роль · Менеджер", "simulate:menu", None), buttons)
        self.assertIn(("База знаний", None, {"url": DOCS}), buttons)

    def test_manager_keeps_role_switch_without_docs_button_when_disabled(self):
        with patch("interface.DOCS_URL", ""), patch("docs_api.DOCS_URL", ""):
            api = self.assert_new_question_matches_home(42)
        buttons = self.buttons(api)
        self.assertIn(("Сменить роль · Менеджер", "simulate:menu", None), buttons)
        self.assertNotIn("База знаний", [text for text, _, _ in buttons])

    def test_buyer_staff_and_revoked_role_do_not_get_role_switch(self):
        with patch("interface.DOCS_URL", DOCS), patch("docs_api.DOCS_URL", DOCS):
            for user_id, expected_role in ((44, "buyer"), (43, "staff")):
                with self.subTest(user=user_id, role=expected_role):
                    api = self.assert_new_question_matches_home(user_id)
                    buttons = self.buttons(api)
                    self.assertNotIn("simulate:menu", [data for _, data, _ in buttons])
                    self.assertFalse(any(text.startswith("Сменить роль") for text, _, _ in buttons))
                    self.assertIn(("База знаний", None, {"url": DOCS}), buttons)
                    update = self.callback("new_question", user_id)
                    self.assertEqual(self.registry.resolve(update), expected_role)

            self.db.execute("UPDATE telegram_assignments SET revoked_at=1 WHERE telegram_user_id=42")
            self.db.commit()
            api = self.assert_new_question_matches_home(42)
            buttons = self.buttons(api)
            self.assertNotIn("simulate:menu", [data for _, data, _ in buttons])
            self.assertFalse(any(text.startswith("Сменить роль") for text, _, _ in buttons))
            self.assertEqual(self.registry.resolve(self.callback("new_question", 42)), "buyer")

    def test_new_question_preserves_pending_reset_role_and_reply_history(self):
        key = (42, 42)
        previous = DialogContext("buyer", ("О доставке",), "Где?", (), ())
        pending = DialogContext("buyer", ("О бонусах",), "Когда?", (), ())
        self.ui.dialog.record(key, 1, [2], previous, pending=False)
        self.ui.dialog.record(key, 3, [4], pending, pending=True)

        self.click("simulate:buyer", 42)
        self.assertEqual(self.registry.resolve(self.callback("home", 42)), "buyer")
        self.ui.roles[42] = "director"
        self.ui.dialog.record(key, 5, [6], pending, pending=True)

        with patch("interface.DOCS_URL", DOCS), patch("docs_api.DOCS_URL", DOCS):
            api = self.click("new_question", 42)

        self.assertIsNone(self.ui.dialog.context(key, None))
        self.assertEqual(self.ui.dialog.context(key, 2), previous)
        self.assertNotIn(42, self.ui.roles)
        self.assertEqual(self.registry.resolve(self.callback("new_question", 42)), "buyer")
        self.assertIn(("Сменить роль · Покупатель", "simulate:menu", None), self.buttons(api))


if __name__ == "__main__":
    unittest.main()
