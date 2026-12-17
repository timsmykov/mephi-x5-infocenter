"""Register user-authorized tickets in the simulated helpdesk queue."""
import json
import logging

from answer_models import ModelRequestError

LOGGER = logging.getLogger(__name__)


class Support:
    def __init__(self, database, models):
        self.database = database
        self.models = models
        with database:
            database.execute("""
                CREATE TABLE IF NOT EXISTS support_tickets (
                    id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    question_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    questions TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'offered',
                    summary TEXT,
                    UNIQUE (chat_id, sender_id, question_id)
                )
            """)

    def offer(self, key, question_id, role, questions):
        with self.database:
            self.database.execute("""
                INSERT OR IGNORE INTO support_tickets (chat_id, sender_id, question_id, role, questions)
                VALUES (?, ?, ?, ?, ?)
            """, (*key, question_id, role, json.dumps(questions, ensure_ascii=False)))
        ticket_id, = self.database.execute(
            "SELECT id FROM support_tickets WHERE chat_id=? AND sender_id=? AND question_id=?", (*key, question_id),
        ).fetchone()
        return ticket_id

    def submit(self, key, ticket_id, role=None):
        row = self.database.execute(
            "SELECT questions, status FROM support_tickets WHERE chat_id=? AND sender_id=? AND id=? AND (? IS NULL OR role=?)",
            (*key, ticket_id, role, role),
        ).fetchone()
        if row is None:
            return "Обращение недоступно."
        questions, status = row
        if status == "registered":
            return f"Тестовое обращение №{ticket_id} уже зарегистрировано."
        try:
            summary = self.models.summarize_ticket(json.loads(questions))
        except ModelRequestError:
            LOGGER.warning("Support ticket summary unavailable")
            return "Не удалось сформировать обращение. Нажмите кнопку ещё раз."
        with self.database:
            self.database.execute(
                "UPDATE support_tickets SET status='registered', summary=? WHERE id=?",
                (summary, ticket_id),
            )
        return f"Тестовое обращение №{ticket_id} принято условной поддержкой.\n\n{summary}"
