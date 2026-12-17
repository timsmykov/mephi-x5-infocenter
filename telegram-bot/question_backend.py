"""Role-scoped FAQ and grounded answers for the Telegram pilot."""
import logging
import os
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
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
SHIFT = re.compile(
    r"пересмен|смен[аеуыой]|передач\w*\s+касс|передать\s+касс|сдач\w*\s+касс|сдать\s+касс|"
    r"закры\w*\s+касс|касс\w*\s+закры",
    re.I,
)
DISCREPANCY = re.compile(r"недостач|расхожд|не\s+хватает|не\s+сход|разниц\w*\s+(?:в\s+кассе|по\s+кассе)", re.I)
QUANTITY = re.compile(r"\d[\d ,.]*\s*(?:₽|руб|%|балл|бонус)|сколько (?:бонус|балл)", re.I)
CASH_CLARIFY = "Уточните сумму расхождения: укажите одно точное значение в рублях."
CASH_SLUGS = ("x5-0248-whole", "x5-1129-whole")
CASH_HOLIDAY_SLUG = "x5-0544-whole"
CASH_AMOUNT = re.compile(
    r"(?<!\d)(\d{1,7}(?:[ \u00a0\u202f]\d{3}){0,2}(?:[.,]\d{1,2})?)\s*"
    r"(?:₽|руб(?:л[а-яё]*)?\.?|р\.?)(?![а-яёa-z])",
    re.I,
)
NUMBER_TOKEN = re.compile(
    r"(?<!\d)(\d{1,7}(?:[ \u00a0\u202f]\d{3}){0,2}(?:[.,]\d{1,2})?)(?!\d)"
)
CURRENCY_SUFFIX = re.compile(
    r"\s*(?:₽|руб(?:л[а-яё]*)?\.?|р\.?)(?![а-яёa-z])",
    re.I,
)
KOPECK_SUFFIX = re.compile(
    r"\s*коп(?:ейк[а-яё]*|\.)?(?![а-яёa-z])",
    re.I,
)
APPROXIMATE_BEFORE = re.compile(
    r"(?:примерно|около|приблизительно|порядка|где-то|"
    r"более|менее|больше|меньше|свыше|~|≈)\s*$",
    re.I,
)
MALFORMED_AMOUNT = re.compile(
    r"(?<!\d)\d+[.,]\d+[ \u00a0\u202f]\d+"
    r"|(?<!\d)\d+[.,]\d{3,}(?!\d)"
)
PRODUCT_WORD = re.compile(
    r"\bтовар(?:а|у|ом|е|ы|ов|ам|ами|ах)?\b|\bтоварн\w*\b",
    re.I,
)
PRODUCT_RECEIPT = re.compile(r"\bтоварн\w*\s+чек\w*", re.I)
APPROXIMATE_AFTER = re.compile(
    r"^\s*(?:примерно|около|приблизительно|порядка|где-то|~|≈|с\s+(?:лишним|чем-то))",
    re.I,
)
RECON_VIDEO = re.compile(
    r"При расхождении более (\d+(?:[ \u00a0\u202f]\d{3})*) рублей "
    r"проводится внеплановая сверка[^.\n]*\.",
)
RECON_ESCALATION = re.compile(
    r"Расхождение по кассе > (\d+(?:[ \u00a0\u202f]\d{3})*) рублей:"
    r"\*+\s+\*\s+([^\n]+)\s+\*\s+([^\n]+)",
)


@dataclass(frozen=True)
class Answer:
    text: str
    sources: tuple = ()
    kind: str = "answer"
    choices: tuple = ()
    context_input: str | None = None


def _cash_decimal(raw):
    cleaned = "".join(raw.split()).replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def _format_amount(value):
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _is_approximate(text, token):
    left = text[max(0, token["start"] - 32):token["start"]]
    right_start = token["suffix_end"] if token["money"] else token["end"]
    right = text[right_start:right_start + 24]
    return bool(APPROXIMATE_BEFORE.search(left) or APPROXIMATE_AFTER.match(right))


