"""Role-scoped FAQ and grounded answers for the Telegram pilot."""
import logging
import os
import re
from pathlib import Path

from answer_models import AnswerModels, MAX_ANSWER_TOKENS, ModelRequestError
from knowledge_backend import KnowledgeBackend, ROLES, ReaderRegistry

FAQ_PREFIX = "x5-mix-faq-"
FAQ_THRESHOLD = 0.60
DEFAULT_EFFORT = "medium"
DEFAULT_BUDGET = 8500
NO_EVIDENCE = "В доступных материалах не нашёл подтверждённого ответа. Попробуйте уточнить вопрос."
LOGGER = logging.getLogger(__name__)


def from_environment():
    if not os.environ.get("X5_GBRAIN_URL"):
        return None
    registry_path = Path(os.environ["X5_ROLE_REGISTRY"])
    if not registry_path.is_file():
        raise ValueError("The X5 role registry is missing.")
    knowledge = KnowledgeBackend(
        ReaderRegistry(registry_path),
        os.environ["X5_GBRAIN_URL"],
        os.environ["X5_GBRAIN_SOURCE"],
        {role: os.environ[f"X5_GBRAIN_{role.upper()}_TOKEN"] for role in ROLES},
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

    def answer(self, update, question):
        found = self.knowledge.search(update, question)
        if isinstance(found, dict):
            found = found["results"]
        titles = {}
        evidence = []
        faq = {}
        for row in found:
            slug = row["slug"]
            if slug.startswith(FAQ_PREFIX):
                faq[slug] = row.get("title") or slug
            text = row.get("chunk_text")
            if text:
                chunk = f"{slug}#{row['chunk_id']}"
                if chunk in titles:
                    continue
                titles[chunk] = row.get("title") or slug
                evidence.append({"id": chunk, "text": text[:1200]})

        try:
            candidates = list(self.cards(update, faq))
            selected, _ = self.models.choose_faq(question, candidates, minimum_probability=FAQ_THRESHOLD)
        except ModelRequestError:
            LOGGER.warning("FAQ selection unavailable. Continuing with authorized search results.")
            selected = None
        if selected:
            return selected["answer"], [faq[selected["id"]]]
        if not evidence:
            return NO_EVIDENCE, []
        try:
            result, _ = self.models.generate(question, evidence, effort=DEFAULT_EFFORT, budget=DEFAULT_BUDGET)
        except ModelRequestError as exc:
            if exc.reason != "max_output_tokens":
                raise
            result, _ = self.models.generate(question, evidence, effort="high", budget=12_000)
        return result["answer"] or NO_EVIDENCE, list(dict.fromkeys(titles[source] for source in result["sources"]))
