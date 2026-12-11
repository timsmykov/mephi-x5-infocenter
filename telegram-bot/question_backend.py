"""Role-scoped FAQ and grounded answers for the Telegram pilot."""
import logging
import os
import re
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from answer_models import AnswerModels, MAX_ANSWER_TOKENS, ModelRequestError
from source_reference import Citation
from knowledge_backend import KnowledgeBackend, KnowledgeError, ROLES, ReaderRegistry

FAQ_PREFIX = "x5-mix-faq-"
FAQ_THRESHOLD = 0.60
DEFAULT_EFFORT = "high"
DEFAULT_BUDGET = 12_000
NO_EVIDENCE = "В доступных материалах не нашёл подтверждённого ответа. Попробуйте уточнить вопрос."
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    text: str
    sources: tuple = ()
    kind: str = "answer"
    choices: tuple = ()
    context_input: str | None = None


def from_environment():
    if not os.environ.get("X5_GBRAIN_URL"):
        return None
    registry_path = Path(os.environ["X5_ROLE_REGISTRY"])
    if not registry_path.is_file():
        raise ValueError("The X5 role registry is missing.")
    extra = {}
    if source := os.environ.get("X5_GBRAIN_B01_SOURCE"):
        extra[source] = {role: os.environ[f"X5_GBRAIN_B01_{role.upper()}_TOKEN"] for role in ROLES}
    knowledge = KnowledgeBackend(
        ReaderRegistry(registry_path),
        os.environ["X5_GBRAIN_URL"],
        os.environ["X5_GBRAIN_SOURCE"],
        {role: os.environ[f"X5_GBRAIN_{role.upper()}_TOKEN"] for role in ROLES},
        extra_sources=extra,
    )
    return QuestionBackend(knowledge, AnswerModels(os.environ["OPENAI_API_KEY"]))


class QuestionBackend:
    def __init__(self, knowledge, models):
        self.knowledge = knowledge
        self.models = models

    def cards(self, update, slugs):
        for slug in slugs:
            page = self.knowledge.open(update, slug)
            if not page or page.get("frontmatter", {}).get("pilot_only") is not True:
                continue
            fields = re.search(
                r"^Условие: ([^\r\n]+)\s+Ответ: ([\s\S]+)\Z", page.get("compiled_truth") or "", re.M,
            )
            if fields:
                answer = fields[2].strip()
                if answer and len(answer.encode()) <= MAX_ANSWER_TOKENS:
                    yield {"id": slug, "condition": fields[1], "answer": answer}

    def search_rows(self, update, query):
        found = self.knowledge.search(update, query, types=["note"])
        return found["results"] if isinstance(found, dict) else found

    def chunks(self, rows, titles):
        for row in rows:
            text = row.get("chunk_text")
            if text:
                slug = row["slug"]
                chunk = f"{slug}#{row['chunk_id']}"
                if chunk in titles:
                    continue
                titles[chunk] = Citation(row.get("source_id", self.knowledge.source_id), slug, row["chunk_id"], row.get("title") or slug)
                yield {"id": chunk, "text": text}

    def answer(self, update, question, *, on_preview=None, context=None):
        search_question = question
        options = {"on_preview": on_preview} if on_preview is not None else {}
        if context:
            previous_answer = context.answer
            choices = context.choices
            if context.sources and not all(
                self.knowledge.open_chunk(update, ref.source_id, ref.slug, ref.chunk_id)
                for ref in context.sources
            ):
                previous_answer, choices = "", ()
            focus = self.resolve_choice(question, choices)
            if focus is None:
                return Answer("Укажите номер варианта или напишите ответ словами.", context.sources, "clarify", choices, "")
            search_question = " ".join((*context.questions, focus))
            options["conversation"] = {
                "previous_user_messages": context.questions, "previous_bot_message": previous_answer,
            }
            question = focus

        found = self.search_rows(update, search_question)
        titles = {}
        evidence = list(self.chunks(found, titles))
        if not context:
            faq = {row["slug"]: row.get("title") or row["slug"]
                   for row in found if row["slug"].startswith(FAQ_PREFIX)}
            try:
                candidates = list(self.cards(update, faq))
                selected, _ = self.models.choose_faq(question, candidates, minimum_probability=FAQ_THRESHOLD)
            except ModelRequestError:
                LOGGER.warning("FAQ selection unavailable. Continuing with authorized search results.")
                selected = None
            if selected:
                citation = next((ref for ref in titles.values() if ref.slug == selected["id"]), None)
                return Answer(selected["answer"], (citation or faq[selected["id"]],))
        if not evidence:
            return Answer(NO_EVIDENCE, kind="no_evidence", context_input=question if context else None)
        result, _ = self.models.generate(question, evidence, effort=DEFAULT_EFFORT, budget=DEFAULT_BUDGET,
                                         allow_followup=True, **options)
        if result["kind"] == "no_evidence":
            query = " ".join(result.get("search_query", "").split())
            if query and len(query) <= 300 and query.casefold() != " ".join(search_question.split()).casefold():
                try:
                    extra = list(islice(self.chunks(self.search_rows(update, query), titles), 10))
                    if extra:
                        result, _ = self.models.generate(question, evidence + extra,
                                                         effort=DEFAULT_EFFORT, budget=DEFAULT_BUDGET, **options)
                except (KnowledgeError, ModelRequestError):
                    LOGGER.warning("Follow-up unavailable. Returning the first grounded result.")
        refs = tuple(dict.fromkeys(titles[source] for source in result["sources"]))
        choices = ()
        if result["kind"] == "clarify":
            choices = tuple(dict.fromkeys(
                " ".join(choice.split()) for choice in result.get("choices", []) if choice.strip()
            ))
        return Answer(result["answer"] or NO_EVIDENCE, refs, result["kind"], choices, question if context else None)

    @staticmethod
    def resolve_choice(text, choices):
        if choices and (number := re.fullmatch(r"([0-9]{1,3})[.)]?", text)):
            index = int(number[1])
            return choices[index - 1] if 1 <= index <= len(choices) else None
        return text
