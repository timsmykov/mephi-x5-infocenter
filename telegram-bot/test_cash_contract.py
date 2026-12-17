import time
import unittest
from unittest.mock import Mock

from dialog import DialogContext
from question_backend import CASH_CLARIFY, NO_EVIDENCE, QuestionBackend, parse_cash_amount

SOURCE_TEXT = (
    "При расхождении более 50 рублей проводится внеплановая сверка с использованием видеозаписи.\n"
    "1.  **Расхождение по кассе > 500 рублей:**\n"
    "    *   Уведомление управляющего магазином.\n"
    "    *   Создание заявки в службу внутреннего аудита с приоритетом «Высокий»."
)
VIDEO_RULE = "При расхождении более 50 рублей проводится внеплановая сверка с использованием видеозаписи."
ESCALATION_RULE = (
    "Расхождение по кассе > 500 рублей:**\n"
    "    *   Уведомление управляющего магазином.\n"
    "    *   Создание заявки в службу внутреннего аудита с приоритетом «Высокий»."
)


class CashContractTests(unittest.TestCase):
    def setUp(self):
        self.knowledge = Mock()
        self.knowledge.source_id = "test"
        self.knowledge.search.return_value = [
            {"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Правило"},
        ]
        self.knowledge.open.side_effect = self.default_page
        self.models = Mock()
        self.models.choose_faq.return_value = (None, None)
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Составьте акт. Видео не требуется. "
                                         "Срочно сообщите директору магазина.",
             "sources": ["one#1"]},
            {},
        )
        self.backend = QuestionBackend(self.knowledge, self.models)

    @staticmethod
    def default_page(update, slug):
        if slug == "x5-1129-whole":
            return {"source_id": "test", "slug": slug, "type": "note",
                    "compiled_truth": SOURCE_TEXT}
        return None

    def use_page(self, page):
        self.knowledge.open.side_effect = None
        self.knowledge.open.return_value = page

    def use_source_text(self, text):
        def page_for(update, slug):
            if slug == "x5-1129-whole":
                return {"source_id": "test", "slug": slug, "type": "note",
                        "compiled_truth": text}
            return None
        self.knowledge.open.side_effect = page_for

    def test_amount_suffixes_and_threshold_boundaries(self):
        for unit in ("р.", "рублей", "₽"):
            for amount in (50, 51, 500, 501, 600):
                with self.subTest(amount=amount, unit=unit):
                    answer = self.backend.answer(
                        {}, f"Недостача {amount} {unit} при сдаче кассы."
                    )
                    self.assertEqual(answer.kind, "answer")
                    self.assertEqual("видеозаписи" in answer.text, amount > 50)
                    self.assertEqual("аудита" in answer.text, amount > 500)
                    self.assertEqual("управляющ" in answer.text, amount > 500)
                    self.assertEqual([ref.slug for ref in answer.sources],
                                     ["x5-1129-whole"])
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()

    def test_shift_change_and_handover_phrasings(self):
        questions = (
            "Недостача 600 рублей при пересменке.",
            "Недостача 600 р. при передаче кассы.",
            "При сдаче кассы недостача 600 ₽.",
            "При передаче смены недостача 501 рублей.",
        )
        for question in questions:
            with self.subTest(question=question):
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.kind, "answer")
                self.assertIn("видеозаписи", answer.text)
                self.assertIn("аудита", answer.text)
                self.assertIn("управляющ", answer.text)
        self.models.generate.assert_not_called()

    def test_video_denial_and_unconfirmed_action_never_leak(self):
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Составьте акт. Видео не требуется. "
                                         "Срочно сообщите директору магазина.",
             "sources": ["one#1"]},
            {},
        )
        answer = self.backend.answer({}, "Недостача 51 р. при пересменке.")
        self.assertIn("видеозаписи", answer.text)
        self.assertNotIn("Видео не требуется", answer.text)
        self.assertNotIn("директору", answer.text)
        self.assertNotIn("Составьте акт.", answer.text)
        self.models.generate.assert_not_called()

    def test_preview_clarify_and_no_evidence_never_use_model_text(self):
        preview = Mock()
        answer = self.backend.answer(
            {}, "Недостача 600 рублей при пересменке.", on_preview=preview
        )
        self.assertEqual(answer.kind, "answer")
        preview.assert_not_called()
        self.models.generate.assert_not_called()

        self.models.generate.return_value = (
            {"kind": "clarify", "answer": "Свободный вопрос модели",
             "sources": [], "choices": ["Модельный вариант"]},
            {},
        )
        answer = self.backend.answer(
            {}, "Недостача 50 р. и 600 при пересменке.", on_preview=preview
        )
        self.assertEqual(answer.kind, "clarify")
        self.assertEqual(answer.text, CASH_CLARIFY)
        self.assertNotIn("Свободный вопрос модели", answer.text)
        self.assertNotIn("Модельный вариант", answer.choices)
        preview.assert_not_called()

        self.use_page(None)
        self.models.generate.return_value = (
            {"kind": "no_evidence", "answer": "Модельный отказ",
             "sources": [], "search_query": ""},
            {},
        )
        answer = self.backend.answer(
            {}, "Недостача 600 рублей при пересменке.", on_preview=preview
        )
        self.assertEqual(answer.kind, "no_evidence")
        self.assertEqual(answer.text, NO_EVIDENCE)
        self.assertNotIn("Модельный отказ", answer.text)
        preview.assert_not_called()
        self.models.generate.assert_not_called()

    def test_ambiguous_or_approximate_amounts_are_clarified_without_thresholds(self):
        cases = (
            "Недостача 50 р. и 600 при пересменке.",
            "Недостача 50 или примерно 600 рублей при сдаче кассы.",
            "Недостача 50 и 600 рублей при пересменке.",
            "Недостача 50,600 рублей при пересменке.",
            "При пересменке недостача примерно 600 рублей.",
            "При пересменке недостача около 600 ₽.",
            "При пересменке недостача 600-700 рублей.",
            "При пересменке недостача 50/600 р.",
            "При пересменке недостача 50, 600 рублей.",
        )
        for question in cases:
            with self.subTest(question=question):
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.kind, "clarify")
                self.assertEqual(answer.text, CASH_CLARIFY)
                self.assertEqual(answer.choices, ())
                for forbidden in ("видеозапис", "аудит", "управляющ", "директор"):
                    self.assertNotIn(forbidden, answer.text.lower())
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()
        self.knowledge.open.assert_not_called()

    def test_choice_after_clarification_resolves_once(self):
        question = "Недостача 50 рублей и 600 рублей при пересменке."
        first = self.backend.answer({}, question)
        self.assertEqual(first.kind, "clarify")
        self.assertEqual(first.choices, ("50 ₽", "600 ₽"))

        context = DialogContext("staff", (question,), first.text, first.choices, first.sources)
        second = self.backend.answer({}, "2", context=context)
        self.assertEqual(second.kind, "answer")
        self.assertEqual(second.context_input, "600 ₽")
        self.assertIn("видеозаписи", second.text)
        self.assertIn("аудита", second.text)
        self.assertIn("управляющ", second.text)

        context = DialogContext("staff", (question,), first.text, first.choices, first.sources)
        second = self.backend.answer({}, "1", context=context)
        self.assertEqual(second.kind, "answer")
        self.assertEqual(second.context_input, "50 ₽")
        self.assertNotIn("видеозаписи", second.text)
        self.assertNotIn("аудита", second.text)

        context = DialogContext("staff", (question,), first.text, first.choices, first.sources)
        second = self.backend.answer({}, "600", context=context)
        self.assertEqual(second.kind, "answer")
        self.assertEqual(second.context_input, "600")
        self.assertIn("видеозаписи", second.text)
        self.assertIn("аудита", second.text)
        self.models.generate.assert_not_called()

    def test_no_confirmation_refuses_even_ordinary_model_action(self):
        cases = (
            None,
            {"type": "historical_edition", "slug": "x5-1129-whole",
             "source_id": "test", "compiled_truth": SOURCE_TEXT},
            {"type": "note", "slug": "other",
             "source_id": "test", "compiled_truth": SOURCE_TEXT},
            {"type": "note", "slug": "x5-1129-whole", "source_id": "test"},
            {"type": "note", "slug": "x5-1129-whole", "source_id": "test",
             "compiled_truth": "Правило"},
        )
        for page in cases:
            with self.subTest(page=page):
                self.use_page(page)
                answer = self.backend.answer(
                    {}, "Недостача 600 рублей при пересменке в праздник."
                )
                self.assertEqual(answer.kind, "no_evidence")
                self.assertEqual(answer.text, NO_EVIDENCE)
                self.assertNotIn("Составьте акт.", answer.text)
                self.assertEqual(answer.sources, ())
        self.models.generate.assert_not_called()

    def test_confirmation_without_escalation_does_not_invent_it(self):
        self.use_source_text(VIDEO_RULE)
        answer = self.backend.answer({}, "Недостача 600 рублей при пересменке.")
        self.assertIn("видеозаписи", answer.text)
        self.assertNotIn("аудита", answer.text)
        self.assertNotIn("управляющ", answer.text)
        self.assertEqual([ref.slug for ref in answer.sources], ["x5-1129-whole"])

    def test_confirmation_without_video_rule_does_not_invent_it(self):
        self.use_source_text("1.  **" + ESCALATION_RULE)
        answer = self.backend.answer({}, "Недостача 600 рублей при пересменке.")
        self.assertIn("аудита", answer.text)
        self.assertIn("управляющ", answer.text)
        self.assertNotIn("видеозаписи", answer.text)
        self.assertEqual([ref.slug for ref in answer.sources], ["x5-1129-whole"])

    def test_cash_path_is_isolated_from_generic_model_answers(self):
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Обычный ответ модели", "sources": ["one#1"]},
            {},
        )
        answer = self.backend.answer({}, "Недостача 600 рублей.")
        self.assertEqual(answer.text, "Обычный ответ модели")
        self.models.generate.assert_called_once()

    def test_alternative_connectives_require_clarification(self):
        questions = (
            "Недостача 50 или же 600 рублей при сдаче кассы.",
            "Недостача 50 либо же 600 рублей при сдаче кассы.",
            "Недостача 50 или даже 600 рублей при сдаче кассы.",
            "Недостача 50, а может 600 рублей при сдаче кассы.",
            "Недостача 50, а может быть, 600 рублей при сдаче кассы.",
        )
        for question in questions:
            with self.subTest(question=question):
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.kind, "clarify")
                self.assertEqual(answer.text, CASH_CLARIFY)
                self.assertEqual(answer.choices, ())
                for forbidden in ("видеозапис", "аудит", "управляющ", "директор"):
                    self.assertNotIn(forbidden, answer.text.lower())
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()
        self.knowledge.open.assert_not_called()

    def test_malformed_amount_does_not_invent_values(self):
        for question in (
            "Недостача 50,1 000 рублей при сдаче кассы.",
            "Недостача 50.1 000 рублей при сдаче кассы.",
            "Недостача 50,1 00 рублей при сдаче кассы.",
            "Недостача 50,1 0000 рублей при сдаче кассы.",
            "Недостача 50.1000 рублей при сдаче кассы.",
        ):
            with self.subTest(question=question):
                amount, choices, ambiguous = parse_cash_amount(question)
                self.assertIsNone(amount)
                self.assertEqual(choices, ())
                self.assertTrue(ambiguous)
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.kind, "clarify")
                self.assertEqual(answer.text, CASH_CLARIFY)
                self.assertEqual(answer.choices, ())
                self.assertNotIn("50.1", answer.text)
                self.assertNotIn("0 ₽", answer.choices)
                self.assertNotIn("1000", answer.text)
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()
        self.knowledge.open.assert_not_called()

    def test_multiple_potential_amounts_are_clarified_without_choices(self):
        questions = (
            "Недостача 50 или всё-таки 600 рублей при сдаче кассы.",
            "Недостача 50 р. или возможно 600 при сдаче кассы.",
            "Недостача 50 рублей 99 копеек при сдаче кассы.",
        )
        for question in questions:
            with self.subTest(question=question):
                amount, choices, ambiguous = parse_cash_amount(question)
                self.assertIsNone(amount)
                self.assertEqual(choices, ())
                self.assertTrue(ambiguous)
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.kind, "clarify")
                self.assertEqual(answer.text, CASH_CLARIFY)
                self.assertEqual(answer.choices, ())
                self.assertNotIn("99 ₽", answer.choices)
                for forbidden in ("видеозапис", "аудит", "управляющ", "директор"):
                    self.assertNotIn(forbidden, answer.text.lower())
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()
        self.knowledge.open.assert_not_called()

    def test_product_shortage_is_not_cash_but_receipt_question_keeps_cash(self):
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Общий ответ", "sources": ["one#1"]},
            {},
        )
        questions = (
            "При передаче смены недостача товара на 600 рублей.",
            "При передаче смены не хватает товара на 600 рублей.",
            "При передаче смены недостача на 600 рублей товара.",
            "При передаче смены расхождение по товару на 600 рублей.",
            "При передаче смены товарная недостача на 600 рублей.",
        )
        for question in questions:
            with self.subTest(question=question):
                self.models.generate.reset_mock()
                self.models.choose_faq.reset_mock()
                self.knowledge.open.reset_mock()
                answer = self.backend.answer({}, question)
                self.assertEqual(answer.text, "Общий ответ")
                self.models.generate.assert_called_once()
                self.knowledge.open.assert_not_called()

        self.models.generate.reset_mock()
        self.models.choose_faq.reset_mock()
        answer = self.backend.answer(
            {}, "Приложить товарный чек? Недостача 600 рублей при сдаче кассы."
        )
        self.assertEqual(answer.kind, "answer")
        self.assertIn("видеозаписи", answer.text)
        self.assertIn("аудита", answer.text)
        self.assertIn("управляющ", answer.text)
        self.models.generate.assert_not_called()
        self.models.choose_faq.assert_not_called()

    def test_negated_source_action_does_not_create_rule(self):
        self.use_source_text(
            "При расхождении более 50 рублей внеплановая сверка не проводится. "
            "Видео не требуется."
        )
        answer = self.backend.answer({}, "Недостача 600 рублей при пересменке.")
        self.assertEqual(answer.kind, "no_evidence")
        self.assertEqual(answer.text, NO_EVIDENCE)
        self.assertNotIn("видеозапис", answer.text.lower())
        self.models.generate.assert_not_called()

    def test_same_slug_chunks_are_not_dropped_in_regular_search(self):
        self.knowledge.search.return_value = [
            {"slug": "doc", "source_id": "test", "chunk_id": 1, "chunk_text": "Первый"},
            {"slug": "doc", "source_id": "test", "chunk_id": 2, "chunk_text": "Второй"},
        ]
        self.models.generate.return_value = (
            {"kind": "answer", "answer": "Ответ", "sources": ["doc#1", "doc#2"]},
            {},
        )
        answer = self.backend.answer({}, "Обычный вопрос без кассового сценария.")
        self.assertEqual(answer.kind, "answer")
        self.assertEqual([ref.chunk_id for ref in answer.sources], [1, 2])
        evidence = self.models.generate.call_args.args[1]
        self.assertEqual([row["id"] for row in evidence], ["doc#1", "doc#2"])

    def test_long_number_list_does_not_trigger_expensive_iteration(self):
        question = " ".join(str(value) for value in range(1, 1001)) + " 600 рублей"
        started = time.monotonic()
        amount, _, ambiguous = parse_cash_amount(question)
        elapsed = time.monotonic() - started
        self.assertIsNone(amount)
        self.assertTrue(ambiguous)
        self.assertLess(elapsed, 1.0)


if __name__ == "__main__":
    unittest.main()
