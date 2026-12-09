import unittest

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

if __name__ == "__main__":
    unittest.main()
