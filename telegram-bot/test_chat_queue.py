import os
import sqlite3
import threading
import time
import unittest
from collections import deque
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import bot as bot_module

from chat_queue import CHAT_LIMIT, TOTAL_LIMIT, ChatQueue, MemoryDatabase, chat_key
from dialog import DialogContext
from interface import Interface
from question_backend import Answer
from telegram_api import ApiError


def wait_until(predicate, timeout=3.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def message_update(update_id, chat_id, text="Вопрос"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "from": {"id": chat_id},
            "chat": {"id": chat_id, "type": "private"},
            "date": 100,
            "text": text,
        },
    }


def callback_update(update_id, chat_id, data):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"call-{update_id}",
            "data": data,
            "from": {"id": chat_id},
            "message": {
                "message_id": 500 + update_id,
                "chat": {"id": chat_id, "type": "private"},
                "text": "Старое сообщение",
            },
        },
    }


class Probe:
    def __init__(self, behavior=None):
        self.lock = threading.Lock()
        self.behavior = behavior or (lambda update, interface: None)
        self.calls = []
        self.started = {}
        self.finished = {}
        self.threads = set()
        self.interfaces = []

    def factory(self):
        interface = ProbeInterface(self)
        with self.lock:
            self.interfaces.append(interface)
        return interface


class ProbeInterface:
    def __init__(self, probe):
        self.probe = probe
        self.roles = {}
        self.photos = {}
        self.dialog = SimpleNamespace(files={})

    def handle(self, api, username, update):
        update_id = update["update_id"]
        with self.probe.lock:
            self.probe.calls.append(update_id)
            self.probe.threads.add(threading.get_ident())
            self.probe.started.setdefault(update_id, threading.Event()).set()
        self.probe.behavior(update, self)
        with self.probe.lock:
            self.probe.finished.setdefault(update_id, threading.Event()).set()


class SilentApi:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []

    def call(self, method, fields=None, **options):
        fields = dict(fields or {})
        with self.lock:
            self.calls.append((method, fields))
        if method == "getUpdates":
            return []
        if method == "sendMessage":
            return {"message_id": 1, "date": 100}
        if method in ("answerCallbackQuery", "editMessageText", "sendRichMessageDraft",
                      "sendChatAction"):
            return True
        raise AssertionError(method)


class ScriptedApi(SilentApi):
    def __init__(self, batches=()):
        super().__init__()
        self.batches = deque(batches)
        self.idle = threading.Event()

    def call(self, method, fields=None, **options):
        if method != "getUpdates":
            return super().call(method, fields, **options)
        with self.lock:
            self.calls.append((method, dict(fields or {})))
            batch = self.batches.popleft() if self.batches else None
        if isinstance(batch, BaseException):
            raise batch
        if batch is None:
            self.idle.wait(0.02)
            return []
        return batch


class CallbackApi(SilentApi):
    pass


class ThreadProxy:
    def __init__(self, inner):
        self.inner = inner

    def handle(self, api, username, update):
        return self.inner.handle(api, username, update)

    def __getattr__(self, name):
        return getattr(self.inner, name)


