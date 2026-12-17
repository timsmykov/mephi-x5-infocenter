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
FAQ_NUMERIC = re.compile(
    r"(?<!\w)\d|%|процент|сколько|срок|\bдн(?:я|ей|и)\b|\bдень\b|недел|месяц|"
    r"\bгод(?:а|у|ом|ы|ов|ах)?\b|\bлет\b|\bчас(?:а|ов|ы)?\b|"
    r"сумм|стоимост|\bстоит\b|\bцен[аыуео]\w*|\bрубл\w*|\bруб\b|₽|"
    r"исключен|лимит|порог|максимальн|минимальн|возраст|количеств|"
    r"размер|тариф|комисс|штраф|наценк|неустойк|\bврем(?!енн)\w*|период|длительност|"
    r"\bбалл\w*|\bбонус\w*|\bдат(?:а|ы|е|у|ой)\b|\bкогда\b|до какого|"
    r"не распространя|не действу|не примен|кроме|за вычетом|за исключением|скидк",
    re.I,
)
SHIFT = re.compile(r"пересмен|смен[аеуыой]|передач\w* касс", re.I)
DISCREPANCY = re.compile(r"недостач|расхожд|не хватает|не сход|разниц\w* (?:в кассе|по кассе)", re.I)
QUANTITY = re.compile(r"\d[\d ,.]*\s*(?:₽|руб|%|балл|бонус)|сколько (?:бонус|балл)", re.I)
CASH_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,7}(?:[ \u00a0\u202f]\d{3}){0,2}(?:[.,]\d{1,2})?)\s*(?:₽|руб)", re.I)


@dataclass(frozen=True)
class Answer:
    text: str
    sources: tuple = ()
    kind: str = "answer"
    choices: tuple = ()
    context_input: str | None = None


def complete_reconciliation(question, answer, evidence, titles):
    """Preserve independent threshold actions when the model mentions only one."""
    amounts = CASH_AMOUNT.findall(question)
    if len(amounts) != 1 or re.search(r"товар|остатк\w* на складе|инвентаризац", question, re.I):
        return answer
    amount = float("".join(amounts[0].split()).replace(",", "."))
    source = "x5-1129-whole#page"
    text = next((row["text"] for row in evidence if row["id"] == source), "")
    missing = []
    check = re.search(r"При расхождении более (\d+) рублей проводится внеплановая сверка[^.\n]*\.", text)
    if check and amount > int(check[1]) and "видео" not in answer.text.lower():
        missing.append(check[0])
    escalation = re.search(
        r"Расхождение по кассе > (\d+) рублей:\*+\s+\*\s+([^\n]+)\s+\*\s+([^\n]+)", text,
    )
    if escalation and amount > int(escalation[1]) and not all(
        word in answer.text.lower() for word in ("управляющ", "аудит", "высок")
    ):
        missing.append(f"При расхождении свыше {escalation[1]} рублей:\n"
                       f"• {escalation[2]}\n• {escalation[3]}")
    if not missing:
        return answer
    sources = tuple(dict.fromkeys((*answer.sources, titles[source])))
    return Answer(answer.text + "\n\n" + "\n".join(missing), sources,
                  context_input=answer.context_input)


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

    def cards(self, update, slugs, opened):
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
                    if page.get("slug", slug) != slug:
                        continue
                    opened[slug] = page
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

    def shift_evidence(self, update, question, titles):
        # The handover, reconciliation and holiday instructions live in different
        # documents. Search may return a single chunk missing one of the thresholds.
        slugs = ["x5-0248-whole", "x5-1129-whole"]
        if re.search(r"праздни|нерабоч", question, re.I):
            slugs.append("x5-0544-whole")
        for slug in slugs:
            page = self.knowledge.open(update, slug)
            if not page or page.get("type") != "note" or page.get("slug") != slug:
                continue
            text = page.get("compiled_truth")
            if not text or len(text) > 16000:
                continue
            ref = Citation(page["source_id"], slug, None, page.get("title") or slug)
            titles[ref.chunk_key] = ref
            yield {"id": ref.chunk_key, "text": text}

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

        titles = {}
        shift = SHIFT.search(search_question) and DISCREPANCY.search(search_question)
        evidence = list(self.shift_evidence(update, search_question, titles)) if shift else []
        found = self.search_rows(update, search_question)
        expanded = {ref.slug for ref in titles.values()}
        evidence.extend(self.chunks((row for row in found if row["slug"] not in expanded), titles))
        if not context and not shift and not QUANTITY.search(question) and not FAQ_NUMERIC.search(question):
            faq = {row["slug"]: row.get("title") or row["slug"]
                   for row in found if row["slug"].startswith(FAQ_PREFIX)}
            opened = {}
            try:
                candidates = list(self.cards(update, faq, opened))
                selected, _ = self.models.choose_faq(question, candidates, minimum_probability=FAQ_THRESHOLD)
            except ModelRequestError:
                LOGGER.warning("FAQ selection unavailable. Continuing with authorized search results.")
                selected = None
            if selected and selected["id"] in opened:
                slug = selected["id"]
                page = opened[slug]
                source = page.get("source_id")
                citation = next((ref for ref in titles.values() if ref.slug == slug
                                 and (not source or ref.source_id == source)), None)
                if citation is None and source:
                    citation = Citation(source, slug, None, page.get("title") or faq[slug])
                if citation:
                    return Answer(selected["answer"], (citation,))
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
        answer = Answer(result["answer"] or NO_EVIDENCE, refs, result["kind"], choices, question if context else None)
        if shift and answer.kind == "answer":
            return complete_reconciliation(search_question, answer, evidence, titles)
        return answer

    @staticmethod
    def resolve_choice(text, choices):
        if choices and (number := re.fullmatch(r"([0-9]{1,3})[.)]?", text)):
            index = int(number[1])
            return choices[index - 1] if 1 <= index <= len(choices) else None
        return text
