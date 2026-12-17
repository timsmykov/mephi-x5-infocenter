import re
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from answer_format import AnswerDraft, render_body, rich_body, send_answer, source_footer, without_citations
from dialog import DialogContext
from interface import Interface
from question_backend import Answer, QuestionBackend
from source_reference import Citation
from telegram_api import ApiError


def make_interface(test, backend=None):
    ui = Interface(backend)
    test.addCleanup(ui.preferences.close)
    with ui.preferences:
        ui.preferences.execute("INSERT INTO preferences VALUES (42, 0, 1)")
    return ui


class CitationAndRangeContractTests(unittest.TestCase):
    RANGE = "Температура хранения: [2, 6] °C"

    def test_cleanup_keeps_range_and_hides_marker_and_service_citations(self):
        cleaned = without_citations(
            self.RANGE + " [[doc#7]] [1] [2](https://example.test/) [1, 2]"
        )
        self.assertIn(self.RANGE, cleaned)
        self.assertNotIn("[[doc#7]]", cleaned)
        for citation in ("[1]", "[2]", "[1, 2]", "https://example.test/"):
            self.assertNotIn(citation, cleaned)

    def test_rich_and_plain_rendering_keep_range_and_hide_marker(self):
        body = self.RANGE + " [[doc#7]]"
        for rendered in (rich_body(body), render_body(body, rich=False)):
            with self.subTest(rendered=rendered):
                self.assertIn(self.RANGE, rendered)
                self.assertNotIn("[[doc#7]]", rendered)

    def test_send_answer_rich_and_plain_fallback_keep_range(self):
        body = self.RANGE + " [[doc#7]]"
        rich_api = Mock()
        rich_api.call.return_value = {"message_id": 1}
        send_answer(rich_api, 42, body, [])
        html = rich_api.call.call_args.args[1]["rich_message"]["html"]
        self.assertIn(self.RANGE, html)
        self.assertNotIn("[[doc#7]]", html)

        plain_api = Mock()
        plain_api.call.side_effect = [ApiError("sendRichMessage", 400), None]
        send_answer(plain_api, 42, body, [])
        method, fields = plain_api.call.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertIn(self.RANGE, fields["text"])
        self.assertNotIn("[[doc#7]]", fields["text"])

    def test_preview_keeps_range_and_hides_marker(self):
        api = Mock()
        api.call.return_value = True
        draft = AnswerDraft(api, 42, 1)
        with patch("answer_format.monotonic", return_value=100.0):
            draft.preview(self.RANGE + " [[doc#7]]")
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessageDraft")
        html = fields["rich_message"]["html"]
        self.assertIn(self.RANGE, html)
        self.assertNotIn("[[doc#7]]", html)

    def test_service_url_citation_before_unit_is_hidden_in_all_paths(self):
        body = "Температура хранения: [2,6](https://synthetic.invalid) °C"
        cleaned = without_citations(body)
        self.assertNotIn("synthetic.invalid", cleaned)
        self.assertNotIn("[2,6]", cleaned)
        self.assertIn("°C", cleaned)
        self.assertEqual(
            without_citations(self.RANGE + " [2,6](https://synthetic.invalid)").rstrip(), self.RANGE
        )

        for rendered in (rich_body(body), render_body(body, rich=False)):
            with self.subTest(rendered=rendered):
                self.assertNotIn("synthetic.invalid", rendered)
                self.assertNotIn("[2,6]", rendered)
                self.assertIn("°C", rendered)

        api = Mock()
        api.call.return_value = True
        draft = AnswerDraft(api, 42, 1)
        with patch("answer_format.monotonic", return_value=100.0):
            draft.preview(body)
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessageDraft")
        html = fields["rich_message"]["html"]
        self.assertNotIn("synthetic.invalid", html)
        self.assertNotIn("[2,6]", html)
        self.assertIn("°C", html)

        rich_api = Mock()
        rich_api.call.return_value = {"message_id": 1}
        send_answer(rich_api, 42, body, [])
        html = rich_api.call.call_args.args[1]["rich_message"]["html"]
        self.assertNotIn("synthetic.invalid", html)
        self.assertNotIn("[2,6]", html)
        self.assertIn("°C", html)

        plain_api = Mock()
        plain_api.call.side_effect = [ApiError("sendRichMessage", 400), None]
        send_answer(plain_api, 42, body, [])
        method, fields = plain_api.call.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertNotIn("synthetic.invalid", fields["text"])
        self.assertNotIn("[2,6]", fields["text"])
        self.assertIn("°C", fields["text"])

    def test_direct_fragment_render_and_plain_fallback_keep_range(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "staff"
        backend.knowledge.open_chunk.return_value = {
            "title": "Памятка",
            "window": {"text": self.RANGE + " [[doc#7]]"},
        }
        ui = make_interface(self, backend)
        event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                             "message_id": 10, "text": "/start src_main_doc_7"}}

        api = Mock()
        api.call.return_value = {"message_id": 11}
        ui.handle(api, "bot", event)
        self.assertEqual(backend.knowledge.open_chunk.call_args.args[1:], ("main", "doc", 7))
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        html = fields["rich_message"]["html"]
        self.assertIn(self.RANGE, html)
        self.assertNotIn("[[doc#7]]", html)

        plain_api = Mock()
        plain_api.call.side_effect = [ApiError("sendRichMessage", 400), None]
        ui.handle(plain_api, "bot", event)
        method, fields = plain_api.call.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertIn(self.RANGE, fields["text"])
        self.assertNotIn("[[doc#7]]", fields["text"])


class ClarificationNumberingContractTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.backend.knowledge.registry.resolve.return_value = "staff"
        self.backend.answer.return_value = Answer(
            "1. Как вы оплатили покупку?", kind="clarify", choices=("Картой", "Наличными")
        )
        self.ui = make_interface(self, self.backend)
        self.event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                                  "message_id": 10, "text": "Как вы оплатили покупку?"}}

    def test_rich_choices_restart_at_one_after_question_list(self):
        api = Mock()
        api.call.return_value = {"message_id": 50}
        self.ui.handle(api, "bot", self.event)
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        html = fields["rich_message"]["html"]
        self.assertIn(
            "<ol><li><p>Как вы оплатили покупку?</p></li></ol>"
            "<ol><li><p>Картой</p></li><li><p>Наличными</p></li></ol>"
            "<p>Ответьте номером или напишите свой вариант.</p>",
            html,
        )
        context = self.ui.dialog.context((42, 42), 50)
        for number, choice in (("1", "Картой"), ("2", "Наличными")):
            self.assertEqual(QuestionBackend.resolve_choice(number, context.choices), choice)
        self.assertIsNone(QuestionBackend.resolve_choice("3", context.choices))

    def test_plain_choices_restart_at_one_after_question_list(self):
        api = Mock()
        api.call.side_effect = [ApiError("sendRichMessage", 400), {"message_id": 50}]
        self.ui.handle(api, "bot", self.event)
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendMessage")
        self.assertEqual(
            fields["text"],
            "1. Как вы оплатили покупку?\n\n"
            "1. Картой\n\n2. Наличными\n\n"
            "Ответьте номером или напишите свой вариант.",
        )

    def test_visible_number_selects_same_choice_in_search(self):
        choices = ("Картой", "Наличными")
        for number, expected in (("1", "Картой"), ("2", "Наличными")):
            with self.subTest(number=number):
                knowledge = Mock()
                knowledge.search.return_value = [
                    {"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Правило"}
                ]
                models = Mock()
                models.generate.return_value = (
                    {"kind": "answer", "answer": "Детали", "sources": ["one#1"]}, {}
                )
                context = DialogContext(
                    "staff", ("Как вы оплатили покупку?",), "1. Как вы оплатили покупку?", choices, ()
                )
                update = {"message": {"from": {"id": 42}, "chat": {"id": 42, "type": "private"}}}
                result = QuestionBackend(knowledge, models).answer(update, number, context=context)
                self.assertEqual(result.context_input, expected)
                self.assertIn(expected, knowledge.search.call_args.args[1])
                self.assertEqual(models.generate.call_args.args[0], expected)

    def test_numbered_steps_still_share_one_list_across_blank_lines(self):
        self.assertEqual(
            rich_body("1. А\n\n2. Б\n\n3. В"),
            "<ol><li><p>А</p></li><li><p>Б</p></li><li><p>В</p></li></ol>",
        )


class SourceLinkContractTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock()
        self.backend.knowledge.registry.resolve.return_value = "staff"
        self.citations = (
            Citation("main", "a", 7, "Приёмка"),
            Citation("main", "a", 42, "Приёмка"),
            Citation("main", "b", 3, "Возврат"),
        )
        self.backend.answer.return_value = Answer("Порядок приёмки и возврата.", self.citations)
        self.ui = make_interface(self, self.backend)
        self.event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                                  "message_id": 12, "text": "Как оформить приёмку и возврат?"}}

    def test_three_citations_match_footer_numbers_and_button_targets(self):
        api = Mock()
        api.call.return_value = {"message_id": 50}
        with patch("interface.DOCS_URL", "https://example.org/docs"), \
                patch("docs_api.DOCS_URL", "https://example.org/docs"):
            self.ui.handle(api, "bot", self.event)
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        html = fields["rich_message"]["html"]
        match = re.search(r"<footer>(.*?)</footer>", html)
        self.assertIsNotNone(match)
        footer = match.group(1)
        self.assertEqual(
            footer,
            "Источники · 1. Приёмка (фрагмент 7) · 2. Приёмка (фрагмент 42) · 3. Возврат",
        )

        buttons = [row[0] for row in fields["reply_markup"]["inline_keyboard"]]
        self.assertEqual(
            [button["text"] for button in buttons],
            ["Открыть источник 1", "Открыть источник 2", "Открыть источник 3"],
        )
        opened = []
        for button in buttons:
            query = parse_qs(urlsplit(button["web_app"]["url"]).query)
            opened.append((query["source"][0], query["slug"][0], query["chunk"][0]))
        self.assertEqual(opened, [("main", "a", "7"), ("main", "a", "42"), ("main", "b", "3")])

        entries = footer.removeprefix("Источники · ").split(" · ")
        self.assertEqual(len(entries), 3)
        for number, (entry, opened_ref) in enumerate(zip(entries, opened), 1):
            self.assertTrue(entry.startswith(f"{number}. "))
            _source, _slug, chunk = opened_ref
            if "фрагмент" in entry:
                self.assertIn(f"(фрагмент {chunk})", entry)
        self.assertEqual(entries[0], "1. Приёмка (фрагмент 7)")
        self.assertEqual(entries[1], "2. Приёмка (фрагмент 42)")
        self.assertEqual(entries[2], "3. Возврат")
        self.assertNotEqual(entries[0], entries[1])
        self.assertIn("Приёмка", entries[1])
        self.assertNotIn("Возврат", entries[1])
        self.assertIn("Возврат", entries[2])

    def test_buyer_still_does_not_see_source_titles_or_footer(self):
        self.backend.knowledge.registry.resolve.return_value = "buyer"
        api = Mock()
        api.call.return_value = {"message_id": 50}
        with patch("interface.DOCS_URL", "https://example.org/docs"), \
                patch("docs_api.DOCS_URL", "https://example.org/docs"):
            self.ui.handle(api, "bot", self.event)
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        html = fields["rich_message"]["html"]
        self.assertNotIn("Источники", html)
        self.assertNotIn("Приёмка", html)
        self.assertNotIn("Возврат", html)
        self.assertEqual(len(fields["reply_markup"]["inline_keyboard"]), 3)

    def test_single_and_text_sources_keep_existing_footer_format(self):
        self.assertEqual(source_footer([self.citations[0]]), "Источники · Приёмка")
        self.assertEqual(source_footer([self.citations[0], self.citations[0]]), "Источники · Приёмка")
        self.assertEqual(
            source_footer([self.citations[0], self.citations[1]]),
            "Источники · 1. Приёмка (фрагмент 7) · 2. Приёмка (фрагмент 42)",
        )
        self.assertEqual(source_footer(["Правило"]), "Источники · Правило")
        self.assertEqual(source_footer(["Правило", "Правило", "Другое"]),
                         "Источники · Правило · Другое")
        self.assertEqual(source_footer([]), "")

        api = Mock()
        api.call.return_value = {"message_id": 1}
        send_answer(api, 42, "Ответ", [self.citations[0]])
        html = api.call.call_args.args[1]["rich_message"]["html"]
        self.assertIn("<footer>Источники · Приёмка</footer>", html)


if __name__ == "__main__":
    unittest.main()