class BotPollTests(unittest.TestCase):
    def test_bot_poll_wires_single_queue_and_stops_it_on_failure(self):
        api = Mock()
        queue = Mock()
        queue.run.side_effect = RuntimeError("stop")
        with (
            patch.object(bot_module, "identity", return_value={"username": "X5Bot"}),
            patch.object(bot_module, "from_environment", return_value=None),
            patch.object(bot_module, "ChatQueue", return_value=queue) as queue_class,
            patch.dict("os.environ", {"X5_PREFERENCES_DB": "/tmp/not-created.sqlite3"}),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                bot_module.poll(api)
        args, kwargs = queue_class.call_args
        self.assertIs(args[0], api)
        self.assertEqual(args[1], "x5bot")
        self.assertEqual(kwargs["database_path"], "/tmp/not-created.sqlite3")
        self.assertEqual(kwargs["heartbeat"], bot_module.HEARTBEAT.touch)
        queue.run.assert_called_once_with()
        queue.stop.assert_called_once_with()

    def test_bot_poll_default_and_explicit_memory_share_in_memory_store_and_isolate_runs(self):
        test = self
        backend = Mock()
        backend.models.summarize_ticket.return_value = "Краткое описание"
        runs = []
        stopped = []

        class FakeQueue:
            def __init__(self, api, username, interface_factory, *, database_path, heartbeat):
                self.api = api
                self.username = username
                self.interface_factory = interface_factory
                self.database_path = database_path
                self.heartbeat = heartbeat

            def run(self):
                index = len(runs)
                state = {"path": self.database_path}
                runs.append(state)
                test.assertIsInstance(self.database_path, MemoryDatabase)
                test.assertIn("mode=memory", str(self.database_path))
                test.assertIn("cache=shared", str(self.database_path))
                first = self.interface_factory()
                second = self.interface_factory()
                try:
                    state["same_connection"] = first.preferences is second.preferences
                    state["db_files"] = [
                        row[2]
                        for row in first.preferences.execute("PRAGMA database_list").fetchall()
                    ] + [
                        row[2]
                        for row in second.preferences.execute("PRAGMA database_list").fetchall()
                    ]
                    if index == 0:
                        first.callback_page("settings:streaming", 42)
                        state["settings"] = second.preferences_for(42)
                        context = DialogContext("buyer", ("вопрос",), "ответ", (), ())
                        first.dialog.record((42, 42), 7, [8], context, pending=True)
                        restored = second.dialog.context((42, 42), None)
                        state["dialog"] = restored.answer if restored else None
                        state["pending_row"] = second.preferences.execute(
                            "SELECT pending FROM dialog_turns "
                            "WHERE chat_id=42 AND sender_id=42 AND message_id=7",
                        ).fetchone()
                        ticket = first.support.offer((42, 42), 7, "buyer", ["Вопрос"])
                        state["ticket"] = second.support.submit((42, 42), ticket)
                        state["other_chat"] = (
                            second.preferences_for(43),
                            second.dialog.context((43, 43), None),
                            second.support.submit((43, 43), ticket),
                        )
                    else:
                        state["settings"] = second.preferences_for(42)
                        state["dialog"] = second.dialog.context((42, 42), None)
                        state["ticket"] = second.support.submit((42, 42), 1)
                finally:
                    first.preferences.close()
                    second.preferences.close()
                with test.assertRaises(sqlite3.ProgrammingError):
                    first.preferences.execute("SELECT 1")

            def stop(self):
                stopped.append(self.database_path)

        for configured in (None, ":memory:"):
            runs.clear()
            stopped.clear()
            with patch.dict(os.environ, {}, clear=False):
                if configured is None:
                    os.environ.pop("X5_PREFERENCES_DB", None)
                else:
                    os.environ["X5_PREFERENCES_DB"] = configured
                with (
                    patch("tempfile.TemporaryDirectory", side_effect=AssertionError("disk store used")),
                    patch.object(bot_module, "identity", return_value={"username": "X5Bot"}),
                    patch.object(bot_module, "from_environment", return_value=backend),
                    patch.object(bot_module, "ChatQueue", FakeQueue),
                ):
                    bot_module.poll(Mock())
                    bot_module.poll(Mock())

            first, second = runs
            self.assertIsInstance(first["path"], MemoryDatabase)
            self.assertIsInstance(second["path"], MemoryDatabase)
            self.assertNotEqual(str(first["path"]), str(second["path"]))
            self.assertFalse(first["same_connection"])
            self.assertEqual(first["db_files"], ["", ""])
            self.assertEqual(first["settings"], (False, True))
            self.assertEqual(first["dialog"], "ответ")
            self.assertEqual(first["pending_row"], (1,))
            self.assertIn("принято", first["ticket"])
            self.assertIn("Краткое описание", first["ticket"])
            self.assertEqual(first["other_chat"], ((True, True), None, "Обращение недоступно."))
            self.assertEqual(second["settings"], (True, True))
            self.assertIsNone(second["dialog"])
            self.assertEqual(second["ticket"], "Обращение недоступно.")
            self.assertIn(first["path"], stopped)
            self.assertIn(second["path"], stopped)

    def test_bot_poll_keeps_configured_file_mode(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            path.write_bytes(b"existing")
            with patch.dict(os.environ, {"X5_PREFERENCES_DB": str(path)}):
                with bot_module.preferences_database() as configured:
                    self.assertEqual(configured, str(path))
            self.assertTrue(path.exists())


class UncertainApi(SilentApi):
    def __init__(self):
        super().__init__()
        self.rich_attempts = 0

    def call(self, method, fields=None, **options):
        if method == "sendRichMessage":
            with self.lock:
                self.calls.append((method, dict(fields or {})))
                self.rich_attempts += 1
                attempt = self.rich_attempts
            if attempt == 1:
                raise ApiError("sendRichMessage")
            return {"message_id": 70, "date": 100}
        return super().call(method, fields, **options)


def journal_state(path):
    with closing(sqlite3.connect(path)) as connection:
        offset = connection.execute(
            "SELECT next_offset FROM poll_state WHERE singleton=1",
        ).fetchone()[0]
        rows = [row[0] for row in connection.execute(
            "SELECT update_id FROM update_journal ORDER BY update_id",
        )]
    return offset, rows


class ChatQueueTests(unittest.TestCase):
    def make_queue(self, probe, *, api=None, database_path=":memory:", workers=4, **kwargs):
        queue = ChatQueue(
            api or SilentApi(), "bot", probe.factory, database_path=database_path,
            workers=workers, poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
            **kwargs,
        )
        self.addCleanup(queue.stop)
        queue.start()
        return queue

    def test_a1_slow_b1_fast_a2_fifo_and_prefix_offset(self):
        release_a1 = threading.Event()
        release_a2 = threading.Event()

        def behavior(update, interface):
            if update["update_id"] == 1:
                release_a1.wait(10)
            elif update["update_id"] == 3:
                release_a2.wait(10)

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=4)
        self.addCleanup(release_a1.set)
        self.addCleanup(release_a2.set)
        self.assertTrue(queue.submit(message_update(1, 101)))
        self.assertTrue(queue.submit(message_update(2, 102)))
        self.assertTrue(queue.submit(message_update(3, 101)))

        self.assertTrue(wait_until(lambda: 2 in probe.finished))
        self.assertTrue(wait_until(lambda: 1 in probe.started))
        self.assertNotIn(3, probe.started)
        self.assertEqual(queue.offset, 0)

        release_a1.set()
        self.assertTrue(wait_until(lambda: 1 in probe.finished))
        self.assertTrue(wait_until(lambda: 3 in probe.started))
        self.assertTrue(wait_until(lambda: queue.offset == 3))
        self.assertNotIn(3, probe.finished)

        release_a2.set()
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(queue.offset, 4)
        self.assertEqual(probe.calls.count(1), 1)
        self.assertEqual(probe.calls.count(2), 1)
        self.assertEqual(probe.calls.count(3), 1)
        chat_a = [uid for uid in probe.calls if uid in (1, 3)]
        self.assertEqual(chat_a, [1, 3])

    def test_callback_shares_chat_fifo_and_other_chat_is_not_blocked(self):
        release = threading.Event()

        def behavior(update, interface):
            if update["update_id"] == 1:
                release.wait(10)

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=4)
        self.addCleanup(release.set)
        self.assertTrue(queue.submit(message_update(1, 7)))
        callback = callback_update(2, 7, "help")
        self.assertEqual(chat_key(callback), 7)
        self.assertTrue(queue.submit(callback))
        self.assertTrue(queue.submit(callback_update(3, 8, "help")))

        self.assertTrue(wait_until(lambda: 3 in probe.finished))
        self.assertNotIn(2, probe.started)
        release.set()
        self.assertTrue(queue.wait_idle(3))
        self.assertLess(probe.calls.index(3), probe.calls.index(2))
        self.assertLess(probe.calls.index(1), probe.calls.index(2))
        self.assertEqual(queue.offset, 4)

    def test_poller_deduplicates_unconfirmed_replay_and_uses_completed_prefix_offset(self):
        release = threading.Event()

        def behavior(update, interface):
            if update["update_id"] == 1:
                release.wait(10)

        probe = Probe(behavior)
        api = ScriptedApi([
            [message_update(1, 101), message_update(2, 102)],
            [message_update(1, 101), message_update(2, 102), message_update(3, 102)],
        ])
        queue = self.make_queue(probe, api=api, workers=2)
        self.addCleanup(release.set)
        self.assertEqual(queue.poll_once(), 2)
        self.assertTrue(wait_until(lambda: 2 in probe.finished))
        self.assertEqual(queue.offset, 0)

        self.assertEqual(queue.poll_once(), 1)
        self.assertTrue(wait_until(lambda: 3 in probe.finished))
        self.assertEqual(probe.calls.count(1), 1)
        self.assertEqual(probe.calls.count(2), 1)
        self.assertEqual(probe.calls.count(3), 1)
        self.assertEqual(queue.offset, 0)

        release.set()
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(queue.offset, 4)
        offsets = [fields["offset"] for method, fields in api.calls if method == "getUpdates"]
        self.assertEqual(offsets, [0, 0])

    def test_saturation_total_limit_blocks_without_loss(self):
        gate = threading.Event()

        def behavior(update, interface):
            gate.wait(10)

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=4)
        self.addCleanup(gate.set)
        for update_id in range(1, TOTAL_LIMIT + 1):
            self.assertTrue(queue.submit(message_update(update_id, 1000 + update_id)))

        blocked = threading.Thread(target=queue.submit, args=(message_update(33, 2000),))
        blocked.start()
        blocked.join(0.15)
        self.assertTrue(blocked.is_alive(), "33-е обновление должно ждать освобождения места")

        gate.set()
        blocked.join(3)
        self.assertFalse(blocked.is_alive())
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(sorted(probe.calls), list(range(1, 34)))
        self.assertEqual(queue.offset, 34)

    def test_saturation_per_chat_limit_keeps_fifo_without_loss(self):
        gate = threading.Event()

        def behavior(update, interface):
            gate.wait(10)

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=4)
        self.addCleanup(gate.set)
        for update_id in range(1, CHAT_LIMIT + 1):
            self.assertTrue(queue.submit(message_update(update_id, 7)))

        blocked = threading.Thread(target=queue.submit, args=(message_update(9, 7),))
        blocked.start()
        blocked.join(0.15)
        self.assertTrue(blocked.is_alive(), "9-е обновление чата должно ждать лимит 8")

        gate.set()
        blocked.join(3)
        self.assertFalse(blocked.is_alive())
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(probe.calls, list(range(1, 10)))
        self.assertEqual(queue.offset, 10)

    def test_saturated_chat_does_not_starve_other_chat_in_same_poll_batch(self):
        release_a1 = threading.Event()

        def behavior(update, interface):
            if update["update_id"] == 1:
                release_a1.wait(10)

        probe = Probe(behavior)
        batch = [message_update(update_id, 101) for update_id in range(1, 10)]
        batch.append(message_update(20, 202))
        api = ScriptedApi([batch])
        queue = self.make_queue(probe, api=api, workers=4)
        self.addCleanup(release_a1.set)
        results = []
        poller = threading.Thread(target=lambda: results.append(queue.poll_once()))
        poller.start()
        try:
            self.assertTrue(wait_until(lambda: 1 in probe.started))
            self.assertTrue(
                wait_until(lambda: 20 in probe.started, 0.35),
                "обновление другого чата должно стартовать при насыщении A",
            )
            self.assertNotIn(2, probe.started)
            self.assertNotIn(9, probe.started)
            self.assertEqual(queue.offset, 0)
            self.assertTrue(wait_until(lambda: 20 in probe.finished))
            # B20 завершился, но prefix A1..A9 не завершён: offset не двигается.
            self.assertEqual(queue.offset, 0)
            self.assertTrue(poller.is_alive())
        finally:
            release_a1.set()
        poller.join(3)
        self.assertFalse(poller.is_alive())
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(results, [10])
        self.assertEqual(queue.offset, 21)
        chat_a = [uid for uid in probe.calls if uid < 10]
        self.assertEqual(chat_a, list(range(1, 10)))
        self.assertEqual(probe.calls.count(20), 1)

    def test_poller_batch_larger_than_queue_capacity_is_not_lost(self):
        probe = Probe()
        batch = [message_update(update_id, 500 + update_id) for update_id in range(1, 37)]
        api = ScriptedApi([batch])
        queue = self.make_queue(probe, api=api, workers=4)
        self.assertEqual(queue.poll_once(), 36)
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(sorted(probe.calls), list(range(1, 37)))
        self.assertEqual(queue.offset, 37)

    def test_gapped_update_ids_advance_only_over_received_completed_prefix(self):
        release = threading.Event()

        def behavior(update, interface):
            if update["update_id"] == 100:
                release.wait(10)

        probe = Probe(behavior)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "queue.sqlite3"
            queue = self.make_queue(probe, database_path=path, workers=4)
            self.addCleanup(release.set)
            try:
                queue.submit(message_update(100, 1))
                queue.submit(message_update(105, 2))
                queue.submit(message_update(110, 3))
                self.assertTrue(wait_until(lambda: 105 in probe.finished))
                self.assertTrue(wait_until(lambda: 110 in probe.finished))
                self.assertEqual(queue.offset, 0)
                release.set()
                self.assertTrue(queue.wait_idle(3))
                self.assertEqual(queue.offset, 111)
                self.assertEqual(sorted(probe.calls), [100, 105, 110])
            finally:
                release.set()
                queue.stop()

            self.assertEqual(journal_state(path), (111, []))
            with closing(sqlite3.connect(path)) as connection:
                columns = [row[1] for row in connection.execute(
                    "PRAGMA table_info(update_journal)",
                )]
            self.assertEqual(columns, ["update_id"])

    def test_restart_skips_completed_ids_from_journal_without_payload(self):
        release_200 = threading.Event()
        probe1 = Probe(lambda update, interface: (
            release_200.wait(10) if update["update_id"] == 200 else None
        ))
        with TemporaryDirectory() as temp:
            path = Path(temp) / "queue.sqlite3"
            queue1 = ChatQueue(
                SilentApi(), "bot", probe1.factory, database_path=path, workers=4,
                poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
            )
            self.addCleanup(queue1.stop)
            queue1.start()
            try:
                queue1.submit(message_update(200, 1, "payload-не-для-журнала"))
                queue1.submit(message_update(205, 2))
                self.assertTrue(wait_until(lambda: 205 in probe1.finished))
                self.assertTrue(wait_until(lambda: journal_state(path) == (0, [205]), 3))
                self.assertEqual(queue1.offset, 0)

                probe2 = Probe()
                api2 = ScriptedApi([[
                    message_update(200, 1, "payload-не-для-журнала"),
                    message_update(205, 2),
                    message_update(206, 3),
                ]])
                queue2 = ChatQueue(
                    api2, "bot", probe2.factory, database_path=path, workers=4,
                    poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
                )
                self.addCleanup(queue2.stop)
                queue2.start()
                self.assertEqual(queue2.offset, 0)
                self.assertEqual(queue2.poll_once(), 2)
                self.assertTrue(queue2.wait_idle(3))
                self.assertEqual(queue2.offset, 207)
                self.assertEqual(probe2.calls, [200, 206])
                queue2.stop()
                self.assertEqual(journal_state(path), (207, []))
            finally:
                release_200.set()

            self.assertTrue(wait_until(lambda: 200 in probe1.finished, 3))
            queue1.stop()
            self.assertEqual(journal_state(path), (207, []))
            with closing(sqlite3.connect(path)) as connection:
                dump = "\n".join(connection.iterdump())
            self.assertNotIn("payload-не-для-журнала", dump)

    def test_roles_photos_and_transient_dialog_state_survive_batches(self):
        seen = []

        def behavior(update, interface):
            if update["update_id"] == 1:
                interface.roles[42] = "director"
                interface.photos[(42, 42, 7)] = (10**9, "photo")
                interface.dialog.files[((42, 42), 7)] = (10**9, "context", True)
            elif update["update_id"] == 2:
                seen.append((
                    interface.roles.get(42),
                    interface.photos.get((42, 42, 7)),
                    interface.dialog.files.get(((42, 42), 7)),
                ))
                interface.roles[42] = "buyer"
            elif update["update_id"] == 3:
                seen.append((interface.roles.get(42),))

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=1)
        for update_id in (1, 2, 3):
            self.assertTrue(queue.submit(message_update(update_id, 42)))
            self.assertTrue(queue.wait_idle(3))
        self.assertEqual(seen[0], ("director", (10**9, "photo"), (10**9, "context", True)))
        self.assertEqual(seen[1], ("buyer",))

    def test_real_dialog_store_files_survive_batches_and_new_worker(self):
        observed = []
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"

            def factory():
                interface = Interface(None, path)

                def handle(api, username, update):
                    update_id = update["update_id"]
                    if update_id == 1:
                        interface.dialog.record(
                            (42, 42), 7, [8],
                            DialogContext("buyer", ("вопрос",), "ответ", (), (), transient=True),
                            pending=True,
                        )
                        observed.append(("record", sorted(interface.dialog.files)))
                    elif update_id == 2:
                        context = interface.dialog.context((42, 42), None)
                        key = ((42, 42), 7)
                        observed.append((
                            "check",
                            context is not None and context.transient and context.answer,
                            interface.dialog.files.get(key),
                            interface.dialog.files.get(((42, 42), 8)),
                        ))

                interface.handle = handle
                return interface

            queue = ChatQueue(
                SilentApi(), "bot", factory, database_path=path, workers=2,
                poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
            )
            try:
                queue.start()
                self.assertTrue(queue.submit(message_update(1, 42)))
                self.assertTrue(queue.wait_idle(3))

                self.assertEqual(observed[0], ("record", [((42, 42), 7), ((42, 42), 8)]))
                snapshot = queue._chat_states.get(42)
                self.assertIsNotNone(snapshot)
                self.assertEqual(
                    set(snapshot["files"]), {((42, 42), 7), ((42, 42), 8)},
                )

                self.assertTrue(queue.submit(message_update(2, 42)))
                self.assertTrue(queue.wait_idle(3))
                status, answer, entry_7, entry_8 = observed[1]
                self.assertEqual(status, "check")
                self.assertEqual(answer, "ответ")
                self.assertIsNotNone(entry_7)
                self.assertIsNotNone(entry_8)

                fresh = Interface(None, path)
                try:
                    queue._restore_chat_state(fresh, 42)
                    self.assertEqual(
                        set(fresh.dialog.files), {((42, 42), 7), ((42, 42), 8)},
                    )
                    restored = fresh.dialog.context((42, 42), None)
                    self.assertIsNotNone(restored)
                    self.assertTrue(restored.transient)
                    queue._clear_chat_state(fresh, 42)
                    self.assertEqual(fresh.dialog.files, {})
                finally:
                    fresh.preferences.close()
            finally:
                queue.stop()

    def test_callback_through_real_interface_preserves_chat_state_between_batches(self):
        api = CallbackApi()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            queue = ChatQueue(
                api, "bot", lambda: Interface(None, path), database_path=path,
                workers=2, poll_pause=0.001,
            )
            try:
                queue.start()
                self.assertTrue(queue.submit(callback_update(1, 42, "role:director")))
                self.assertTrue(queue.wait_idle(3))
                self.assertTrue(queue.submit(callback_update(2, 42, "examples")))
                self.assertTrue(queue.wait_idle(3))
                self.assertEqual(queue.offset, 3)
            finally:
                queue.stop()

        methods = [method for method, _ in api.calls]
        self.assertEqual(methods.count("answerCallbackQuery"), 2)
        edits = [fields for method, fields in api.calls if method == "editMessageText"]
        self.assertEqual(len(edits), 2)
        self.assertIn("Директор магазина", edits[0]["text"])
        self.assertIn("Директор магазина", edits[1]["text"])
        self.assertIn("примеры вопросов", edits[1]["text"])

    def test_each_worker_has_own_interface_and_sqlite_connection_on_worker_thread(self):
        api = CallbackApi()
        lock = threading.Lock()
        factory_threads = []
        connection_ids = []
        handled_threads = []
        main_thread = threading.get_ident()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"

            def factory():
                inner = Interface(None, path)
                with lock:
                    factory_threads.append(threading.get_ident())
                    connection_ids.append(id(inner.preferences))
                proxy = ThreadProxy(inner)
                original = proxy.handle

                def handle(api, username, update):
                    with lock:
                        handled_threads.append(threading.get_ident())
                    return original(api, username, update)

                proxy.handle = handle
                return proxy

            queue = ChatQueue(
                api, "bot", factory, database_path=path, workers=4, poll_pause=0.001,
            )
            try:
                queue.start()
                self.assertEqual(len(factory_threads), 4)
                self.assertEqual(len(set(factory_threads)), 4)
                self.assertNotIn(main_thread, factory_threads)
                self.assertEqual(len(set(connection_ids)), 4)

                self.assertTrue(queue.submit(callback_update(1, 42, "help")))
                self.assertTrue(queue.wait_idle(3))
                self.assertEqual(queue.offset, 2)
                self.assertTrue(handled_threads)
                self.assertTrue(set(handled_threads).issubset(set(factory_threads)))
            finally:
                queue.stop()

    def test_rate_limit_retries_after_retry_after_and_keeps_chat_fifo(self):
        attempts = []

        def behavior(update, interface):
            if update["update_id"] == 1:
                attempts.append(time.monotonic())
                if len(attempts) == 1:
                    raise ApiError("sendRichMessage", 429, 0.05)

        probe = Probe(behavior)
        queue = self.make_queue(probe, workers=4)
        self.assertTrue(queue.submit(message_update(1, 301)))
        self.assertTrue(queue.submit(message_update(2, 301)))
        self.assertTrue(queue.submit(message_update(3, 302)))

        self.assertTrue(wait_until(lambda: 3 in probe.finished))
        self.assertNotIn(2, probe.started)
        self.assertTrue(wait_until(lambda: 1 in probe.finished))
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(probe.calls.count(1), 2)
        self.assertEqual(probe.calls.count(2), 1)
        self.assertEqual(probe.calls.count(3), 1)
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.05)
        chat_301 = [uid for uid in probe.calls if uid in (1, 2)]
        self.assertEqual(chat_301, [1, 1, 2])
        self.assertLess(probe.calls.index(3), probe.calls.index(2))
        self.assertEqual(queue.offset, 4)

    def test_uncertain_send_marked_unknown_is_replayed_without_duplicate_delivery(self):
        backend = Mock()
        backend.knowledge.registry.resolve.return_value = "buyer"
        backend.answer.return_value = Answer("Ответ")
        api = UncertainApi()
        with TemporaryDirectory() as temp:
            path = Path(temp) / "preferences.sqlite3"
            queue = ChatQueue(
                api, "bot", lambda: Interface(backend, path), database_path=path,
                workers=2, poll_pause=0.001, retry_pause=0.01,
            )
            try:
                queue.start()
                self.assertTrue(queue.submit(message_update(500, 42)))
                self.assertTrue(queue.wait_idle(3))
                self.assertEqual(queue.offset, 501)
                self.assertEqual(backend.answer.call_count, 1)
                self.assertEqual(api.rich_attempts, 1)
                with closing(sqlite3.connect(path)) as connection:
                    statuses = connection.execute(
                        "SELECT status FROM delivery_cache",
                    ).fetchall()
                self.assertEqual(statuses, [("unknown",)])
            finally:
                queue.stop()
            self.assertEqual(journal_state(path), (501, []))

    def test_permanent_errors_do_not_stall_chat_or_offset(self):
        def behavior(update, interface):
            update_id = update["update_id"]
            if update_id == 1:
                raise ApiError("answerCallbackQuery", 400)
            if update_id == 2:
                raise ApiError("sendMessage", 403)
            if update_id == 3:
                raise RuntimeError("boom")

        probe = Probe(behavior)
        api = SilentApi()
        queue = self.make_queue(probe, api=api, workers=2)
        for update_id in range(1, 5):
            self.assertTrue(queue.submit(message_update(update_id, 55)))
        self.assertTrue(queue.wait_idle(3))
        self.assertEqual(probe.calls, [1, 2, 3, 4])
        self.assertEqual(queue.offset, 5)
        notices = [fields for method, fields in api.calls if method == "sendMessage"]
        self.assertEqual(len(notices), 1)
        self.assertIn("Не удалось обработать", notices[0]["text"])

    def test_memory_preferences_are_shared_by_workers_keep_fifo_and_close(self):
        backend = Mock()
        backend.models.summarize_ticket.return_value = "Краткое описание"
        api = CallbackApi()
        with patch.dict(os.environ, {"X5_PREFERENCES_DB": ":memory:"}):
            with bot_module.preferences_database() as path:
                self.assertIsInstance(path, MemoryDatabase)
                queue = ChatQueue(
                    api, "bot", bot_module.interface_factory(backend, path), database_path=path,
                    workers=2, poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
                )
                try:
                    queue.start()
                    self.assertTrue(queue.submit(callback_update(1, 42, "settings:streaming")))
                    self.assertTrue(queue.submit(callback_update(2, 42, "settings:streaming")))
                    self.assertTrue(queue.wait_idle(3))
                    self.assertEqual(queue.offset, 3)
                    edits = [fields for method, fields in api.calls if method == "editMessageText"]
                    self.assertEqual([fields["message_id"] for fields in edits], [501, 502])
                    labels = [
                        [button["text"] for row in fields["reply_markup"]["inline_keyboard"] for button in row]
                        for fields in edits
                    ]
                    self.assertIn("Показ по мере набора: выкл", labels[0][0])
                    self.assertIn("Показ по мере набора: вкл", labels[1][0])
                    reopened = Interface(backend, path)
                    try:
                        db_files = [
                            row[2]
                            for row in reopened.preferences.execute("PRAGMA database_list").fetchall()
                        ]
                        self.assertTrue(all(value == "" for value in db_files))
                        self.assertEqual(
                            reopened.preferences.execute(
                                "SELECT streaming, sources FROM preferences WHERE chat_id=42",
                            ).fetchone(),
                            (1, 1),
                        )
                    finally:
                        reopened.preferences.close()
                finally:
                    queue.stop()
                with self.assertRaises(sqlite3.ProgrammingError):
                    queue.journal.connection.execute("SELECT 1")
                with closing(sqlite3.connect(str(path), uri=True)) as fresh:
                    self.assertEqual(
                        fresh.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                        [],
                    )

    def test_memory_store_passes_settings_dialog_pending_and_tickets_between_workers(self):
        backend = Mock()
        backend.models.summarize_ticket.return_value = "Краткое описание"
        shared = {"written": threading.Event(), "release": threading.Event()}
        guard = threading.Lock()
        factory_threads = []
        connection_ids = []
        with patch.dict(os.environ, {"X5_PREFERENCES_DB": ":memory:"}):
            with bot_module.preferences_database() as path:
                base_factory = bot_module.interface_factory(backend, path)

                def factory():
                    interface = base_factory()
                    with guard:
                        factory_threads.append(threading.get_ident())
                        connection_ids.append(id(interface.preferences))

                    def handle(api, username, update):
                        update_id = update["update_id"]
                        if update_id == 20:
                            shared["writer_thread"] = threading.get_ident()
                            interface.callback_page("settings:streaming", 43)
                            interface.dialog.record(
                                (43, 43), 7, [8],
                                DialogContext("buyer", ("вопрос",), "ответ", (), ()),
                                pending=True,
                            )
                            shared["ticket"] = interface.support.offer(
                                (43, 43), 7, "buyer", ["Вопрос"],
                            )
                            shared["written"].set()
                            shared["release"].wait(5)
                        elif update_id == 21:
                            shared["written"].wait(5)
                            shared["reader_thread"] = threading.get_ident()
                            context = interface.dialog.context((43, 43), None)
                            shared["settings"] = interface.preferences_for(43)
                            shared["dialog"] = context.answer if context else None
                            shared["pending"] = interface.preferences.execute(
                                "SELECT pending FROM dialog_turns "
                                "WHERE chat_id=43 AND sender_id=43 AND message_id=7",
                            ).fetchone()
                            shared["ticket_result"] = interface.support.submit(
                                (43, 43), shared["ticket"],
                            )
                            shared["other_chat"] = (
                                interface.preferences_for(44),
                                interface.dialog.context((44, 44), None),
                                interface.support.submit((44, 44), shared["ticket"]),
                            )
                            shared["release"].set()
                        else:
                            raise AssertionError(update_id)

                    interface.handle = handle
                    return interface

                queue = ChatQueue(
                    SilentApi(), "bot", factory, database_path=path, workers=2,
                    poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
                )
                self.addCleanup(shared["release"].set)
                queue.start()
                try:
                    self.assertTrue(queue.submit(message_update(20, 43)))
                    self.assertTrue(shared["written"].wait(3))
                    self.assertTrue(queue.submit(message_update(21, 44)))
                    self.assertTrue(shared["release"].wait(5))
                    self.assertTrue(queue.wait_idle(3))
                finally:
                    shared["release"].set()
                    queue.stop()
                self.assertNotEqual(shared["writer_thread"], shared["reader_thread"])
                self.assertEqual(len(set(factory_threads)), 2)
                self.assertEqual(len(set(connection_ids)), 2)
                self.assertEqual(shared["settings"], (False, True))
                self.assertEqual(shared["dialog"], "ответ")
                self.assertEqual(shared["pending"], (1,))
                self.assertIn("принято", shared["ticket_result"])
                self.assertIn("Краткое описание", shared["ticket_result"])
                self.assertEqual(shared["other_chat"], ((True, True), None, "Обращение недоступно."))

    def test_memory_connections_serialize_concurrent_writes_without_locked_errors(self):
        backend = Mock()
        backend.models.summarize_ticket.return_value = "Краткое описание"
        errors = []
        guard = threading.Lock()
        with patch.dict(os.environ, {"X5_PREFERENCES_DB": ":memory:"}):
            with bot_module.preferences_database() as path:
                observer = Interface(None, path)
                self.addCleanup(observer.preferences.close)

                def writer(worker):
                    interface = None
                    try:
                        interface = Interface(backend, path)
                        chat = 1000 + worker
                        for number in range(31):
                            interface.callback_page("settings:streaming", chat)
                            interface.dialog.record(
                                (chat, chat), number + 1, [number + 1001],
                                DialogContext("buyer", ("вопрос",), "ответ", (), ()),
                                pending=False,
                            )
                            interface.support.offer((chat, chat), number + 1, "buyer", ["Вопрос"])
                    except Exception as error:
                        with guard:
                            errors.append((worker, type(error).__name__, str(error)))
                    finally:
                        if interface is not None:
                            interface.preferences.close()

                threads = [threading.Thread(target=writer, args=(index,)) for index in range(4)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
                self.assertFalse(any(thread.is_alive() for thread in threads))
                self.assertEqual(errors, [])
                self.assertTrue(all(
                    row[2] == ""
                    for row in observer.preferences.execute("PRAGMA database_list").fetchall()
                ))
                self.assertEqual(
                    observer.preferences.execute("SELECT COUNT(*) FROM preferences").fetchone(), (4,),
                )
                self.assertEqual(
                    observer.preferences.execute("SELECT DISTINCT streaming FROM preferences").fetchall(),
                    [(0,)],
                )
                self.assertEqual(
                    observer.preferences.execute("SELECT COUNT(*) FROM dialog_turns").fetchone(),
                    (4 * 31 * 2,),
                )
                self.assertEqual(
                    observer.preferences.execute("SELECT COUNT(*) FROM support_tickets").fetchone(),
                    (4 * 31,),
                )

    def test_stop_timeout_keeps_memory_store_until_active_handler_exits_then_closes(self):
        backend = Mock()
        started = threading.Event()
        release = threading.Event()
        with patch.dict(os.environ, {"X5_PREFERENCES_DB": ":memory:"}):
            with bot_module.preferences_database() as path:
                base_factory = bot_module.interface_factory(backend, path)

                def factory():
                    interface = base_factory()

                    def handle(api, username, update):
                        interface.callback_page("settings:streaming", 42)
                        started.set()
                        release.wait(10)

                    interface.handle = handle
                    return interface

                queue = ChatQueue(
                    SilentApi(), "bot", factory, database_path=path, workers=2,
                    poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
                )
                self.addCleanup(release.set)
                queue.start()
                try:
                    self.assertTrue(queue.submit(message_update(1, 42)))
                    self.assertTrue(started.wait(3))
                    before = time.monotonic()
                    queue.stop(timeout=0.05)
                    self.assertLess(time.monotonic() - before, 1.0)
                    self.assertTrue(any(thread.is_alive() for thread in queue._threads))
                    self.assertEqual(
                        queue.journal.connection.execute(
                            "SELECT next_offset FROM poll_state WHERE singleton=1",
                        ).fetchone(),
                        (0,),
                    )
                    with closing(sqlite3.connect(str(path), uri=True)) as probe:
                        self.assertEqual(
                            probe.execute(
                                "SELECT streaming, sources FROM preferences WHERE chat_id=42",
                            ).fetchone(),
                            (0, 1),
                        )
                        self.assertTrue(all(
                            row[2] == "" for row in probe.execute("PRAGMA database_list").fetchall()
                        ))
                finally:
                    release.set()
                    queue.stop()
                self.assertFalse(any(thread.is_alive() for thread in queue._threads))
                with self.assertRaises(sqlite3.ProgrammingError):
                    queue.journal.connection.execute("SELECT 1")
                with closing(sqlite3.connect(str(path), uri=True)) as fresh:
                    self.assertEqual(
                        fresh.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                        [],
                    )

    def test_poll_level_rate_limit_recovers_in_run_loop(self):
        probe = Probe()
        api = ScriptedApi([
            ApiError("getUpdates", 429, 0.02),
            [message_update(1, 99)],
        ])
        queue = ChatQueue(
            api, "bot", probe.factory, database_path=":memory:", workers=2,
            poll_pause=0.001, retry_pause=0.01, poll_backoff=0.01,
        )
        self.addCleanup(queue.stop)
        thread = threading.Thread(target=queue.run, daemon=True)
        thread.start()
        self.assertTrue(wait_until(lambda: 1 in probe.finished))
        self.assertTrue(wait_until(lambda: queue.offset == 2))
        queue.request_stop()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(probe.calls, [1])
        gets = [fields for method, fields in api.calls if method == "getUpdates"]
        self.assertGreaterEqual(len(gets), 2)
        self.assertEqual(gets[0]["offset"], 0)
        self.assertEqual(gets[1]["offset"], 0)


if __name__ == "__main__":
    unittest.main()
