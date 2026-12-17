"""Persist question threads and the clarification currently awaiting an answer."""
from dataclasses import dataclass
import json
from time import monotonic, time

from source_reference import Citation


@dataclass(frozen=True)
class DialogContext:
    role: str
    questions: tuple
    answer: str
    choices: tuple
    sources: tuple
    transient: bool = False


class DialogStore:
    def __init__(self, database):
        self.database = database
        self.files = {}
        with database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS dialog_turns (
                    chat_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    context TEXT NOT NULL,
                    pending INTEGER NOT NULL,
                    PRIMARY KEY (chat_id, sender_id, message_id)
                )
            """)
            database.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS dialog_pending
                ON dialog_turns(chat_id, sender_id) WHERE pending = 1
            """)

    def already_answered(self, key, message_id):
        self.expire_files()
        if (key, message_id) in self.files:
            return True
        return self.database.execute(
            "SELECT 1 FROM dialog_turns WHERE chat_id=? AND sender_id=? AND message_id=?",
            (*key, message_id),
        ).fetchone() is not None

    def context(self, key, reply_id):
        self.expire_files()
        if reply_id is not None:
            entry = self.files.get((key, reply_id))
            if entry:
                return entry[1]
        else:
            for (owner, _), (_, context, pending) in self.files.items():
                if key == owner and pending:
                    return context
        row = self.database.execute("""
            SELECT context FROM dialog_turns
            WHERE chat_id=? AND sender_id=? AND ((? IS NULL AND pending=1) OR message_id=?)
        """, (*key, reply_id, reply_id)).fetchone()
        if row is None:
            return None
        role, questions, answer, choices, sources = json.loads(row[0])
        return DialogContext(role, tuple(questions), answer, tuple(choices), tuple(Citation(*ref) for ref in sources))

    def expire_files(self):
        now = monotonic()
        while self.files:
            first = next(iter(self.files))
            if len(self.files) <= 256 and self.files[first][0] > now:
                break
            del self.files[first]

    def clear_pending(self, key):
        with self.database:
            self._clear_pending(key)

    def _clear_pending(self, key):
        for item, (expiry, context, pending) in self.files.items():
            if item[0] == key and pending:
                self.files[item] = (expiry, context, False)
        self.database.execute(
            "UPDATE dialog_turns SET pending=0 WHERE chat_id=? AND sender_id=? AND pending=1", key,
        )

    def record(self, key, incoming_id, sent_ids, context, *, pending):
        if context.transient:
            self.clear_pending(key)
            expiry = monotonic() + 900
            for message_id in (incoming_id, *sent_ids):
                self.files[key, message_id] = (expiry, context, pending and message_id == incoming_id)
            self.expire_files()
            return
        refs = [(r.source_id, r.slug, r.chunk_id, r.title) for r in context.sources if isinstance(r, Citation)]
        data = json.dumps((context.role, context.questions, context.answer, context.choices, refs), ensure_ascii=False)
        with self.database:
            self._clear_pending(key)
            self.database.executemany("INSERT INTO dialog_turns VALUES (?, ?, ?, ?, ?)", [
                (*key, incoming_id, data, int(pending)),
                *((*key, message_id, data, 0) for message_id in sent_ids),
            ])


DELIVERY_TTL = 900


