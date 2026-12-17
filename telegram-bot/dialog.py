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


TRANSCRIPT_TTL = 900


@dataclass
class TranscriptProgress:
    """In-memory progress of a multi-part OCR reply; the text never reaches SQLite."""
    parts: tuple
    confirmed: int = 0
    message_ids: tuple = ()
    inflight: int | None = None
    retry_at: float = 0.0
    expired: bool = False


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
        for item in list(self.files):
            if len(self.files) > 256:
                self.files.pop(item, None)
                continue
            expiry, context, _pending = self.files[item]
            if expiry > now:
                continue
            if isinstance(context, TranscriptProgress) and not context.expired:
                # Keep only delivery metadata after the TTL: the OCR text must not
                # survive, but retry_at still gates the next attempt and the
                # interruption notice needs the confirmed message ids.
                self.files[item] = (float("inf"), TranscriptProgress(
                    parts=(), confirmed=context.confirmed, message_ids=context.message_ids,
                    inflight=None, retry_at=context.retry_at, expired=True,
                ), False)
                continue
            self.files.pop(item, None)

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

    def transcript(self, key, message_id):
        """Return in-memory OCR delivery progress; it is shared through the worker snapshot."""
        self.expire_files()
        entry = self.files.get((key, ("transcript", message_id)))
        return entry[1] if entry else None

    def save_transcript(self, key, message_id, progress):
        self.files[(key, ("transcript", message_id))] = (
            monotonic() + TRANSCRIPT_TTL, progress, False,
        )
        self.expire_files()

    def clear_transcript(self, key, message_id):
        self.files.pop((key, ("transcript", message_id)), None)

    def mark_transient(self, key, message_id, sent_ids=()):
        """Remember a completed transient reply without keeping its text."""
        expiry = monotonic() + TRANSCRIPT_TTL
        self.clear_transcript(key, message_id)
        self.files[(key, message_id)] = (expiry, None, False)
        for sent_id in sent_ids:
            if type(sent_id) is int:
                self.files[(key, sent_id)] = (expiry, None, False)
        self.expire_files()


DELIVERY_TTL = 900
DELIVERY_CLEANUP_LIMIT = 32
DELIVERY_TOMBSTONE_TTL = 24 * 60 * 60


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

    @staticmethod
    def _partial(progress):
        """Whether some part could already be visible to the user."""
        return bool(
            progress.get("parts") or progress.get("part_ids")
            or progress.get("photo_done") or progress.get("plain_done")
            or progress.get("inflight") is not None
        )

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
        progress = json.loads(progress)
        if expires_at <= now:
            if status == "retry" and retry_at > now:
                # The cache lifetime is absolute: drop the text, but keep the
                # retry gate and delivery progress so an early replay cannot
                # regenerate or later resend an already accepted part.
                with self.database:
                    self.database.execute(
                        "UPDATE delivery_cache SET payload='{}' "
                        "WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
                    )
                return DeliveryState(self, triplet, role, {}, progress, status, retry_at, expires_at)
            if status == "unknown" or self._partial(progress):
                # Expired text cannot be resumed and regenerating would duplicate
                # the parts that are already in the chat. Surface an interruption.
                with self.database:
                    self.database.execute(
                        "UPDATE delivery_cache SET payload='{}' "
                        "WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
                    )
                return DeliveryState(self, triplet, role, {}, progress, "expired", retry_at, expires_at)
            with self.database:
                self.database.execute(
                    "DELETE FROM delivery_cache WHERE chat_id=? AND sender_id=? AND message_id=?", triplet,
                )
            return None
        return DeliveryState(self, triplet, role, json.loads(payload), progress,
                             status, retry_at, expires_at)

    def prepare(self, key, message_id, role, payload):
        triplet = (*key, message_id)
        expires_at = time() + self.ttl
        progress = {"parts": [], "route": "rich", "photo_done": False, "plain_done": 0,
                    "part_ids": [], "inflight": None}
        with self.database:
            now = time()
            cutoff = now - DELIVERY_TOMBSTONE_TTL
            # Expired text must not stay on disk, but the metadata (retry gate,
            # confirmed parts, message ids) is kept so a replay cannot duplicate a
            # first part. Only rows that still hold text are touched, in a batch.
            stale = self.database.execute(
                "SELECT chat_id, sender_id, message_id FROM delivery_cache "
                "WHERE expires_at <= ? AND payload != '{}' "
                "ORDER BY expires_at LIMIT ?", (now, DELIVERY_CLEANUP_LIMIT),
            ).fetchall()
            if stale:
                self.database.executemany(
                    "UPDATE delivery_cache SET payload='{}' "
                    "WHERE chat_id=? AND sender_id=? AND message_id=? AND payload != '{}'",
                    stale,
                )
            # Tombstones (unknown/partial and retry gates) are removable only after
            # the Telegram retry window, in bounded batches, so the cache cannot
            # grow forever without losing replay protection right at retry_at.
            expired = self.database.execute(
                "SELECT chat_id, sender_id, message_id FROM delivery_cache "
                "WHERE (CASE WHEN status = 'retry' AND retry_at > expires_at "
                "THEN retry_at ELSE expires_at END) <= ? "
                "ORDER BY expires_at LIMIT ?", (cutoff, DELIVERY_CLEANUP_LIMIT),
            ).fetchall()
            if expired:
                self.database.executemany(
                    "DELETE FROM delivery_cache WHERE chat_id=? AND sender_id=? AND message_id=?",
                    expired,
                )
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
        self.registry_retries = int(progress.get("registry_retries", 0))
        self.done = False

    def _save(self):
        progress = {"parts": self.parts, "route": self.route, "photo_done": self.photo_done,
                    "plain_done": self.plain_done, "part_ids": self.part_ids,
                    "inflight": self.inflight, "registry_retries": self.registry_retries}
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

    def note_registry_failure(self):
        self.registry_retries += 1
        self._save()
        return self.registry_retries

    def unknown(self):
        self.status = "unknown"
        self._save()

    def delete(self):
        with self.store.database:
            self.store.database.execute(
                "DELETE FROM delivery_cache WHERE chat_id=? AND sender_id=? AND message_id=?", self.key,
            )