def parse_cash_amount(text, *, allow_bare=False):
    """Return (amount, choices, ambiguous) without trusting model prose."""
    if MALFORMED_AMOUNT.search(text):
        return None, (), True
    tokens = []
    for match in NUMBER_TOKEN.finditer(text):
        value = _cash_decimal(match[1])
        if value is None:
            continue
        if KOPECK_SUFFIX.match(text, match.end()):
            return None, (), True
        suffix = CURRENCY_SUFFIX.match(text, match.end())
        tokens.append({
            "value": value,
            "start": match.start(),
            "end": match.end(),
            "suffix_end": suffix.end() if suffix else match.end(),
            "money": bool(suffix),
        })
    if not tokens:
        return None, (), False
    has_money = any(token["money"] for token in tokens)
    if len(tokens) > 1:
        # Several numbers in a cash question are ambiguous regardless of how
        # they are joined: unknown phrasing must never silently pick one.
        values = list(dict.fromkeys(token["value"] for token in tokens))
        choices = ()
        if (
            has_money
            and len(values) > 1
            and all(token["money"] for token in tokens)
            and not any(_is_approximate(text, token) for token in tokens)
        ):
            choices = tuple(f"{_format_amount(value)} ₽" for value in values)
        return None, choices, True
    token = tokens[0]
    if not token["money"] and not allow_bare:
        return None, (), False
    if _is_approximate(text, token):
        return None, (), True
    return token["value"], (), False


def _is_product_discrepancy(question):
    if not DISCREPANCY.search(question):
        return False
    return bool(PRODUCT_WORD.search(PRODUCT_RECEIPT.sub(" ", question)))


def _is_cash_question(question):
    return bool(
        SHIFT.search(question)
        and DISCREPANCY.search(question)
        and not _is_product_discrepancy(question)
    )


def _cash_rules(text, ref):
    video = []
    escalation = []
    for match in RECON_VIDEO.finditer(text):
        threshold = _cash_decimal(match[1])
        if threshold is not None:
            video.append((threshold, match.group(0).strip(), ref))
    for match in RECON_ESCALATION.finditer(text):
        threshold = _cash_decimal(match[1])
        if threshold is None:
            continue
        actions = [" ".join(line.split()) for line in (match[2], match[3])]
        block = (f"При расхождении свыше {match[1]} рублей:\n"
                 f"• {actions[0]}\n• {actions[1]}")
        escalation.append((threshold, block, ref))
    return video, escalation


def _confirmed_cash_answer(amount, video_rules, escalation_rules, context_input=None):
    if not video_rules and not escalation_rules:
        return Answer(NO_EVIDENCE, kind="no_evidence", context_input=context_input)
    parts = []
    refs = []
    for threshold, sentence, ref in sorted(video_rules, key=lambda rule: rule[0]):
        if amount > threshold:
            parts.append(sentence)
            refs.append(ref)
    for threshold, block, ref in sorted(escalation_rules, key=lambda rule: rule[0]):
        if amount > threshold:
            parts.append(block)
            refs.append(ref)
    parts = list(dict.fromkeys(parts))
    if parts:
        return Answer("\n\n".join(parts), tuple(dict.fromkeys(refs)), "answer", (),
                      context_input)
    sources = tuple(dict.fromkeys(
        ref for _, _, ref in (*video_rules, *escalation_rules)
    ))
    return Answer(
        f"Подтверждённых пороговых действий для расхождения {_format_amount(amount)} рублей нет.",
        sources, "answer", (), context_input,
    )


