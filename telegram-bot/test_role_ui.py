import os
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from interface import Interface
from knowledge_backend import ReaderRegistry
from question_backend import Answer
from telegram_api import ApiError


class FakeTelegram:
    """Minimal Telegram API double that records outgoing calls."""

    next_message_id = 100

    def __init__(self, fail_rich=False):
        self.calls = []
        self.fail_rich = fail_rich

    def call(self, method, fields, **options):
        self.calls.append((method, fields, options))
        if self.fail_rich and method == "sendRichMessage":
            raise ApiError(method, 400)
        if method in ("sendMessage", "sendRichMessage"):
            FakeTelegram.next_message_id += 1
            return {"message_id": FakeTelegram.next_message_id}
        return True


class RoleInterfaceTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.assignments = os.path.join(temp.name, "assignments.sqlite")
        with sqlite3.connect(self.assignments) as db:
            db.execute(
                "CREATE TABLE telegram_assignments("
                "telegram_user_id, role, revoked_at, expires_at)"
            )
            db.executemany(
                "INSERT INTO telegram_assignments VALUES (?, ?, ?, ?)",
                [
                    (42, "management", None, None),
                    (43, "staff", None, None),
                    (44, "buyer", None, None),
                    (45, "management", 1, None),
                ],
            )
        self.registry = ReaderRegistry(self.assignments)
        self.addCleanup(self.registry.modes.close)
        self.knowledge = Mock(registry=self.registry)
        self.backend = Mock(knowledge=self.knowledge)
        self.backend.answer.return_value = Answer("Ответ модели")
        self.ui = Interface(self.backend)
        self.addCleanup(self.ui.preferences.close)
        self.api = FakeTelegram()

    @staticmethod
    def buttons(fields):
        keyboard = fields.get("reply_markup", {}).get("inline_keyboard", [])
        return [
            (button.get("text"), button.get("callback_data"))
            for row in keyboard for button in row
        ]

    def update_for(self, uid, text=None, message_id=1):
        message = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid},
            "message_id": message_id,
        }
        if text is not None:
            message["text"] = text
        return {"message": message}

    def callback_for(self, uid, data, message_id=7):
        return {
            "callback_query": {
                "id": "callback",
                "data": data,
                "from": {"id": uid},
                "message": {
                    "chat": {"id": uid, "type": "private"},
                    "message_id": message_id,
                },
            }
        }

    def send(self, uid, text, message_id=1):
        self.ui.handle(self.api, "bot", self.update_for(uid, text, message_id))
        return self.api.calls[-1]

    def click(self, uid, data, message_id=7):
        self.ui.handle(self.api, "bot", self.callback_for(uid, data, message_id))
        return self.api.calls[-1]

    def test_role_command_has_real_newlines_and_accurate_help(self):
        method, fields, _ = self.send(42, "/role")
        self.assertEqual(method, "sendMessage")
        text = fields["text"]
        self.assertNotIn("\\n", text)
        self.assertIn("\n", text)
        self.assertIn("/role открывает список", text)
        self.assertIn("Примеры", text)
        self.assertIn("не меняет роль", text)
        self.assertIn("доступ", text)
        self.assertIn("как менеджер", text)
        self.assertNotIn("Вернуться к роли менеджера", text)

        buttons = self.buttons(fields)
        self.assertIn(("✓ Менеджер", "simulate:management"), buttons)
        self.assertIn(("Покупатель", "simulate:buyer"), buttons)
        self.assertIn(("Сотрудник", "simulate:staff"), buttons)
        self.assertNotIn("Вернуться к роли менеджера", [label for label, _ in buttons])

    def test_demo_mode_offers_return_button_and_restores_role(self):
        method, fields, _ = self.click(42, "simulate:buyer")
        self.assertEqual(method, "editMessageText")
        text = fields["text"]
        self.assertNotIn("\\n", text)
        self.assertIn("\n", text)
        self.assertIn("как покупатель", text)
        buttons = self.buttons(fields)
        self.assertIn(("Вернуться к роли менеджера", "simulate:management"), buttons)
        self.assertIn(("✓ Покупатель", "simulate:buyer"), buttons)

        update = self.update_for(42)
        self.assertEqual(self.registry.resolve(update), "buyer")
        self.assertEqual(self.registry.assigned(update), "management")

        _, fields, _ = self.send(42, "/role")
        self.assertIn("как покупатель", fields["text"])
        self.assertIn(
            ("Вернуться к роли менеджера", "simulate:management"),
            self.buttons(fields),
        )

        method, fields, _ = self.click(42, "simulate:management")
        self.assertEqual(method, "editMessageText")
        text = fields["text"]
        self.assertIn("Роль менеджера восстановлена.", text)
        self.assertIn("как менеджер", text)
        self.assertEqual(self.registry.resolve(update), "management")
        self.assertNotIn("Вернуться к роли менеджера", text)
        buttons = self.buttons(fields)
        self.assertNotIn("Вернуться к роли менеджера", [label for label, _ in buttons])
        self.assertIn(("✓ Менеджер", "simulate:management"), buttons)

    def test_answer_prefix_has_real_newlines_and_restores_manager_mode(self):
        self.click(42, "simulate:buyer")
        with self.ui.preferences:
            self.ui.preferences.execute(
                "INSERT OR REPLACE INTO preferences VALUES (42, 0, 1)"
            )
        self.api = FakeTelegram(fail_rich=True)
        self.ui.handle(self.api, "bot", self.update_for(42, "Вопрос?", 21))
        method, fields, _ = self.api.calls[-1]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(fields["text"], "Режим проверки · Покупатель\n\nОтвет модели")
        self.assertNotIn("\\n", fields["text"])
        self.assertIn(("Сменить роль", "simulate:menu"), self.buttons(fields))

        self.click(42, "simulate:management")
        self.backend.answer.return_value = Answer("Ответ менеджера")
        self.api = FakeTelegram(fail_rich=True)
        self.ui.handle(self.api, "bot", self.update_for(42, "Ещё вопрос?", 23))
        method, fields, _ = self.api.calls[-1]
        self.assertEqual(method, "sendMessage")
        self.assertEqual(fields["text"], "Ответ менеджера")
        self.assertNotIn("Сменить роль", str(self.buttons(fields)))

    def test_other_roles_cannot_switch_or_restore_manager_role(self):
        cases = ((43, "staff"), (44, "buyer"), (45, "buyer"))
        for uid, expected in cases:
            with self.subTest(uid=uid):
                update = self.update_for(uid)
                method, fields, _ = self.send(uid, "/role", 30 + uid)
                self.assertEqual(method, "sendMessage")
                self.assertIn("только менеджер", fields["text"])
                self.assertNotIn("Вернуться к роли менеджера", fields["text"])
                self.assertFalse(
                    any(
                        str(data).startswith("simulate:")
                        for _, data in self.buttons(fields)
                    )
                )
                self.assertEqual(self.registry.resolve(update), expected)

                for forged in ("simulate:management", "simulate:buyer", "simulate:staff"):
                    method, fields, _ = self.click(uid, forged, 50 + uid)
                    self.assertEqual(method, "editMessageText")
                    self.assertIn("только менеджер", fields["text"])
                    self.assertNotIn("Вернуться к роли менеджера", fields["text"])
                    self.assertFalse(
                        any(
                            str(data).startswith("simulate:")
                            for _, data in self.buttons(fields)
                        )
                    )
                    self.assertEqual(self.registry.resolve(update), expected)
        self.assertEqual(self.registry.resolve(self.update_for(42)), "management")

    def test_example_selection_does_not_change_access_role(self):
        staff_update = self.update_for(43)
        self.assertEqual(self.registry.resolve(staff_update), "staff")
        self.click(43, "role:director")
        self.assertEqual(self.ui.roles[43], "director")
        self.assertEqual(self.registry.resolve(staff_update), "staff")

        self.click(42, "simulate:buyer")
        manager_update = self.update_for(42)
        self.assertEqual(self.registry.resolve(manager_update), "buyer")
        self.click(42, "role:director")
        self.assertEqual(self.ui.roles[42], "director")
        self.assertEqual(self.registry.resolve(manager_update), "buyer")


if __name__ == "__main__":
    from unittest import main

    main()
