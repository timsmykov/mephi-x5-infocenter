"""Single Telegram poller with a bounded per-chat FIFO worker pool.

The poller is the only thread calling getUpdates.  Workers handle updates from
different chats in parallel, but updates for one chat always run one at a time
and in arrival order.  A small SQLite journal stores completed update ids (no
payloads) and the confirmed offset so a restart does not repeat completed work.
"""
from collections import deque
from dataclasses import dataclass
import sqlite3
import sys
import threading
from time import monotonic
from uuid import uuid4

from telegram_api import ApiError

WORKERS = 4
TOTAL_LIMIT = 32
CHAT_LIMIT = 8
POLL_TIMEOUT = 25
POLL_READ_TIMEOUT = 35
POLL_PAUSE = 0.05
POLL_BACKOFF = 5.0
RETRY_PAUSE = 5.0
RATE_LIMIT_CUSHION = 0.01
ALLOWED_UPDATES = ("message", "callback_query")


class MemoryDatabase(str):
    """Internal URI for one strictly in-memory, shared-cache SQLite store."""

    def __new__(cls):
        uri = f"file:x5-memory-{uuid4().hex}?mode=memory&cache=shared"
        database = super().__new__(cls, uri)
        database.lock = threading.RLock()
        return database


class BufferedCursor:
    """Cursor-like result for reads completed while the shared lock is held."""

    def __init__(self, rows, description, lastrowid=None):
        self._rows = list(rows)
        self._index = 0
        self.description = description
        self.lastrowid = lastrowid
        self.rowcount = -1
        self.arraysize = 1

    def fetchone(self):
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    def fetchmany(self, size=None):
        size = self.arraysize if size is None else size
        rows = self._rows[self._index:self._index + size]
        self._index += len(rows)
        return rows

    def fetchall(self):
        rows = self._rows[self._index:]
        self._index = len(self._rows)
        return rows

    def __iter__(self):
        while True:
            row = self.fetchone()
            if row is None:
                return
            yield row

    def close(self):
        self._rows = []
        self._index = 0


