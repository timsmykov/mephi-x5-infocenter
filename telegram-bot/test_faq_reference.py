"""Regression test for page citations on FAQ answers."""
import json
import sqlite3
import unittest
from unittest.mock import Mock

from dialog import DialogContext, DialogStore
from question_backend import QuestionBackend
from source_reference import Citation


class FaqReferenceTests(unittest.TestCase):
    """Adapted from test_regressions.ReconciliationTests for the FAQ path."""

    def setUp(self):
        self.slug = "x5-mix-faq-demo"
        self.question = "Как оформить обмен?"
        self.page = {
            "source_id": "test",
            "slug": self.slug,
            "type": "note",
            "frontmatter": {"pilot_only": True},
            "compiled_truth": "Условие: Обмен\nОтвет: Пример",
        }
        self.knowledge = Mock()
        self.knowledge.search.return_value = [
            {
                "slug": self.slug,
                "source_id": "search-result",
                "chunk_id": 1,
                "chunk_text": "",
            },
        ]
        self.knowledge.open.side_effect = lambda update, slug: self.page if slug == self.slug else None
        self.models = Mock()
        self.models.choose_faq.side_effect = self._choose_first
        self.backend = QuestionBackend(self.knowledge, self.models)

    def _choose_first(self, question, candidates, **kwargs):
        self.assertEqual(question, self.question)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0],
            {"id": self.slug, "condition": "Обмен", "answer": "Пример"},
        )
        return candidates[0], {}

    def assertPageCitation(self, sources):
        self.assertEqual(len(sources), 1)
        citation = sources[0]
        self.assertIsInstance(citation, Citation)
        self.assertEqual(citation.source_id, "test")
        self.assertEqual(citation.slug, self.slug)
        self.assertIsNone(citation.chunk_id)

    def test_faq_answer_and_dialog_keep_page_citation(self):
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.text, "Пример")
        self.models.choose_faq.assert_called_once()
        self.assertPageCitation(answer.sources)

        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        store = DialogStore(database)
        context = DialogContext("buyer", (self.question,), answer.text, answer.choices, answer.sources)
        key = (12, 12)
        store.record(key, 1, [2], context, pending=False)
        restored = store.context(key, 2)
        self.assertIsNotNone(restored)
        self.assertPageCitation(restored.sources)
        self.assertEqual(restored.sources[0], answer.sources[0])

    def test_reply_after_revoked_access_does_not_reuse_old_answer(self):
        answer = self.backend.answer({}, self.question)
        self.assertEqual(answer.text, "Пример")
        self.models.choose_faq.reset_mock()

        self.knowledge.search.return_value = [
            {
                "slug": "manual",
                "source_id": "test",
                "chunk_id": 1,
                "chunk_text": "Актуальные правила обмена.",
            },
        ]
        self.knowledge.open_chunk.return_value = None
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Новый ответ по актуальным правилам.", "sources": ["manual#1"]},
            {},
        )
        context = DialogContext("buyer", (self.question,), answer.text, (), answer.sources)
        result = self.backend.answer({}, "А если без чека?", context=context)

        self.knowledge.open_chunk.assert_called_once_with({}, "test", self.slug, None)
        self.assertEqual(result.text, "Новый ответ по актуальным правилам.")
        self.assertNotEqual(result.text, answer.text)
        self.models.choose_faq.assert_not_called()
        conversation = self.models.generate.call_args.kwargs["conversation"]
        self.assertEqual(conversation["previous_bot_message"], "")
        call_text = json.dumps(
            {"question": self.models.generate.call_args.args[0], "conversation": conversation},
            ensure_ascii=False,
        )
        self.assertNotIn(answer.text, call_text)
        evidence = self.models.generate.call_args.args[1]
        self.assertTrue(all(set(row) == {"id", "text"} for row in evidence))
