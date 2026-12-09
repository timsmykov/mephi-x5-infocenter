import json
from email import policy
from email.parser import BytesParser
from html import unescape
import re
import unittest
from unittest.mock import Mock

from interface import Interface, ROLES
from rich_message import plain_parts, send_demo
from telegram_api import ApiError, encode_request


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

    def test_rich_command_uses_native_message_and_multipart(self):
        api = Mock()
        Interface().handle(api, "demo", {"message": {
            "chat": {"type": "private", "id": 42}, "text": "/rich",
        }})
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        rich = fields["rich_message"]
        self.assertIn("<table>", rich["html"])
        self.assertIn("<tg-math-block>", rich["html"])
        self.assertIn('src="tg://photo?id=page1"', rich["html"])
        self.assertIn('src="tg://photo?id=page2"', rich["html"])
        self.assertEqual(len(rich["media"]), 2)
        self.assertEqual(rich["media"][0]["media"]["media"], "attach://document_page_1")
        data, content_type = encode_request(fields, api.call.call_args.kwargs["uploads"])
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + data
        )
        parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
        self.assertEqual(json.loads(parts["rich_message"].get_payload(decode=True)), rich)
        for number in (1, 2):
            part = parts[f"document_page_{number}"]
            self.assertEqual(part.get_content_type(), "image/png")
            self.assertTrue(part.get_payload(decode=True).startswith(b"\x89PNG"))

    def test_long_command_is_one_rich_message_and_fallback_stays_bounded(self):
        api = Mock()
        Interface().handle(api, "demo", {"message": {
            "chat": {"type": "private", "id": 42}, "text": "/rich long",
        }})
        api.call.assert_called_once()
        raw = api.call.call_args.args[1]["rich_message"]["html"]
        text = unescape(re.sub(r"<[^>]*>", "", raw))
        self.assertGreater(len(text), 4096)
        self.assertLessEqual(len(text), 5000)
        self.assertIn("Конец учебного приложения", text)
        api = Mock()
        api.call.side_effect = [ApiError("sendRichMessage", 400), {}, {}]
        send_demo(api, 42, long=True)
        fallback = [call.args[1]["text"] for call in api.call.call_args_list[1:]]
        self.assertEqual(len(fallback), 2)
        self.assertTrue(all(0 < len(part) <= 4096 for part in fallback))
        self.assertTrue(fallback[-1].endswith("Конец учебного приложения"))
        self.assertTrue(all(len(part) <= 4096 for part in plain_parts("я" * 6500)))

    def test_confirmed_rejection_sends_plain_text(self):
        for code in (400, 404):
            with self.subTest(code=code):
                api = Mock()
                api.call.side_effect = [ApiError("sendRichMessage", code), {}]
                send_demo(api, 42)
                self.assertEqual([call.args[0] for call in api.call.call_args_list],
                                 ["sendRichMessage", "sendMessage"])

    def test_unknown_delivery_does_not_repeat(self):
        for code in (None, 503):
            with self.subTest(code=code):
                api = Mock()
                api.call.side_effect = ApiError("sendRichMessage", code)
                with self.assertLogs(level="WARNING"):
                    send_demo(api, 42)
                self.assertEqual(api.call.call_count, 1)
        api = Mock()
        api.call.side_effect = [ApiError("sendRichMessage", 400), ApiError("sendMessage", 503)]
        with self.assertLogs(level="WARNING"):
            send_demo(api, 42)
        self.assertEqual(api.call.call_count, 2)


if __name__ == "__main__":
    unittest.main()
