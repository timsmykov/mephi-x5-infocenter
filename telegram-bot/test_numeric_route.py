"""Regression tests for numeric questions that must bypass the general FAQ card.

The FAQ model is mocked to select the real general candidate from its input.
The assertions inspect the final Answer, not whether choose_faq was called.
"""
import unittest
from unittest.mock import Mock

from question_backend import QuestionBackend

FAQ_SLUG = "x5-mix-faq-general"
FAQ_CONDITION = "Общие правила программы лояльности и возврата"
FAQ_ANSWER = "Общая карточка FAQ: действуют общие условия программы."
GENERATED_ANSWER = "Подтверждённых данных об этих условиях нет; уточните в правилах."
UPDATE = {"message": {"from": {"id": 42}}}


class NumericRouteTests(unittest.TestCase):
    def setUp(self):
        self.knowledge = Mock()
        self.knowledge.source_id = "test"
        self.knowledge.search.return_value = [
            {
                "slug": FAQ_SLUG,
                "title": "Общие правила",
                "source_id": "test",
                "chunk_id": 1,
                "chunk_text": FAQ_CONDITION,
            },
            {
                "slug": "manual",
                "title": "Правила",
                "source_id": "test",
                "chunk_id": 1,
                "chunk_text": "Общие правила без числовых условий.",
            },
        ]
        self.knowledge.open.side_effect = lambda update, slug: (
            {
                "type": "note",
                "slug": FAQ_SLUG,
                "source_id": "test",
                "frontmatter": {"pilot_only": True},
                "compiled_truth": f"Условие: {FAQ_CONDITION}\nОтвет: {FAQ_ANSWER}",
            }
            if slug == FAQ_SLUG else None
        )
        self.models = Mock()
        self.models.choose_faq.side_effect = (
            lambda question, candidates, **kwargs: (candidates[0], {"probability": 1.0})
            if candidates else (None, {})
        )
        self.models.generate.return_value = (
            {"kind": "answer", "answer": GENERATED_ANSWER, "sources": ["manual#1"]},
            {},
        )
        self.backend = QuestionBackend(self.knowledge, self.models)

    def assert_general_faq_bypassed(self, question):
        result = self.backend.answer(UPDATE, question)
        self.assertEqual(result.text, GENERATED_ANSWER)
        self.assertEqual(
            [getattr(ref, "slug", ref) for ref in result.sources],
            ["manual"],
        )

    def test_unconfirmed_percent_bypasses_general_faq(self):
        self.assert_general_faq_bypassed("Начисляется ли 10 процентов за покупку?")

    def test_unconfirmed_term_bypasses_general_faq(self):
        self.assert_general_faq_bypassed(
            "В какой срок рассматривается возврат, если прошло 5 дней?"
        )

    def test_unconfirmed_amount_bypasses_general_faq(self):
        self.assert_general_faq_bypassed(
            "Какая сумма возвращается при отмене заказа стоимостью 1000?"
        )

    def test_unconfirmed_exception_bypasses_general_faq(self):
        self.assert_general_faq_bypassed(
            "Какие исключения действуют для 3 категорий товаров?"
        )

    def test_unconfirmed_points_bypass_general_faq(self):
        self.assert_general_faq_bypassed(
            "Сколько начисляется баллов, если покупка на 200?"
        )

    def test_points_and_bonuses_without_numbers_bypass_general_faq(self):
        for question in (
            "Начисляются ли баллы за покупку?",
            "Начисляются ли бонусы за покупку?",
        ):
            with self.subTest(question=question):
                self.assert_general_faq_bypassed(question)

    def test_digitless_numeric_questions_bypass_general_faq(self):
        for question in (
            "Сколько процентов начисляется за покупку?",
            "Какой процент скидки?",
            "Сколько баллов?",
            "Какие сроки рассмотрения возврата?",
            "Какая сумма возврата?",
            "Какие действуют исключения?",
            "До какой даты можно вернуть товар?",
            "На какие товары не распространяется скидка?",
        ):
            with self.subTest(question=question):
                self.assert_general_faq_bypassed(question)

    def test_normal_question_uses_general_faq(self):
        result = self.backend.answer(UPDATE, "Можно ли вернуть товар без чека?")
        self.assertEqual(result.text, FAQ_ANSWER)
        self.assertEqual(
            [getattr(ref, "slug", ref) for ref in result.sources],
            [FAQ_SLUG],
        )

    def test_temporary_card_block_uses_general_faq(self):
        result = self.backend.answer(UPDATE, "Как временно заблокировать карту?")
        self.assertEqual(result.text, FAQ_ANSWER)
        self.assertEqual(
            [getattr(ref, "slug", ref) for ref in result.sources],
            [FAQ_SLUG],
        )


if __name__ == "__main__":
    unittest.main()