class DeliveryStore:
    """SQLite cache of prepared answers with confirmed Telegram message ids."""

    def __init__(self, database, ttl=DELIVERY_TTL):
        self.database = database
        self.ttl = ttl
        with database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS delivery_cache (
                    chat_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    progress TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (chat_id, sender_id, message_id)
                )
            """)

    def load(self, key, message_id):
        triplet = (*key, message_id)
        now = time()
        row = self.database.execute(
            "SELECT role, payload, progress, status, retry_at, expires_at FROM delivery_cache "
            "WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
        ).fetchone()
        if row is None:
            return None
        role, payload, progress, status, retry_at, expires_at = row
        if expires_at <= now:
            if status == "retry" and retry_at > now:
                # The cache lifetime is absolute: drop the text, but keep the
                # retry gate so an early replay cannot regenerate and resend.
                with self.database:
                    self.database.execute(
                        "UPDATE delivery_cache SET payload='{}', progress='{}' "
                        "WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
                    )
                return DeliveryState(self, triplet, role, {}, {}, status, retry_at, expires_at)
            with self.database:
                self.database.execute(
                    "DELETE FROM delivery_cache WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
                )
            return None
        return DeliveryState(self, triplet, role, json.loads(payload), json.loads(progress),
                             status, retry_at, expires_at)

    def prepare(self, key, message_id, role, payload):
        triplet = (*key, message_id)
        expires_at = time() + self.ttl
        progress = {"parts": [], "route": "rich", "photo_done": False, "plain_done": 0,
                    "part_ids": [], "inflight": None}
        with self.database:
            now = time()
            self.database.execute("DELETE FROM delivery_cache WHERE expires_at <= ? AND retry_at <= ?", (now, now))
            self.database.execute("UPDATE delivery_cache SET payload='{}', progress='{}' WHERE expires_at <= ?", (now,))
            self.database.execute("""
                INSERT INTO delivery_cache
                    (chat_id, sender_id, message_id, role, payload, progress, status, retry_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, 'prepared', 0, ?)
                ON CONFLICT(chat_id, sender_id, message_id) DO UPDATE SET
                    role=excluded.role, payload=excluded.payload, progress=excluded.progress,
                    status='prepared', retry_at=0, expires_at=excluded.expires_at
            """, (*triplet, role, json.dumps(payload, ensure_ascii=False),
                  json.dumps(progress, ensure_ascii=False), expires_at))
        return DeliveryState(self, triplet, role, payload, progress, "prepared", 0.0, expires_at)


class DeliveryState:
    """Progress of one prepared answer; every transition is committed to SQLite."""

    def __init__(self, store, triplet, role, payload, progress, status, retry_at, expires_at):
        self.store = store
        self.key = triplet
        self.role = role
        self.payload = payload
        self.parts = [list(ids) for ids in progress.get("parts", [])]
        self.route = progress.get("route", "rich")
        self.photo_done = bool(progress.get("photo_done", False))
        self.plain_done = int(progress.get("plain_done", 0))
        self.part_ids = list(progress.get("part_ids", []))
        self.inflight = progress.get("inflight")
        self.status = status
        self.retry_at = retry_at
        self.expires_at = expires_at
        self.done = False

    def _save(self):
        progress = {"parts": self.parts, "route": self.route, "photo_done": self.photo_done,
                    "plain_done": self.plain_done, "part_ids": self.part_ids,
                    "inflight": self.inflight}
        with self.store.database:
            self.store.database.execute(
                "UPDATE delivery_cache SET progress=?, status=?, retry_at=?, expires_at=? "
                "WHERE chat_id=? AND sender_id=? AND message_id=?",
                (json.dumps(progress, ensure_ascii=False), self.status, self.retry_at,
                 self.expires_at, *self.key),
            )

    def ids(self):
        return [message_id for part in self.parts for message_id in part] + list(self.part_ids)

    def interrupted(self):
        if self.status == "unknown":
            return False
        if self.inflight is not None:
            self.status = "unknown"
            self._save()
            return True
        return False

    def begin(self, stage, index=None):
        self.inflight = {"stage": stage, "index": index}
        self._save()

    def finish(self, message_id=None):
        if type(message_id) is int:
            self.part_ids.append(message_id)
        self.parts.append(self.part_ids)
        self.part_ids = []
        self.route = "rich"
        self.photo_done = False
        self.plain_done = 0
        self.inflight = None
        self.status = "prepared"
        self.retry_at = 0.0
        self._save()

    def fallback(self):
        self.route = "fallback"
        self.inflight = None
        self._save()

    def photo_confirmed(self, message_id=None):
        if type(message_id) is int:
            self.part_ids.append(message_id)
        self.photo_done = True
        self.inflight = None
        self._save()

    def plain_confirmed(self, message_id, next_index):
        if type(message_id) is int:
            self.part_ids.append(message_id)
        self.plain_done = next_index
        self.inflight = None
        self._save()

    def rate_limited(self, retry_after, now=None):
        now = time() if now is None else now
        self.inflight = None
        self.status = "retry"
        self.retry_at = now + max(0, retry_after or 0)
        self._save()

    def unknown(self):
        self.status = "unknown"
        self._save()

    def delete(self):
        with self.store.database:
            self.store.database.execute(
                "DELETE FROM delivery_cache WHERE chat_id=? AND sender_id=? AND message_id=?", self.key,
            )