class LockedConnection(sqlite3.Connection):
    """SQLite connection serialized by the shared lock of a memory database.

    Shared-cache SQLite reports SQLITE_LOCKED instead of waiting on concurrent
    table writes.  One re-entrant lock is therefore shared by all connections
    of a memory store and is held for each transaction or read.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sync_lock = None
        self._tx_hold = False
        self._with_holds = 0

    def _holds(self):
        return self._tx_hold or self._with_holds > 0

    def _run(self, method, *args, **kwargs):
        if self._holds():
            return method(*args, **kwargs)
        self._sync_lock.acquire()
        keep = False
        try:
            result = method(*args, **kwargs)
            if self.in_transaction:
                self._tx_hold = True
                keep = True
            return result
        finally:
            if not keep:
                self._sync_lock.release()

    def execute(self, *args, **kwargs):
        if self._holds():
            cursor = super().execute(*args, **kwargs)
            if cursor.description is None:
                return cursor
            rows = cursor.fetchall()
            description = cursor.description
            lastrowid = cursor.lastrowid
            cursor.close()
            return BufferedCursor(rows, description, lastrowid)
        self._sync_lock.acquire()
        keep = False
        try:
            cursor = super().execute(*args, **kwargs)
            if cursor.description is None:
                if self.in_transaction:
                    self._tx_hold = True
                    keep = True
                return cursor
            rows = cursor.fetchall()
            description = cursor.description
            lastrowid = cursor.lastrowid
            cursor.close()
            return BufferedCursor(rows, description, lastrowid)
        finally:
            if not keep:
                self._sync_lock.release()

    def executemany(self, *args, **kwargs):
        return self._run(super().executemany, *args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self._run(super().executescript, *args, **kwargs)

    def commit(self):
        if self._tx_hold:
            try:
                return super().commit()
            finally:
                self._tx_hold = False
                self._sync_lock.release()
        if self._with_holds:
            return super().commit()
        self._sync_lock.acquire()
        try:
            return super().commit()
        finally:
            self._sync_lock.release()

    def rollback(self):
        if self._tx_hold:
            try:
                return super().rollback()
            finally:
                self._tx_hold = False
                self._sync_lock.release()
        if self._with_holds:
            return super().rollback()
        self._sync_lock.acquire()
        try:
            return super().rollback()
        finally:
            self._sync_lock.release()

    def close(self):
        if self._tx_hold:
            try:
                return super().close()
            finally:
                self._tx_hold = False
                self._sync_lock.release()
        if self._with_holds:
            return super().close()
        self._sync_lock.acquire()
        try:
            return super().close()
        finally:
            self._sync_lock.release()

    def __enter__(self):
        self._sync_lock.acquire()
        self._with_holds += 1
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            return super().__exit__(exc_type, exc, traceback)
        finally:
            if self._tx_hold and not self.in_transaction:
                self._tx_hold = False
                self._sync_lock.release()
            self._with_holds -= 1
            self._sync_lock.release()


def open_memory_database(database, *, cross_thread=False):
    """Open a locked connection to an internal MemoryDatabase URI."""
    if not isinstance(database, MemoryDatabase):
        raise TypeError("Memory connection requires an internal MemoryDatabase.")
    connection = sqlite3.connect(
        str(database), uri=True, timeout=5.0,
        check_same_thread=not cross_thread, factory=LockedConnection,
    )
    connection._sync_lock = database.lock
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA temp_store=MEMORY")
    return connection


def chat_key(update):
    """Return the chat id used for FIFO ordering, or None if unavailable."""
    callback = update.get("callback_query")
    message = callback.get("message") if isinstance(callback, dict) else update.get("message")
    if not isinstance(message, dict):
        return None
    chat = message.get("chat")
    if isinstance(chat, dict) and "id" in chat:
        return chat["id"]
    return None


@dataclass(frozen=True)
class UpdateEntry:
    update_id: int
    chat: object
    update: dict


class UpdateJournal:
    """SQLite storage for completed update ids and the confirmed offset.

    The journal holds identifiers only: no Telegram message payload, text or
    user data.  Every worker opens its own connection; the poller connection is
    guarded by a lock because it may be used by a test runner thread.
    """

    def __init__(self, database_path):
        if isinstance(database_path, MemoryDatabase):
            self.memory = database_path
            self.database = str(database_path)
            self.uri = True
        elif database_path in (None, "", ":memory:"):
            self.memory = MemoryDatabase()
            self.database = str(self.memory)
            self.uri = True
        else:
            self.memory = None
            self.database = database_path
            self.uri = False
        self.lock = threading.Lock()
        self.connection = self.open(cross_thread=True)
        self._initialize()
        row = self.connection.execute(
            "SELECT next_offset FROM poll_state WHERE singleton=1",
        ).fetchone()
        self.offset = int(row[0])
        self.completed = {
            row[0] for row in self.connection.execute(
                "SELECT update_id FROM update_journal WHERE update_id >= ?", (self.offset,),
            )
        }

    def open(self, *, cross_thread=False):
        if self.memory is not None:
            return open_memory_database(self.memory, cross_thread=cross_thread)
        connection = sqlite3.connect(
            self.database, uri=False, timeout=5.0,
            check_same_thread=not cross_thread,
        )
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self):
        if not self.uri:
            try:
                self.connection.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS update_journal (
                update_id INTEGER PRIMARY KEY
            );
            CREATE TABLE IF NOT EXISTS poll_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                next_offset INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO poll_state (singleton, next_offset) VALUES (1, 0);
        """)

    def save(self, connection, update_id, offset):
        """Persist a completion and a monotonic offset in one short transaction."""
        with self.lock:
            with connection:
                if update_id is not None:
                    connection.execute(
                        "INSERT OR IGNORE INTO update_journal (update_id) VALUES (?)", (update_id,),
                    )
                connection.execute(
                    "UPDATE poll_state SET next_offset = MAX(next_offset, ?) WHERE singleton = 1",
                    (offset,),
                )
                connection.execute(
                    "DELETE FROM update_journal WHERE update_id < "
                    "(SELECT next_offset FROM poll_state WHERE singleton = 1)"
                )

    def close(self):
        with self.lock:
            try:
                self.connection.close()
            except sqlite3.Error:
                pass


