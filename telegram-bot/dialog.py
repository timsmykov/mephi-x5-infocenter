"""Persist question threads and the clarification currently awaiting an answer."""
from dataclasses import dataclass
import json

from source_reference import Citation


@dataclass(frozen=True)
class DialogContext:
    role: str
    questions: tuple
    answer: str
    choices: tuple
    sources: tuple

class DialogStore:
    def __init__(self, database):
        self.database = database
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
        return self.database.execute(
            "SELECT 1 FROM dialog_turns WHERE chat_id=? AND sender_id=? AND message_id=?",
            (*key, message_id),
        ).fetchone() is not None

    def context(self, key, reply_id):
        row = self.database.execute("""
            SELECT context FROM dialog_turns
            WHERE chat_id=? AND sender_id=? AND (pending=1 OR message_id=?)
            ORDER BY pending DESC LIMIT 1
        """, (*key, reply_id)).fetchone()
        if row is None:
            return None
        role, questions, answer, choices, sources = json.loads(row[0])
        return DialogContext(role, tuple(questions), answer, tuple(choices), tuple(Citation(*ref) for ref in sources))

    def clear_pending(self, key):
        with self.database:
            self.database.execute(
                "UPDATE dialog_turns SET pending=0 WHERE chat_id=? AND sender_id=? AND pending=1", key,
            )

    def record(self, key, incoming_id, sent_ids, context, *, pending):
        refs = [(r.source_id, r.slug, r.chunk_id, r.title) for r in context.sources if isinstance(r, Citation)]
        data = json.dumps((context.role, context.questions, context.answer, context.choices, refs), ensure_ascii=False)
        with self.database:
            self.database.execute(
                "UPDATE dialog_turns SET pending=0 WHERE chat_id=? AND sender_id=? AND pending=1", key,
            )
            self.database.executemany("INSERT INTO dialog_turns VALUES (?, ?, ?, ?, ?)", [
                (*key, incoming_id, data, int(pending)),
                *((*key, message_id, data, 0) for message_id in sent_ids),
            ])
