import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from answer_models import AnswerModels, ModelRequestError, grounded_preview, read_response_stream

from dialog import DialogContext
from interface import Interface, ROLES
from knowledge_backend import KnowledgeBackend
from question_backend import Answer, QuestionBackend
from source_reference import Citation
from answer_format import rich_body, send_answer
from telegram_api import ApiError


class InterfaceTests(unittest.TestCase):
    def make_interface(self, *args, **kwargs):
        ui = Interface(*args, **kwargs)
        self.addCleanup(ui.preferences.close)
        return ui


class BotTests(InterfaceTests):
    def test_role_menus_and_all_nine_topics(self):
        ui = self.make_interface()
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

class AnswerLengthTests(InterfaceTests):
    def test_api_budget_and_visible_token_limit(self):
        models = AnswerModels("test")
        evidence = [{"id": "test-source", "text": "Allowed content"}]
        for tokens in (5000, 5001):
            with self.subTest(tokens=tokens):
                answer = {"kind": "answer", "answer": "Текст", "sources": ["test-source"]}
                response = {
                    "status": "completed",
                    "reasoning": {"effort": "max"},
                    "output": [{"content": [{"type": "output_text", "text": json.dumps(answer)}]}],
                }
                stats = {"usage": {"output_tokens": tokens + 7500,
                                   "output_tokens_details": {"reasoning_tokens": 7500}}}
                with patch.object(models, "request", return_value=(response, stats)) as request:
                    if tokens == 5000:
                        self.assertEqual(models.generate("Question", evidence)[0], answer)
                    else:
                        with self.assertRaisesRegex(ModelRequestError, "visible token budget"):
                            models.generate("Question", evidence)
                endpoint, payload = request.call_args.args
                self.assertEqual(endpoint, "responses")
                self.assertEqual(payload["max_output_tokens"], 24576)

    def test_faq_probability_without_a_matching_card(self):
        models = AnswerModels("test")
        card = {"id": "pickup", "answer": "В зоне выдачи", "condition": "Оплата подтверждена"}
        data = {"answers": [{"name": "faq", "type": "choice", "choice": "pickup",
                             "probabilities": [{"value": "pickup", "probability": 0.59}]}]}
        with patch.object(models, "request", return_value=(data, {})):
            self.assertIsNone(models.choose_faq("Вопрос", [card], minimum_probability=0.60)[0])
            self.assertEqual(models.choose_faq("Вопрос", [card], minimum_probability=0.59)[0], card)