def complete_reconciliation(question, answer, evidence, titles):
    """Rebuild a cash answer from the current confirmation, never from model prose."""
    amount, _, ambiguous = parse_cash_amount(question)
    context_input = answer.context_input
    if ambiguous or amount is None:
        return Answer(CASH_CLARIFY, kind="clarify", context_input=context_input)
    source = "x5-1129-whole#page"
    row = next((row for row in evidence if row["id"] == source), None)
    ref = titles.get(source)
    if not row or ref is None:
        return Answer(NO_EVIDENCE, kind="no_evidence", context_input=context_input)
    video, escalation = _cash_rules(row["text"], ref)
    return _confirmed_cash_answer(amount, video, escalation, context_input)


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
        ReaderRegistry(registry_path, os.getenv("X5_MODES_DB")),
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

    def cash_pages(self, update, question):
        slugs = list(CASH_SLUGS)
        if re.search(r"праздни|нерабоч", question, re.I):
            slugs.append(CASH_HOLIDAY_SLUG)
        pages = []
        for slug in slugs:
            try:
                page = self.knowledge.open(update, slug)
            except KnowledgeError:
                continue
            if not page or page.get("type") != "note" or page.get("slug") != slug:
                continue
            text = page.get("compiled_truth")
            if not isinstance(text, str) or not text or len(text) > 16000:
                continue
            ref = Citation(
                page.get("source_id") or getattr(self.knowledge, "source_id", ""),
                slug, None, page.get("title") or slug,
            )
            pages.append((slug, text, ref))
        return pages

    def strict_cash_answer(self, update, question, search_question, *, context):
        amount, choices, ambiguous = parse_cash_amount(question, allow_bare=context is not None)
        context_input = question if context else None
        if ambiguous:
            return Answer(CASH_CLARIFY, kind="clarify", choices=choices,
                          context_input=context_input)
        if amount is None:
            return Answer(CASH_CLARIFY, kind="clarify", context_input=context_input)
        video_rules = []
        escalation_rules = []
        for _, text, ref in self.cash_pages(update, search_question):
            video, escalation = _cash_rules(text, ref)
            video_rules.extend(video)
            escalation_rules.extend(escalation)
        return _confirmed_cash_answer(amount, video_rules, escalation_rules, context_input)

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
                history = " ".join((*context.questions, question))
                cash_context = (
                    _is_cash_question(history)
                    or context.answer == CASH_CLARIFY
                )
                if not (
                    cash_context
                    and parse_cash_amount(question, allow_bare=True)[0] is not None
                ):
                    return Answer("Укажите номер варианта или напишите ответ словами.", context.sources, "clarify", choices, "")
                focus = question
            search_question = " ".join((*context.questions, focus))
            options["conversation"] = {
                "previous_user_messages": context.questions, "previous_bot_message": previous_answer,
            }
            question = focus

        cash_question = _is_cash_question(search_question)
        if not cash_question and context is not None and context.answer == CASH_CLARIFY:
            cash_question = True
        if cash_question:
            return self.strict_cash_answer(update, question, search_question, context=context)

        titles = {}
        found = self.search_rows(update, search_question)
        evidence = list(self.chunks(found, titles))
        if not context and not QUANTITY.search(question) and not FAQ_NUMERIC.search(question):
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
        if result["kind"] == "no_evidence" and not result["sources"]:
            # Uncited refusal prose is not grounded evidence: never relay it.
            return Answer(NO_EVIDENCE, (), "no_evidence", (),
                          question if context else None)
        refs = tuple(dict.fromkeys(titles[source] for source in result["sources"]))
        choices = ()
        if result["kind"] == "clarify":
            choices = tuple(dict.fromkeys(
                " ".join(choice.split()) for choice in result.get("choices", []) if choice.strip()
            ))
        return Answer(result["answer"] or NO_EVIDENCE, refs, result["kind"], choices,
                      question if context else None)

    @staticmethod
    def resolve_choice(text, choices):
        if choices and (number := re.fullmatch(r"([0-9]{1,3})[.)]?", text)):
            index = int(number[1])
            return choices[index - 1] if 1 <= index <= len(choices) else None
        return text