class ChatQueue:
    """One poller, up to four workers, FIFO per chat and bounded admission."""

    def __init__(self, api, username, interface_factory, *, database_path=":memory:",
                 workers=WORKERS, total_limit=TOTAL_LIMIT, chat_limit=CHAT_LIMIT,
                 heartbeat=None, poll_pause=POLL_PAUSE, retry_pause=RETRY_PAUSE,
                 poll_backoff=POLL_BACKOFF):
        if workers < 1 or total_limit < 1 or chat_limit < 1:
            raise ValueError("Queue limits must be positive.")
        self.api = api
        self.username = username
        self.interface_factory = interface_factory
        self.workers = workers
        self.total_limit = total_limit
        self.chat_limit = chat_limit
        self.heartbeat = heartbeat
        self.poll_pause = poll_pause
        self.retry_pause = retry_pause
        self.poll_backoff = poll_backoff

        self._condition = threading.Condition()
        self._state_lock = threading.Lock()
        self._startup_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads = []
        self._workers_finished = 0
        self._started = False
        self._workers_ready = 0
        self._fatal = None
        self._announced = False

        if isinstance(database_path, MemoryDatabase):
            self.memory = database_path
        elif database_path in (None, "", ":memory:"):
            self.memory = MemoryDatabase()
        else:
            self.memory = None
        self.database_path = self.memory if self.memory is not None else database_path
        self.journal = UpdateJournal(self.database_path)
        self._offset = self.journal.offset
        self._journal_completed = set(self.journal.completed)
        self._order = deque()
        self._done = set()
        self._tracked = set()
        self._deferred = 0
        self._pending = {}
        self._chat_outstanding = {}
        self._outstanding = 0
        self._active = set()
        self._ready = deque()
        self._ready_set = set()
        self._chat_states = {}

    @property
    def offset(self):
        with self._condition:
            return self._offset

    def start(self):
        with self._condition:
            if self._started:
                return
            self._started = True
        for index in range(self.workers):
            thread = threading.Thread(
                target=self._worker_loop, name=f"chat-worker-{index + 1}", daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        with self._condition:
            while self._workers_ready < self.workers and self._fatal is None:
                self._condition.wait()
            if self._fatal is not None:
                error = self._fatal
            else:
                error = None
        if error is not None:
            self.stop()
            raise error

    def request_stop(self):
        self._stop.set()
        with self._condition:
            self._condition.notify_all()

    def stop(self, timeout=5.0):
        self.request_stop()
        deadline = monotonic() + timeout
        current = threading.current_thread()
        for thread in list(self._threads):
            if thread is current:
                continue
            thread.join(max(0.0, deadline - monotonic()))
        if not any(thread.is_alive() for thread in self._threads):
            self.journal.close()

    def _worker_finished(self):
        close_journal = False
        with self._condition:
            self._workers_finished += 1
            if self._stop.is_set() and self._workers_finished >= self.workers:
                close_journal = True
        if close_journal:
            self.journal.close()

    def close(self, timeout=5.0):
        self.stop(timeout)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop()
        return False

    def wait_idle(self, timeout=None):
        """Wait until all accepted updates have reached a terminal state."""
        deadline = None if timeout is None else monotonic() + timeout
        with self._condition:
            while True:
                idle = (
                    self._outstanding == 0 and not self._active and not self._ready
                    and not any(self._pending.values()) and self._deferred == 0
                )
                if idle:
                    return True
                if deadline is None:
                    self._condition.wait()
                else:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return False
                    self._condition.wait(remaining)

    def submit(self, update, *, block=True):
        """Accept an update without dropping it, waiting when the queue is full."""
        update_id = update["update_id"]
        persist_offset = None
        with self._condition:
            if self._stop.is_set():
                return False
            if update_id in self._tracked or update_id < self._offset:
                return False
            if update_id in self._journal_completed:
                # Completed before a restart: count it in the received sequence
                # so the confirmed offset can move past it without re-handling.
                self._order.append(update_id)
                self._tracked.add(update_id)
                self._done.add(update_id)
                before = self._offset
                self._advance_locked()
                if self._offset != before:
                    persist_offset = self._offset
                self._condition.notify_all()
                result = False
            else:
                chat = self._queue_key(update)
                if not self._has_capacity_locked(chat):
                    if not block:
                        return False
                    while not self._stop.is_set() and not self._has_capacity_locked(chat):
                        self._condition.wait()
                    if self._stop.is_set():
                        return False
                entry = UpdateEntry(update_id, chat, update)
                self._order.append(update_id)
                self._tracked.add(update_id)
                self._pending.setdefault(chat, deque()).append(entry)
                self._outstanding += 1
                self._chat_outstanding[chat] = self._chat_outstanding.get(chat, 0) + 1
                if chat not in self._active and chat not in self._ready_set:
                    self._ready.append(chat)
                    self._ready_set.add(chat)
                self._condition.notify_all()
                result = True
        if persist_offset is not None:
            self.journal.save(self.journal.connection, None, persist_offset)
        return result

    def _admit_locked(self, entry):
        chat = entry.chat
        self._pending.setdefault(chat, deque()).append(entry)
        self._outstanding += 1
        self._chat_outstanding[chat] = self._chat_outstanding.get(chat, 0) + 1
        if chat not in self._active and chat not in self._ready_set:
            self._ready.append(chat)
            self._ready_set.add(chat)
        self._condition.notify_all()

    def _accept_in_batch(self, update, deferred, deferred_chats):
        """Accept one polled update without blocking; defer only admission."""
        update_id = update["update_id"]
        persist_offset = None
        with self._condition:
            if self._stop.is_set():
                return False, None
            if update_id in self._tracked or update_id < self._offset:
                return False, None
            if update_id in self._journal_completed:
                # Completed before a restart: count it in the received sequence
                # so the confirmed offset can move past it without re-handling.
                self._order.append(update_id)
                self._tracked.add(update_id)
                self._done.add(update_id)
                before = self._offset
                self._advance_locked()
                if self._offset != before:
                    persist_offset = self._offset
                self._condition.notify_all()
                return False, persist_offset
            chat = self._queue_key(update)
            entry = UpdateEntry(update_id, chat, update)
            # Reserve the received sequence position before looking at later
            # updates, so a skipped update can never be confirmed by offset.
            self._order.append(update_id)
            self._tracked.add(update_id)
            if chat not in deferred_chats and self._has_capacity_locked(chat):
                self._admit_locked(entry)
                return True, None
            deferred_chats.add(chat)
            deferred.append(entry)
            self._deferred += 1
            self._condition.notify_all()
            return False, None

    def poll_once(self):
        """Make one getUpdates call and accept the batch in received order."""
        offset = self.offset
        updates = self.api.call(
            "getUpdates",
            {"offset": offset, "timeout": POLL_TIMEOUT, "allowed_updates": list(ALLOWED_UPDATES)},
            timeout=POLL_READ_TIMEOUT,
        )
        self._heartbeat_tick()
        if not self._announced:
            print(f"@{self.username}: Telegram принял запрос getUpdates", flush=True)
            self._announced = True
        before = self.offset
        accepted = 0
        deferred = []
        deferred_chats = set()
        persist_offset = None
        for update in updates:
            if self._stop.is_set():
                break
            result, offset_to_save = self._accept_in_batch(update, deferred, deferred_chats)
            if result:
                accepted += 1
            if offset_to_save is not None:
                persist_offset = offset_to_save if persist_offset is None else max(
                    persist_offset, offset_to_save,
                )
        if persist_offset is not None:
            self.journal.save(self.journal.connection, None, persist_offset)
        # A saturated chat must not starve other chats in the same batch:
        # the scan already admitted everything that had room, now wait for
        # capacity for the deferred tail in received order.
        for entry in deferred:
            with self._condition:
                while not self._stop.is_set() and not self._has_capacity_locked(entry.chat):
                    self._condition.wait()
                self._deferred -= 1
                if not self._stop.is_set():
                    self._admit_locked(entry)
                    accepted += 1
                self._condition.notify_all()
        if updates and accepted == 0 and self.offset == before:
            # Telegram repeats unconfirmed updates while the prefix is blocked.
            self._stop.wait(self.poll_pause)
        return accepted

    def run(self):
        """Run the single poller loop until stopped or a fatal error occurs."""
        if not self._started:
            self.start()
        try:
            while not self._stop.is_set():
                if self._fatal is not None:
                    break
                try:
                    self.poll_once()
                except ApiError as error:
                    if error.code == 409:
                        print("Опрос остановлен: Telegram сообщил о конфликте получателей.",
                              file=sys.stderr, flush=True)
                        return
                    if error.code in (401, 404):
                        raise
                    print(error, file=sys.stderr, flush=True)
                    self._stop.wait(max(self.poll_backoff, error.retry_after or 0))
                    continue
            fatal = self._fatal
            if fatal is not None:
                if isinstance(fatal, ApiError) and fatal.code == 409:
                    print("Опрос остановлен: Telegram сообщил о конфликте получателей.",
                          file=sys.stderr, flush=True)
                    return
                raise fatal
        finally:
            self.stop()

    def _worker_loop(self):
        journal = None
        interface = None
        try:
            journal = self.journal.open()
            with self._startup_lock:
                if self._stop.is_set():
                    return
                interface = self.interface_factory()
            self._prepare_connection(interface)
            with self._condition:
                self._workers_ready += 1
                self._condition.notify_all()
            self._serve(interface, journal)
        except BaseException as error:
            self._record_fatal(error)
        finally:
            if interface is not None:
                self._close_interface(interface)
            if journal is not None:
                try:
                    journal.close()
                except sqlite3.Error:
                    pass
            self._worker_finished()

    def _serve(self, interface, journal):
        while True:
            with self._condition:
                while not self._stop.is_set() and not self._ready:
                    self._condition.wait()
                if self._stop.is_set():
                    return
                chat = self._ready.popleft()
                self._ready_set.discard(chat)
                entry = self._pending[chat].popleft()
                if not self._pending[chat]:
                    self._pending.pop(chat, None)
                self._active.add(chat)
            completed = False
            try:
                completed = self._process_entry(interface, journal, entry)
            except BaseException as error:
                self._record_fatal(error)
            finally:
                self._finish_entry(chat, completed)

    def _finish_entry(self, chat, completed):
        with self._condition:
            self._active.discard(chat)
            if (
                completed and chat in self._pending
                and chat not in self._ready_set and chat not in self._active
            ):
                self._ready.append(chat)
                self._ready_set.add(chat)
            self._condition.notify_all()

    def _process_entry(self, interface, journal, entry):
        while not self._stop.is_set():
            try:
                self._restore_chat_state(interface, entry.chat)
                try:
                    interface.handle(self.api, self.username, entry.update)
                finally:
                    self._save_chat_state(interface, entry.chat)
            except ApiError as error:
                if error.code in (400, 403):
                    print(error, file=sys.stderr, flush=True)
                    self._complete(entry, journal)
                    return True
                if error.code == 429:
                    if self._stop.wait(self._rate_limit_delay(error.retry_after)):
                        return False
                    continue
                if error.code == 409:
                    self._record_fatal(error)
                    return False
                if error.code in (401, 404):
                    self._record_fatal(error)
                    return False
                print(error, file=sys.stderr, flush=True)
                delay = max(self.retry_pause, float(error.retry_after or 0))
                if self._stop.wait(delay):
                    return False
                continue
            except Exception as error:
                # A malformed update or dependency failure must not stall the
                # chat or the confirmed offset.  Log the type, never the payload.
                print(f"Update failed ({type(error).__name__})", file=sys.stderr, flush=True)
                self._notify_failure(entry.update)
                self._complete(entry, journal)
                return True
            else:
                self._complete(entry, journal)
                return True
        return False

    @staticmethod
    def _rate_limit_delay(retry_after):
        try:
            delay = float(retry_after)
        except (TypeError, ValueError):
            delay = 0.0
        if delay <= 0:
            return 1.0
        return delay + RATE_LIMIT_CUSHION

    def _notify_failure(self, update):
        message = update.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if isinstance(chat, dict) and chat.get("type") == "private" and chat.get("id"):
            try:
                self.api.call("sendMessage", {
                    "chat_id": chat["id"],
                    "text": "Не удалось обработать сообщение. Попробуйте ещё раз.",
                })
            except ApiError:
                pass

    def _complete(self, entry, journal):
        with self._condition:
            self._done.add(entry.update_id)
            self._advance_locked()
            offset = self._offset
        self.journal.save(journal, entry.update_id, offset)
        with self._condition:
            self._release_capacity_locked(entry.chat)
            self._condition.notify_all()
        self._heartbeat_tick()
        return True

    def _advance_locked(self):
        while self._order and self._order[0] in self._done:
            update_id = self._order.popleft()
            self._done.discard(update_id)
            self._tracked.discard(update_id)
            self._offset = max(self._offset, update_id + 1)

    def _release_capacity_locked(self, chat):
        self._outstanding -= 1
        remaining = self._chat_outstanding.get(chat, 0) - 1
        if remaining > 0:
            self._chat_outstanding[chat] = remaining
        else:
            self._chat_outstanding.pop(chat, None)

    def _queue_key(self, update):
        chat = chat_key(update)
        if chat is None:
            return ("update", update.get("update_id"))
        return chat

    def _has_capacity_locked(self, chat):
        return (
            self._outstanding < self.total_limit
            and self._chat_outstanding.get(chat, 0) < self.chat_limit
        )

    def _record_fatal(self, error):
        with self._condition:
            if self._fatal is None:
                self._fatal = error
            self._stop.set()
            self._condition.notify_all()

    def _heartbeat_tick(self):
        if self.heartbeat is not None:
            try:
                self.heartbeat()
            except Exception:
                pass

    @staticmethod
    def _prepare_connection(interface):
        preferences = getattr(interface, "preferences", None)
        if isinstance(preferences, sqlite3.Connection):
            try:
                preferences.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass

    @staticmethod
    def _close_interface(interface):
        preferences = getattr(interface, "preferences", None)
        if preferences is not None and hasattr(preferences, "close"):
            try:
                preferences.close()
            except Exception:
                pass

    @staticmethod
    def _chat_member(key, chat):
        if not isinstance(key, tuple) or not key:
            return False
        owner = key[0]
        if owner == chat:
            return True
        # DialogStore.files keys are ((chat_id, sender_id), message_id).
        return isinstance(owner, tuple) and bool(owner) and owner[0] == chat

    @staticmethod
    def _dialog_files(interface):
        dialog = getattr(interface, "dialog", None)
        files = getattr(dialog, "files", None)
        return files if isinstance(files, dict) else None

    def _clear_chat_state(self, interface, chat):
        roles = getattr(interface, "roles", None)
        if isinstance(roles, dict):
            roles.pop(chat, None)
        for state in (getattr(interface, "photos", None), self._dialog_files(interface)):
            if isinstance(state, dict):
                for key in [key for key in state if self._chat_member(key, chat)]:
                    del state[key]

    def _restore_chat_state(self, interface, chat):
        if type(chat) is not int:
            return
        with self._state_lock:
            snapshot = self._chat_states.get(chat)
        self._clear_chat_state(interface, chat)
        if not snapshot:
            return
        roles = getattr(interface, "roles", None)
        if isinstance(roles, dict) and "role" in snapshot:
            roles[chat] = snapshot["role"]
        photos = getattr(interface, "photos", None)
        if isinstance(photos, dict) and "photos" in snapshot:
            photos.update(snapshot["photos"])
        files = self._dialog_files(interface)
        if isinstance(files, dict) and "files" in snapshot:
            files.update(snapshot["files"])

    def _save_chat_state(self, interface, chat):
        if type(chat) is not int:
            return
        snapshot = {}
        roles = getattr(interface, "roles", None)
        if isinstance(roles, dict) and chat in roles:
            snapshot["role"] = roles[chat]
        photos = getattr(interface, "photos", None)
        if isinstance(photos, dict):
            entries = {key: value for key, value in photos.items() if self._chat_member(key, chat)}
            if entries:
                snapshot["photos"] = entries
        files = self._dialog_files(interface)
        if isinstance(files, dict):
            entries = {key: value for key, value in files.items() if self._chat_member(key, chat)}
            if entries:
                snapshot["files"] = entries
        with self._state_lock:
            if snapshot:
                self._chat_states[chat] = snapshot
            else:
                self._chat_states.pop(chat, None)
        # Keep the worker's Interface clean for the next chat it happens to serve.
        self._clear_chat_state(interface, chat)