class TelegramAnswerTests(InterfaceTests):
    def test_user_guide_answers_self_description_without_search(self):
        backend = Mock()
        ui = self.make_interface(backend)
        api = Mock()
        for question in ("/about", "/help", "Что это вообще за система и зачем она нужна? Как этим пользоваться?",
                         "Что такое Инфоцентр и как им пользоваться?",
                         "Расскажи мне про инфоцентр",
                         "Расскажите, пожалуйста, об «Инфоцентре X5».",
                         "Расскажи мне про Инфоцентр X5 и как им пользоваться",
                         "Система, которой я сейчас пользуюсь, — Инфоцентр"):
            with self.subTest(question=question):
                ui.handle(api, "bot", {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                                                   "text": question}})
                method, fields = api.call.call_args.args
                self.assertEqual(method, "sendMessage")
                self.assertIn("учебный Telegram-помощник", fields["text"])
                self.assertIn("Обратиться в поддержку", fields["text"])
        backend.answer.assert_not_called()
        backend.answer.return_value = Answer("Инструкция")
        for question in ("Как пользоваться системой YMS?", "Расскажи мне про возвраты в Инфоцентре"):
            with self.subTest(question=question):
                event = {"message": {"chat": {"id": 42, "type": "private"}, "text": question}}
                ui.handle(api, "bot", event)
                self.assertEqual(backend.answer.call_args.args, (event, question))

    def test_private_question_uses_backend_and_renders_safely(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "staff"
        backend.answer.return_value = Answer("Режим <обычный>", ("Регламент",))
        api = Mock()
        ui = self.make_interface(backend)
        ui.callback_page("role:director", 42)
        update = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "Что с РЦ?"}}
        ui.handle(api, "bot", update)
        self.assertEqual(backend.answer.call_args.args, (update, "Что с РЦ?"))
        self.assertTrue(callable(backend.answer.call_args.kwargs["on_preview"]))
        self.assertIn("<tg-thinking>", api.call.call_args_list[0].args[1]["rich_message"]["html"])
        method, fields = api.call.call_args.args
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("&lt;обычный&gt;", fields["rich_message"]["html"])
        self.assertIn("<footer>Источники · Регламент</footer>", fields["rich_message"]["html"])

    def test_source_footer_depends_on_actual_reader_for_same_question(self):
        for role in ("buyer", "staff", "management"):
            with self.subTest(role=role):
                backend = Mock()
                backend.knowledge.registry.resolve.return_value = role
                source = Citation("test", "pickup", 1, "Памятка покупателя")
                backend.answer.return_value = Answer("Заказ можно забрать. [[pickup#1]]", (source,))
                ui = self.make_interface(backend)
                ui.callback_page("role:director" if role == "buyer" else "role:buyer", 42)
                event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                                     "text": "Где забрать заказ?", "message_id": 25}}
                api = Mock()
                api.call.side_effect = [True, {"message_id": 26}]
                ui.handle(api, "bot", event)
                html = api.call.call_args.args[1]["rich_message"]["html"]
                self.assertIn("Заказ можно забрать.", html)
                self.assertEqual("Источники · Памятка покупателя" in html, role != "buyer")
                self.assertNotIn("[[pickup#1]]", html)
                context = ui.dialog.context((42, 42), 26)
                self.assertEqual(context.sources, (source,))

    def test_buyer_cannot_use_old_source_toggle(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "buyer"
        ui = self.make_interface(backend)
        api = Mock()
        event = {"callback_query": {"id": "test", "data": "settings:sources", "from": {"id": 42},
                                   "message": {"chat": {"id": 42, "type": "private"}, "message_id": 17}}}
        ui.handle(api, "bot", event)
        backend.knowledge.registry.resolve.assert_called_once_with(event)
        keyboard = api.call.call_args.args[1]["reply_markup"]["inline_keyboard"]
        self.assertNotIn("settings:sources", str(keyboard))
        self.assertTrue(ui.preferences_for(42)[1])

    def test_rich_error_falls_back_to_plain_text(self):
        backend = Mock()
        backend.answer.return_value = Answer("Ответ")
        api = Mock()
        api.call.side_effect = [True, ApiError("sendRichMessage", 400), None]
        self.make_interface(backend).handle(api, "bot", {
            "message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": "Вопрос"}
        })
        self.assertEqual(api.call.call_args.args, ("sendMessage", {"chat_id": 42, "text": "Ответ"}))

    def test_timing_uses_telegram_send_date_even_if_sources_are_hidden(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "management"
        backend.answer.return_value = Answer("Ответ", ("Закрытая подпись",))
        api = Mock()
        api.call.side_effect = [True, {"message_id": 7, "date": 104}, True]
        interface = self.make_interface(backend)
        interface.callback_page("settings:sources", 42, role="management")
        event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                             "date": 100, "text": "Вопрос"}}
        with patch("answer_format.time", return_value=103.8):
            interface.handle(api, "bot", event)
        draft, final, edit = [call.args for call in api.call.call_args_list]
        self.assertEqual(draft[0], "sendRichMessageDraft")
        self.assertIn("<footer>Ответ за 3 с</footer>", final[1]["rich_message"]["html"])
        self.assertEqual((edit[0], edit[1]["message_id"]), ("editMessageText", 7))
        self.assertIn("<footer>Ответ за 4 с</footer>", edit[1]["rich_message"]["html"])

    def test_plain_fallback_keeps_timing(self):
        backend = Mock()
        backend.answer.return_value = Answer("Ответ")
        api = Mock()
        api.call.side_effect = [True, ApiError("sendRichMessage", 400), {"message_id": 7, "date": 102}]
        with patch("answer_format.time", return_value=102.4):
            self.make_interface(backend).handle(api, "bot", {
                "message": {"chat": {"id": 42, "type": "private"}, "date": 100, "text": "Вопрос"}
            })
        self.assertEqual(api.call.call_args.args,
                         ("sendMessage", {"chat_id": 42, "text": "Ответ\n\nОтвет за 2 с"}))

    def test_followup_search_reuses_sender_and_adds_only_new_chunks(self):
        knowledge = Mock()
        first = {"slug": "one", "title": "Источник 1", "chunk_id": 1, "chunk_text": "Данные"}
        second = {"slug": "two", "title": "Источник 2", "chunk_id": 2, "chunk_text": "Д" * 1400 + "Дополнение"}
        knowledge.search.side_effect = [[first], [first, second]]
        knowledge.source_id = "test"
        models = Mock()
        models.choose_faq.return_value = (None, None)
        models.generate.side_effect = [
            ({"kind": "no_evidence", "answer": "Не найдено", "sources": [], "search_query": "Кто ведёт учёт?"}, {}),
            ({"kind": "answer", "answer": "Ответ", "sources": ["two#2"]}, {}),
        ]
        update = {"message": {"from": {"id": 42}}}
        backend = QuestionBackend(knowledge, models)
        self.assertEqual(backend.answer(update, "Вопрос"), Answer("Ответ", (Citation("test", "two", 2, "Источник 2"),)))
        self.assertEqual(knowledge.search.call_args_list[1].args, (update, "Кто ведёт учёт?"))
        first_call, next_call = models.generate.call_args_list
        self.assertEqual(first_call.kwargs, {"effort": "high", "budget": 12000, "allow_followup": True})
        self.assertEqual(next_call.kwargs, {"effort": "high", "budget": 12000})
        self.assertEqual([row["id"] for row in next_call.args[1]], ["one#1", "two#2"])
        self.assertTrue(next_call.args[1][1]["text"].endswith("Дополнение"))

    def test_followup_with_no_new_chunks_keeps_initial_answer(self):
        knowledge = Mock()
        knowledge.search.return_value = [{"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Данные"}]
        models = Mock()
        models.choose_faq.return_value = (None, None)
        models.generate.return_value = (
            {"kind": "no_evidence", "answer": "Источника не хватает", "sources": ["one#1"], "search_query": "Уточнение"}, {}
        )
        self.assertEqual(QuestionBackend(knowledge, models).answer({}, "Вопрос"), Answer("Источника не хватает", (Citation("test", "one", 1, "one"),), "no_evidence"))
        self.assertEqual(knowledge.search.call_count, 2)
        self.assertEqual(models.generate.call_count, 1)


class DialogTests(InterfaceTests):
    @staticmethod
    def event(message_id, text, reply=None):
        msg = {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
               "message_id": message_id, "text": text}
        if reply is not None:
            msg["reply_to_message"] = {"message_id": reply}
        return {"message": msg}

    def test_followup_routing_survives_restart_and_matches_explicit_reply(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "staff"
        backend.answer.side_effect = [
            Answer("Какого менеджера?", kind="clarify", choices=("По транспорту", "По направлению")),
            Answer("Регламент транспорта", context_input="По транспорту"),
            Answer("Новый вопрос"),
            Answer("Детали регламента"),
        ]
        api = Mock()
        ids = iter([11, 13, 15, 17])
        api.call.side_effect = lambda method, *args, **kwargs: (
            {"message_id": next(ids)} if method == "sendRichMessage" else True
        )
        with TemporaryDirectory() as temp:
            path = Path(temp) / "dialog.sqlite"
            ui = self.make_interface(backend, preferences_path=path)
            ui.handle(api, "bot", self.event(10, "Расскажи регламент менеджера"))
            self.assertIn("<li><p>По транспорту</p></li>", api.call.call_args.args[1]["rich_message"]["html"])
            ui.preferences.close()
            reopened = self.make_interface(backend, preferences_path=path)
            reopened.handle(api, "bot", self.event(12, "1"))
            reopened.handle(api, "bot", self.event(14, "Как открыть кассу?"))
            reopened.handle(api, "bot", self.event(16, "Подробнее", 13))
            reopened.handle(api, "bot", self.event(16, "Подробнее", 13))
            reopened.preferences.close()
        first, follow, fresh, reply = backend.answer.call_args_list
        self.assertNotIn("context", first.kwargs)
        self.assertEqual(follow.kwargs["context"].questions, ("Расскажи регламент менеджера",))
        self.assertNotIn("context", fresh.kwargs)
        self.assertEqual(reply.kwargs["context"].questions, ("Расскажи регламент менеджера", "По транспорту"))
        self.assertEqual(reply.kwargs["context"].answer, "Регламент транспорта")

    def test_number_choice_expands_search_and_revalidates_previous_sources(self):
        knowledge = Mock()
        knowledge.search.return_value = [{"slug": "one", "source_id": "test", "chunk_id": 1, "chunk_text": "Правило"}]
        knowledge.open_chunk.return_value = {"type": "note"}
        models = Mock()
        models.generate.return_value = ({"kind": "answer", "answer": "Детали", "sources": ["one#1"]}, {})
        source = Citation("test", "prior", 2, "Источники")
        context = DialogContext("staff", ("Регламент менеджера",), "Какого менеджера?",
                                ("По транспорту", "По направлению"), (source,))
        backend = QuestionBackend(knowledge, models)
        update = self.event(12, "1")
        result = backend.answer(update, "1", context=context)
        self.assertEqual(result.context_input, "По транспорту")
        knowledge.open_chunk.assert_called_once_with(update, "test", "prior", 2)
        knowledge.search.assert_called_once_with(update, "Регламент менеджера По транспорту", types=["note"])
        self.assertEqual(models.generate.call_args.args[0], "По транспорту")
        self.assertEqual(models.generate.call_args.kwargs["conversation"]["previous_bot_message"], "Какого менеджера?")
        models.choose_faq.assert_not_called()

        knowledge.open_chunk.return_value = None
        backend.answer(update, "1", context=context)
        self.assertEqual(models.generate.call_args.args[0], "1")
        self.assertEqual(models.generate.call_args.kwargs["conversation"]["previous_bot_message"], "")


class SupportTicketTests(InterfaceTests):
    def test_only_no_evidence_offers_support_and_click_registers_once(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "buyer"
        backend.answer.side_effect = [Answer("Нет данных", kind="no_evidence"), Answer("Нужна деталь", kind="clarify")]
        backend.models.summarize_ticket.return_value = "Покупатель уточняет условия доставки."
        api = Mock()
        ids = iter([101, 103])
        api.call.side_effect = lambda method, fields, **opts: (
            {"message_id": next(ids)} if method == "sendRichMessage" else {"message_id": 500}
        )
        ui = self.make_interface(backend)
        ui.preferences.execute("INSERT INTO preferences VALUES (42,0,1)")
        ui.handle(api, "bot", DialogTests.event(100, "Что с доставкой?"))
        button = api.call.call_args.args[1]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "Обратиться в поддержку")
        backend.models.summarize_ticket.assert_not_called()
        ui.handle(api, "bot", DialogTests.event(102, "Сколько стоит?"))
        self.assertNotIn("reply_markup", api.call.call_args.args[1])
        callback = {"id": "test", "data": button["callback_data"], "from": {"id": 43},
                    "message": {"chat": {"id": 42, "type": "private"}, "message_id": 101}}
        ui.handle(api, "bot", {"callback_query": callback})
        backend.models.summarize_ticket.assert_not_called()
        callback["from"]["id"] = 42
        ui.handle(api, "bot", {"callback_query": callback})
        ui.handle(api, "bot", {"callback_query": callback})
        backend.models.summarize_ticket.assert_called_once_with(["Что с доставкой?"])
        notices = [call.args[1] for call in api.call.call_args_list if call.args[0] == "sendMessage"]
        self.assertTrue(all(notice["chat_id"] == 42 for notice in notices))
        self.assertIn("принято условной поддержкой", notices[-2]["text"])
        self.assertIn("Покупатель уточняет условия доставки.", notices[-2]["text"])
        self.assertIn("уже зарегистрировано", notices[-1]["text"])
        self.assertEqual(ui.preferences.execute(
            "SELECT status, summary FROM support_tickets"
        ).fetchall(), [("registered", "Покупатель уточняет условия доставки.")])

    def test_summary_failure_allows_retry(self):
        backend = Mock()
        backend.models.summarize_ticket.side_effect = [ModelRequestError("unavailable"), "Краткое описание"]
        ui = self.make_interface(backend)
        ticket = ui.support.offer((42, 42), 100, "buyer", ["Вопрос"])
        self.assertIn("Нажмите кнопку ещё раз", ui.support.submit((42, 42), ticket))
        self.assertIn("принято условной поддержкой", ui.support.submit((42, 42), ticket))
        self.assertIn("уже зарегистрировано", ui.support.submit((42, 42), ticket))
        self.assertEqual(backend.models.summarize_ticket.call_count, 2)


class SourceAndRichTests(InterfaceTests):
    def test_sources_appear_only_in_footer(self):
        api = Mock()
        source = Citation("b01-pilot", "x5-0164-whole", 125, "Закрытый <регламент>")
        body = "Факт [[x5-0164-whole#125]] [[x5-9999-whole#999]]\n| A | B |\n| --- | --- |\n| <нет> | да |\n$$2 + 2 = 4$$"
        send_answer(api, 42, body, [source, source], picture=b"snapshot")
        method, fields = api.call.call_args.args
        html = fields["rich_message"]["html"]
        self.assertEqual(method, "sendRichMessage")
        self.assertIn("<p>Факт</p>", html)
        self.assertIn("<footer>Источники · Закрытый &lt;регламент&gt;</footer>", html)
        self.assertNotIn("[1]", html)
        self.assertNotIn("<a ", html)
        self.assertIn("<th>A</th>", html)
        self.assertIn("<td>&lt;нет&gt;</td>", html)
        self.assertIn("<tg-math-block>2 + 2 = 4</tg-math-block>", html)
        self.assertIn("tg://photo?id=source", html)
        self.assertNotIn("9999", html)
        self.assertIn("<footer>", html)
        self.assertEqual(api.call.call_args.kwargs["uploads"]["snapshot"][2], b"snapshot")

    def test_numbered_steps_remain_one_native_list_across_blank_lines(self):
        html = rich_body("## Инструкция\n\n1. **Перед сменой:** Сверьте & проверьте. [1]\n"
                         "   Продолжение.\n\n 2) **При оплате:** Выдайте чек.\n"
                         "3. **После смены:** Сдайте выручку. [2](https://example.test/)\n\nИсключения.")
        self.assertEqual(html, "<h4>Инструкция</h4><ol>"
                              "<li><p><b>Перед сменой:</b> Сверьте &amp; проверьте. Продолжение.</p></li>"
                              "<li><p><b>При оплате:</b> Выдайте чек.</p></li>"
                              "<li><p><b>После смены:</b> Сдайте выручку.</p></li></ol><p>Исключения.</p>")

    def test_plain_fallback_spaces_steps_and_removes_markers(self):
        api = Mock()
        api.call.side_effect = [ApiError("sendRichMessage", 400), None]
        send_answer(api, 42, "2. **Откройте кассу** [[item#1]]\n3. **Проверьте чек** [2]",
                    [Citation("test", "item", 1, "Инструкция")])
        self.assertIn('<ol start="2">', api.call.call_args_list[0].args[1]["rich_message"]["html"])
        self.assertEqual(api.call.call_args.args,
                         ("sendMessage", {"chat_id": 42, "text": "2. Откройте кассу\n\n"
                                                                  "3. Проверьте чек\n\nИсточники · Инструкция"}))

    def test_opening_shared_link_checks_current_sender_before_returning_text(self):
        backend = Mock()
        backend.knowledge.open_chunk.return_value = None
        api = Mock()
        event = {"message": {"chat": {"id": 42, "type": "private"}, "from": {"id": 42},
                             "text": "/start src_b01-pilot_x5-0164-whole_125"}}
        self.make_interface(backend).handle(api, "x5_sample_bot", event)
        backend.knowledge.open_chunk.assert_called_once_with(event, "b01-pilot", "x5-0164-whole", 125)
        self.assertIn("Фрагмент недоступен", api.call.call_args.args[1]["rich_message"]["html"])
        self.assertNotIn("x5-0164-whole", str(api.call.call_args))
        backend.answer.assert_not_called()


class StreamingTests(InterfaceTests):
    def test_partial_json_requires_authorized_citations(self):
        value = '{"kind":"answer","sources":["ok"],"answer":"Строка\\nШаг 1'
        self.assertEqual(grounded_preview(value, {"ok"}), "Строка\nШаг 1")
        self.assertEqual(grounded_preview(value, {"different"}), "")
        self.assertEqual(grounded_preview(value.replace("answer", "no_evidence", 1), {"ok"}), "")

    def test_sse_deltas_are_forwarded_before_completion(self):
        events = [
            {"type": "response.output_text.delta", "delta": "Первый "},
            {"type": "response.output_text.delta", "delta": "текст"},
            {"type": "response.completed", "response": {"status": "completed"}},
        ]
        data = io.BytesIO(b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events))
        preview = []
        self.assertEqual(read_response_stream(data, preview.append), {"status": "completed"})
        self.assertEqual(preview, ["Первый ", "Первый текст"])

    def test_start_has_no_role_gate_and_settings_survive_reopening(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            interface = self.make_interface(preferences_path=path)
            api = Mock()
            interface.handle(api, "bot", {"message": {"chat": {"id": 42, "type": "private"}, "text": "/start"}})
            fields = api.call.call_args.args[1]
            self.assertIn("Напишите вопрос", fields["text"])
            callbacks = [button["callback_data"] for row in fields["reply_markup"]["inline_keyboard"] for button in row]
            self.assertEqual(callbacks, ["new_question", "examples", "settings", "help"])
            interface.callback_page("settings:streaming", 42)
            interface.preferences.close()
            reopened = self.make_interface(preferences_path=path)
            self.assertEqual(reopened.preferences_for(42), (False, True))
            self.assertEqual(reopened.preferences_for(43), (True, True))
            reopened.preferences.close()


class CombinedSearchTests(InterfaceTests):
    def test_two_sources_use_sender_role_and_share_one_limit(self):
        registry = Mock()
        registry.resolve.return_value = "management"
        keys = {"buyer": "buyer", "staff": "staff", "management": "manager"}
        client = Mock()
        results = {
            "main": {"results": [{"slug": "one", "score": 0.9}, {"slug": "three", "score": 0.1}]},
            "b01": [{"slug": "two", "score": 0.8}],
        }
        client.call.side_effect = lambda method, args: results[args["source_id"]]
        with patch("knowledge_backend.GBrainClient", side_effect=lambda url, key: client if key.endswith("manager") else Mock()):
            backend = KnowledgeBackend(registry, "http://example.test", "main", keys, extra_sources={
                "b01": {role: "b01-" + key for role, key in keys.items()},
            })
        found = backend.search({}, "Вопрос", limit=2, types=["note"])
        self.assertEqual([row["slug"] for row in found], ["one", "two"])
        self.assertCountEqual([call.args[1]["source_id"] for call in client.call.call_args_list], ["main", "b01"])
        self.assertTrue(all(call.args[1]["types"] == ["note"] for call in client.call.call_args_list))


if __name__ == "__main__":
    unittest.main()
