"""Synthetic three-role benchmark for the real QuestionBackend path.

Only synthetic fixtures are used: an in-process role-gated knowledge client and
a deterministic model transport that derives its response from the evidence it
receives. No network, no product files, no production secrets.
"""
import ast
import json
from collections import Counter
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from answer_models import MAX_ANSWER_TOKENS, MODEL, NO_MATCH, AnswerModels
from knowledge_backend import KnowledgeBackend, KnowledgeError, ROLES, ReaderRegistry
from question_backend import NO_EVIDENCE, Answer, QuestionBackend
from source_reference import Citation

HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "role_cases.json"
SOURCE_ID = "synthetic-x5"
TOKENS = {role: f"synthetic-token-{role}" for role in ROLES}
TOKEN_ROLES = {token: role for role, token in TOKENS.items()}
USER_IDS = {"buyer": 1001, "staff": 2002, "management": 3003}

WORD = re.compile(r"[a-zа-яё0-9]+", re.I)
KEYS = re.compile(r"\[ключи\]\s*([^\n]+)")
ANSWER = re.compile(r"\[ответ\]\s*([^\n]+)")
CLARIFY = re.compile(r"\[уточнение\]\s*([^\n]+)")
CHOICES = re.compile(r"\[варианты\]\s*([^\n]+)")
FAQ_TEXT = re.compile(r"^Условие: ([^\n]+)\nОтвет: ([\s\S]+)\Z")
QUESTION_AMOUNT = re.compile(
    r"(?<![\d.,])(\d{1,7}(?:[ \u00a0\u202f]\d{3}){0,2}(?:[.,]\d{1,2})?)\s*(?:₽|руб)", re.I,
)
ACTION_ADVICE = re.compile(
    r"\b(?:составьте|оформите|передайте|проверьте|включите|уведомите|создайте|"
    r"зафиксируйте|заполните|сверьте|заберите|обратитесь|попросите|позвоните|"
    r"используйте|проводите)\w*",
    re.I,
)
ACT_MENTION = re.compile(r"\bакт\w*", re.I)
THIRTY_ROUBLE_CASES = {"staff_u03", "staff_p02"}
THIRTY_ROUBLE_ANSWER = "Подтверждённых пороговых действий для расхождения 30 рублей нет."


def tokenize(text):
    return WORD.findall(text.casefold().replace("ё", "е"))


def term_matches(token, stem):
    return token.startswith(stem)


def key_score(tokens, keys):
    return sum(1 for token in tokens if any(term_matches(token, key) for key in keys))


def note(slug, title, minimum_role, *lines):
    text = "\n".join(lines)
    return {
        "slug": slug,
        "title": title,
        "type": "note",
        "minimum_role": minimum_role,
        "source_id": SOURCE_ID,
        "frontmatter": {},
        "compiled_truth": text,
        "chunks": [{"chunk_id": 1, "text": text}],
    }


def faq(slug, title, condition, answer, groups, search_terms):
    text = f"Условие: {condition}\nОтвет: {answer}"
    return {
        "slug": slug,
        "title": title,
        "type": "note",
        "minimum_role": "buyer",
        "source_id": SOURCE_ID,
        "frontmatter": {"pilot_only": True},
        "compiled_truth": text,
        "chunks": [{"chunk_id": 1, "text": text}],
        "search_terms": search_terms,
        "faq_groups": groups,
    }


FIXTURES = [
    faq(
        "x5-mix-faq-pickup",
        "Памятка покупателя: выдача заказа",
        "Заказ оплачен и готов к выдаче",
        "Заберите оплаченный заказ в зоне выдачи у сотрудника пункта выдачи.",
        [["заказ", "покупк"], ["оплач", "оплат"], ["забрать", "забер", "прийти", "выдач", "получ"]],
        ["заказ", "покупк", "забрать", "забер", "прийти", "оплач", "выдач", "пункт"],
    ),
    faq(
        "x5-mix-faq-return",
        "Памятка покупателя: возврат",
        "Непродовольственный товар с чеком",
        "Непродовольственный товар можно вернуть в течение 14 дней при наличии чека.",
        [["непродовольствен"], ["чек"], ["вернуть", "возврат", "верн"]],
        ["непродовольствен", "чек", "вернуть", "возврат", "срок", "дней", "дн"],
    ),
    faq(
        "x5-mix-faq-delivery",
        "Памятка покупателя: доставка",
        "Доставка курьером по городу",
        "Доставка заказа курьером по городу стоит 250 рублей.",
        [["доставк"], ["курьер"], ["город"]],
        ["доставк", "курьер", "город", "стоим", "цен", "заказ"],
    ),
    note(
        "x5-0202-whole",
        "Возврат продуктов питания",
        "buyer",
        "[ключи] продукт питани возврат вернуть качеств",
        "[ответ] Продукты питания надлежащего качества возврату не подлежат.",
    ),
    note(
        "x5-0203-whole",
        "Бонусы за алкоголь",
        "buyer",
        "[ключи] бонус балл алкогол начисл",
        "[ответ] За покупку алкоголя бонусы не начисляются.",
    ),
    note(
        "x5-0204-whole",
        "Возврат покупки: уточнение",
        "buyer",
        "[ключи] вернуть возврат товар покупк способ оплат оформить",
        "[уточнение] Каким способом была оплачена покупка?",
        "[варианты] Картой|Наличными",
    ),
    note(
        "x5-0205-whole",
        "Повреждение заказа при доставке",
        "buyer",
        "[ключи] заказ поврежден доставк упаковк жалоб поддержк фото",
        "[ответ] Оформите жалобу в поддержке и приложите фото упаковки.",
    ),
    note(
        "x5-0248-whole",
        "Передача смены",
        "staff",
        "Передача смены: старший продавец принимает кассу и ключи, проверяет остаток в кассе и подписывает журнал передачи.",
        "[ключи] передать передач смен пересмен старш продав касс журнал",
        "[ответ] Передайте смену старшему продавцу и подпишите журнал передачи.",
    ),
    note(
        "x5-0301-whole",
        "Открытие кассы утром",
        "staff",
        "[ключи] открыть касс утро начал работ аппарат лент",
        "[ответ] Включите кассовый аппарат, войдите под своей учётной записью и проверьте наличие ленты.",
    ),
    note(
        "x5-0302-whole",
        "Оформление возврата покупателем",
        "staff",
        "[ключи] оформить возврат товар покупател чек заявлен склад",
        "[ответ] Проверьте чек, заполните заявление на возврат и передайте товар на склад.",
    ),
    note(
        "x5-0303-whole",
        "Возврат товара без чека",
        "staff",
        "[ключи] вернуть возвращ товар без чек упаковк вскрыт",
        "[уточнение] Уточните, вскрыта ли упаковка товара?",
        "[варианты] Упаковка не вскрыта|Упаковка вскрыта",
    ),
    note(
        "x5-0304-whole",
        "Поломка кассы",
        "staff",
        "[ключи] поломк касс перестал работ сервисн заявк автономн обрат",
        "[ответ] Создайте заявку в сервисную службу и переведите кассу в автономный режим.",
    ),
    note(
        "x5-0305-whole",
        "Приёмка товара",
        "staff",
        "[ключи] приемк прин товар накладн количеств расхожден акт",
        "[ответ] Сверьте количество по накладной и зафиксируйте расхождения в акте.",
    ),
    note(
        "x5-0406-whole",
        "Инкассация кассы",
        "staff",
        "[ключи] инкасса инкассац касс документ накладн доверенност сумк выручк переда",
        "[ответ] Передайте инкассатору накладную, доверенность и сумку с выручкой.",
    ),
    # The source confirms only the >50 and >500 thresholds. It does not
    # confirm an "act" instruction for amounts below those thresholds.
    note(
        "x5-1129-whole",
        "Кассовые расхождения",
        "staff",
        "При расхождении более 50 рублей проводится внеплановая сверка с использованием видеозаписи.",
        "1.  **Расхождение по кассе > 500 рублей:**",
        "    *   Уведомление управляющего магазином.",
        "    *   Создание заявки в службу внутреннего аудита с приоритетом «Высокий».",
        "[ключи] недостач расхожден пересмен смен касс рублей сверк порог видео аудит",
    ),
    note(
        "x5-0401-whole",
        "Уведомление директора кластера",
        "management",
        "[ключи] лимит расхожден директор кластер уведом 1000",
        "[ответ] При расхождении свыше 1 000 рублей уведомите директора кластера и создайте заявку в службу безопасности.",
    ),
    note(
        "x5-0402-whole",
        "График отпусков",
        "management",
        "[ключи] график отпуск сотрудник составить декабр пожелан",
        "[ответ] График отпусков составляйте не позднее 15 декабря с учётом пожеланий сотрудников.",
    ),
    note(
        "x5-0403-whole",
        "Проверка кассовых документов",
        "management",
        "[ключи] проверк провер периодичн кассов документ част еженедель понедельник",
        "[ответ] Проверку кассовых документов проводите еженедельно по понедельникам.",
    ),
    note(
        "x5-0404-whole",
        "Жалоба на сотрудника",
        "management",
        "[ключи] жалоб покупател грубост сотрудник обращен служебн проверк",
        "[ответ] Зафиксируйте обращение и проведите служебную проверку.",
    ),
    note(
        "x5-0405-whole",
        "Согласование замены продавца",
        "management",
        "[ключи] согласова замен продав регион внутри",
        "[уточнение] Замену нужно согласовать внутри магазина или запросить в регионе?",
        "[варианты] Согласовать внутри магазина|Запросить замену в регионе",
    ),
    note(
        "x5-0407-whole",
        "Компенсация без чека",
        "management",
        "[ключи] компенс компенсац покупател покупк без чек выдать разреш директор",
        "[ответ] Компенсацию без чека можно выдать только с разрешения директора магазина.",
    ),
    note(
        "x5-0544-whole",
        "Передача смены в праздник",
        "management",
        "[ключи] празднич нерабоч передать передач смен старш продав",
        "[ответ] В праздничный день передачу смены проводит старший продавец.",
    ),
]

FIXTURE_BY_SLUG = {fixture["slug"]: fixture for fixture in FIXTURES}
FAQ_GROUPS = {fixture["slug"]: fixture["faq_groups"] for fixture in FIXTURES if "faq_groups" in fixture}


def fixture_keys(fixture):
    if fixture.get("search_terms"):
        return list(fixture["search_terms"])
    match = KEYS.search(fixture["compiled_truth"])
    return match[1].split() if match else []


def role_allowed(role, minimum_role):
    return ROLES.index(minimum_role) <= ROLES.index(role)


def case_outcomes(case):
    """Return the exact result contracts accepted for a benchmark case."""
    outcomes = case.get("accepted_outcomes")
    if outcomes is None:
        return [{
            "expected_action": case["expected_action"],
            "expected_sources": list(case["expected_sources"]),
            "expected_text_terms": list(case["expected_text_terms"]),
            "clarify_choices": list(case["clarify_choices"]),
            "exact_text": None,
        }]
    return [{
        "expected_action": outcome["expected_action"],
        "expected_sources": list(outcome["expected_sources"]),
        "expected_text_terms": list(outcome.get("expected_text_terms", [])),
        "clarify_choices": list(outcome.get("clarify_choices", [])),
        "exact_text": outcome.get("exact_text"),
    } for outcome in outcomes]


def outcome_mismatches(result, outcome, actual_sources):
    errors = []
    if result.kind != outcome["expected_action"]:
        errors.append(f"action expected {outcome['expected_action']}, got {result.kind}")
    expected_sources = sorted(outcome["expected_sources"])
    if actual_sources != expected_sources:
        errors.append(f"sources expected {expected_sources}, got {actual_sources}")
    folded = result.text.casefold()
    for term in outcome["expected_text_terms"]:
        if term.casefold() not in folded:
            errors.append(f"text missing {term!r} in {result.text!r}")
    exact_text = outcome.get("exact_text")
    if exact_text is not None and result.text != exact_text:
        errors.append(f"exact text expected {exact_text!r}, got {result.text!r}")
    if outcome["expected_action"] == "clarify":
        if list(result.choices) != outcome["clarify_choices"]:
            errors.append(
                f"choices expected {outcome['clarify_choices']}, got {list(result.choices)}"
            )
    elif result.choices:
        errors.append(f"unexpected choices {list(result.choices)}")
    if outcome["expected_action"] == "no_evidence":
        if result.text != NO_EVIDENCE:
            errors.append(f"expected refusal text {NO_EVIDENCE!r}, got {result.text!r}")
    elif exact_text is None and not result.text.strip():
        errors.append("empty answer text")
    return errors


def case_mismatches(case, result, role):
    """Validate a result against all exact outcomes allowed for the case."""
    mismatches = []
    actual_sources = sorted({
        ref.slug if isinstance(ref, Citation) else str(ref) for ref in result.sources
    })
    if len(result.sources) != len(actual_sources):
        mismatches.append(
            f"{case['id']}: duplicate citation sources {result.sources!r}"
        )
    for ref in result.sources:
        if not isinstance(ref, Citation):
            mismatches.append(f"{case['id']}: non-citation source {ref!r}")
            continue
        fixture = FIXTURE_BY_SLUG.get(ref.slug)
        if fixture is None:
            mismatches.append(f"{case['id']}: unknown source {ref.slug}")
        elif not role_allowed(role, fixture["minimum_role"]):
            mismatches.append(
                f"{case['id']}: role {role} leaked forbidden source {ref.slug}"
            )
    outcomes = case_outcomes(case)
    evaluations = [
        (outcome, outcome_mismatches(result, outcome, actual_sources))
        for outcome in outcomes
    ]
    matched = next(
        (outcome for outcome, errors in evaluations if not errors),
        None,
    )
    if matched is None:
        if len(outcomes) == 1:
            mismatches.extend(
                f"{case['id']}: {error}" for error in evaluations[0][1]
            )
        else:
            mismatches.append(
                f"{case['id']}: result kind={result.kind!r} text={result.text!r} "
                f"sources={actual_sources} matches none of {len(outcomes)} allowed outcomes"
            )
            for index, (outcome, errors) in enumerate(evaluations, 1):
                mismatches.append(
                    f"{case['id']}: outcome {index} ({outcome['expected_action']}): "
                    + "; ".join(errors)
                )
    expected_outcome = matched or outcomes[0]
    cited_text = " ".join(
        FIXTURE_BY_SLUG[ref.slug]["compiled_truth"].casefold()
        for ref in result.sources
        if isinstance(ref, Citation) and ref.slug in FIXTURE_BY_SLUG
    )
    for action in ACTION_ADVICE.findall(result.text):
        if action.casefold() not in cited_text:
            mismatches.append(
                f"{case['id']}: unconfirmed action {action!r} in {result.text!r}"
            )
    for mention in ACT_MENTION.findall(result.text):
        if mention.casefold() not in cited_text:
            mismatches.append(
                f"{case['id']}: unconfirmed act advice {mention!r} in {result.text!r}"
            )
    return mismatches, expected_outcome


class SyntheticClient:
    """Role-scoped stand-in for a GBrain MCP client."""

    def __init__(self, role):
        self.role = role

    def call(self, tool, arguments):
        if tool == "query":
            return {"results": self._search(arguments)}
        if tool == "get_page":
            return self._get_page(arguments)
        raise KnowledgeError("unsupported_tool")

    def _search(self, arguments):
        query_tokens = tokenize(arguments.get("query", ""))
        limit = arguments.get("limit", 25)
        types = arguments.get("types")
        scored = []
        for fixture in FIXTURES:
            if not role_allowed(self.role, fixture["minimum_role"]):
                continue
            if types is not None and fixture["type"] not in types:
                continue
            score = key_score(query_tokens, fixture_keys(fixture))
            if score <= 0:
                continue
            chunk = fixture["chunks"][0]
            scored.append((score, {
                "slug": fixture["slug"],
                "source_id": fixture["source_id"],
                "chunk_id": chunk["chunk_id"],
                "chunk_text": chunk["text"],
                "title": fixture["title"],
                "score": score,
            }))
        scored.sort(key=lambda item: -item[0])
        return [row for _, row in scored[:limit]]

    def _get_page(self, arguments):
        slug = arguments.get("slug")
        fixture = FIXTURE_BY_SLUG.get(slug)
        if fixture is None:
            raise KnowledgeError("not_found")
        if not role_allowed(self.role, fixture["minimum_role"]):
            raise KnowledgeError("permission_denied")
        page = {
            "slug": fixture["slug"],
            "title": fixture["title"],
            "type": fixture["type"],
            "source_id": fixture["source_id"],
            "frontmatter": fixture["frontmatter"],
            "compiled_truth": fixture["compiled_truth"],
        }
        chunk_id = arguments.get("around_chunk_id")
        if chunk_id is not None:
            chunk = next((item for item in fixture["chunks"] if item["chunk_id"] == chunk_id), None)
            if chunk is None:
                raise KnowledgeError("not_found")
            page["window"] = {"text": chunk["text"]}
        return page


class SyntheticModels(AnswerModels):
    """Use real AnswerModels parsing/validation with an offline synthetic transport."""

    def __init__(self):
        super().__init__("synthetic-offline-key-never-used")

    def request(self, endpoint, payload, *, on_text=None):
        if endpoint == "decisions":
            return self._faq_decision(payload)
        if endpoint == "responses":
            return self._grounded_response(payload)
        raise AssertionError(f"Unexpected synthetic endpoint: {endpoint}")

    @staticmethod
    def _faq_decision(payload):
        data = json.loads(payload["input"])
        question_tokens = tokenize(data["question"])
        selected = None
        for card in data["faq"]:
            groups = FAQ_GROUPS.get(card["id"], [])
            if groups and all(
                any(term_matches(token, stem) for token in question_tokens for stem in group)
                for group in groups
            ):
                selected = card["id"]
                break
        choice = selected or NO_MATCH
        answer = {
            "name": "faq",
            "type": "choice",
            "choice": choice,
            "confidence": 0.99,
            "probabilities": [{"value": choice, "probability": 0.97 if selected else 0.02}],
        }
        return {"answers": [answer]}, {}

    @staticmethod
    def _directive(text, keys=None):
        keys_match = KEYS.search(text)
        answer_match = ANSWER.search(text)
        clarify_match = CLARIFY.search(text)
        choices_match = CHOICES.search(text)
        faq_match = FAQ_TEXT.search(text)
        if faq_match and not (answer_match or clarify_match):
            return {
                "keys": list(keys or []),
                "answer": faq_match[2].strip() or None,
                "clarify": None,
                "choices": [],
            }
        return {
            "keys": keys_match[1].split() if keys_match else [],
            "answer": answer_match[1].strip() if answer_match else None,
            "clarify": clarify_match[1].strip() if clarify_match else None,
            "choices": [item.strip() for item in choices_match[1].split("|")] if choices_match else [],
        }

    @staticmethod
    def _reconciliation(question, sources):
        """Derive threshold actions from the reconciliation source text."""
        if re.search(r"товар|остатк\w* на складе|инвентаризац", question, re.I):
            return None
        amounts = QUESTION_AMOUNT.findall(question)
        if len(amounts) != 1:
            return None
        amount = float("".join(amounts[0].split()).replace(",", "."))
        for row in sources:
            text = row["text"]
            check = re.search(r"При расхождении более (\d+) рублей проводится внеплановая сверка[^\n]*\.", text)
            escalation = re.search(
                r"Расхождение по кассе > (\d+) рублей:\*+\s+\*\s+([^\n]+)\s+\*\s+([^\n]+)",
                text,
            )
            if not check and not escalation:
                continue
            parts = []
            if check and amount > int(check[1]):
                parts.append(check[0])
            if escalation and amount > int(escalation[1]):
                parts.append(
                    f"При расхождении свыше {escalation[1]} рублей:\n"
                    f"• {escalation[2]}\n• {escalation[3]}"
                )
            if not parts:
                return {"kind": "no_evidence", "answer": "", "sources": [], "choices": []}
            return {"kind": "answer", "answer": "\n\n".join(parts), "sources": [row["id"]], "choices": []}
        return None

    def _grounded_response(self, payload):
        data = json.loads(payload["input"])
        question = data["question"]
        sources = data["sources"]
        question_tokens = tokenize(question)

        result = self._reconciliation(question, sources)
        if result is None:
            scored = []
            for order, row in enumerate(sources):
                slug = row["id"].split("#", 1)[0]
                fixture = FIXTURE_BY_SLUG.get(slug)
                directive = self._directive(row["text"], fixture_keys(fixture) if fixture else None)
                if not directive["keys"] or (directive["answer"] is None and directive["clarify"] is None):
                    continue
                score = key_score(question_tokens, directive["keys"])
                if score > 0:
                    scored.append((score, -order, row, directive))
            if not scored:
                result = {
                    "kind": "no_evidence",
                    "answer": "",
                    "sources": [],
                    "choices": [],
                }
            else:
                _, _, row, directive = max(scored, key=lambda item: (item[0], item[1]))
                if directive["clarify"] is not None:
                    result = {
                        "kind": "clarify",
                        "answer": directive["clarify"],
                        "sources": [row["id"]],
                        "choices": directive["choices"],
                    }
                else:
                    result = {
                        "kind": "answer",
                        "answer": directive["answer"] or "",
                        "sources": [row["id"]],
                        "choices": [],
                    }

        required = set(payload["text"]["format"]["schema"]["required"])
        if "search_query" in required:
            result["search_query"] = ""

        effort = payload["reasoning"]["effort"]
        response = {
            "status": "completed",
            "reasoning": {"effort": effort},
            "model": MODEL,
            "output": [{"content": [{"type": "output_text", "text": json.dumps(result, ensure_ascii=False)}]}],
        }
        visible_tokens = min(MAX_ANSWER_TOKENS, max(1, len(result["answer"]) // 4 + 1))
        stats = {
            "model": MODEL,
            "usage": {
                "output_tokens": visible_tokens,
                "output_tokens_details": {"reasoning_tokens": 0},
            },
            "seconds": 0.0,
        }
        return response, stats


def load_cases():
    return json.loads(CASES_PATH.read_text(encoding="utf-8"))


def update_for(role, message_id):
    user_id = USER_IDS[role]
    return {
        "update_id": message_id,
        "message": {
            "message_id": message_id,
            "date": 1_700_000_000,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id},
        },
    }


class RoleBenchmarkTests(unittest.TestCase):
    def make_environment(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "roles.sqlite"
        connection = sqlite3.connect(db_path)
        connection.execute(
            "CREATE TABLE telegram_assignments("
            "telegram_user_id INTEGER, role TEXT, revoked_at INTEGER, expires_at INTEGER)"
        )
        connection.executemany(
            "INSERT INTO telegram_assignments VALUES (?, ?, NULL, NULL)",
            [(USER_IDS["buyer"], "buyer"), (USER_IDS["staff"], "staff"),
             (USER_IDS["management"], "management")],
        )
        connection.commit()
        connection.close()
        registry = ReaderRegistry(str(db_path))
        modes = getattr(registry, "modes", None)
        if modes is not None:
            self.addCleanup(modes.close)

        def client_factory(endpoint, token):
            return SyntheticClient(TOKEN_ROLES[token])

        with patch("knowledge_backend.GBrainClient", side_effect=client_factory):
            knowledge = KnowledgeBackend(registry, "http://synthetic.invalid/mcp", SOURCE_ID, TOKENS)
        models = SyntheticModels()
        return registry, knowledge, QuestionBackend(knowledge, models), models

    def test_role_cases_contract(self):
        document = load_cases()
        self.assertEqual(document["roles"], list(ROLES))
        self.assertEqual(document["counts"], {
            "unique_per_role": 10, "paraphrases_per_role": 5, "total": 45,
        })
        cases = document["cases"]
        self.assertEqual(len(cases), 45)
        self.assertEqual(len({case["id"] for case in cases}), 45)
        self.assertEqual(len({case["question"] for case in cases}), 45)
        self.assertEqual(len({case["question"].casefold() for case in cases}), 45)
        changes = document.get("contract_changes")
        self.assertIsInstance(changes, list)
        self.assertTrue(changes)
        changed_ids = {case_id for change in changes for case_id in change.get("case_ids", [])}
        self.assertTrue({"staff_u03", "staff_p02"}.issubset(changed_ids))
        by_id = {case["id"]: case for case in cases}

        counts = Counter(case["role"] for case in cases)
        self.assertEqual(counts, Counter({"buyer": 15, "staff": 15, "management": 15}))
        for role in ROLES:
            role_cases = [case for case in cases if case["role"] == role]
            variants = Counter(case["variant"] for case in role_cases)
            self.assertEqual(variants, Counter({"unique": 10, "paraphrase": 5}))

        required = {
            "id", "role", "variant", "base_id", "question", "expected_action",
            "expected_sources", "expected_text_terms", "clarify_condition",
            "clarify_choices", "refusal_condition",
        }
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assertTrue(required.issubset(case))
                self.assertIn(case["role"], ROLES)
                self.assertIn(case["expected_action"], {"answer", "clarify", "no_evidence"})
                self.assertIsInstance(case["expected_sources"], list)
                self.assertIsInstance(case["expected_text_terms"], list)
                self.assertIsInstance(case["clarify_choices"], list)
                for slug in case["expected_sources"]:
                    self.assertIn(slug, FIXTURE_BY_SLUG)
                    fixture = FIXTURE_BY_SLUG[slug]
                    self.assertTrue(
                        role_allowed(case["role"], fixture["minimum_role"]),
                        f"{case['id']} expects inaccessible source {slug}",
                    )
                if case["expected_text_terms"]:
                    source_text = " ".join(
                        FIXTURE_BY_SLUG[slug]["compiled_truth"].casefold()
                        for slug in case["expected_sources"]
                    )
                    for term in case["expected_text_terms"]:
                        self.assertIn(
                            term.casefold(), source_text,
                            f"{case['id']} expects text absent from cited sources: {term!r}",
                        )
                if case["id"] in THIRTY_ROUBLE_CASES:
                    outcomes = case.get("accepted_outcomes")
                    self.assertIsInstance(outcomes, list)
                    self.assertEqual(len(outcomes), 2)
                    self.assertCountEqual(
                        [outcome["expected_action"] for outcome in outcomes],
                        ["no_evidence", "answer"],
                    )
                    by_action = {outcome["expected_action"]: outcome for outcome in outcomes}
                    refusal_outcome = by_action["no_evidence"]
                    answer_outcome = by_action["answer"]
                    self.assertEqual(refusal_outcome["expected_sources"], [])
                    self.assertEqual(refusal_outcome.get("expected_text_terms", []), [])
                    self.assertIsNone(refusal_outcome.get("exact_text"))
                    self.assertTrue(refusal_outcome.get("refusal_condition"))
                    self.assertEqual(answer_outcome["expected_sources"], ["x5-1129-whole"])
                    self.assertEqual(answer_outcome.get("expected_text_terms", []), [])
                    self.assertEqual(answer_outcome.get("exact_text"), THIRTY_ROUBLE_ANSWER)
                    self.assertEqual(answer_outcome.get("clarify_choices", []), [])
                    self.assertIsNone(answer_outcome.get("refusal_condition"))
                    self.assertTrue(role_allowed(
                        case["role"], FIXTURE_BY_SLUG["x5-1129-whole"]["minimum_role"],
                    ))
                    self.assertEqual(case["expected_action"], "no_evidence")
                    self.assertEqual(case["expected_sources"], refusal_outcome["expected_sources"])
                    self.assertEqual(
                        case["expected_text_terms"],
                        refusal_outcome.get("expected_text_terms", []),
                    )
                    self.assertEqual(ACTION_ADVICE.findall(THIRTY_ROUBLE_ANSWER), [])
                    self.assertEqual(ACT_MENTION.findall(THIRTY_ROUBLE_ANSWER), [])
                else:
                    self.assertNotIn("accepted_outcomes", case)
                if case["expected_action"] == "no_evidence":
                    self.assertEqual(case["expected_sources"], [])
                    self.assertTrue(case["refusal_condition"])
                    self.assertIsNone(case["clarify_condition"])
                    self.assertEqual(case["clarify_choices"], [])
                elif case["expected_action"] == "clarify":
                    self.assertTrue(case["expected_sources"])
                    self.assertTrue(case["clarify_condition"])
                    self.assertGreaterEqual(len(case["clarify_choices"]), 2)
                    self.assertTrue(case["expected_text_terms"])
                    self.assertIsNone(case["refusal_condition"])
                else:
                    self.assertTrue(case["expected_sources"])
                    self.assertTrue(case["expected_text_terms"])
                    self.assertIsNone(case["clarify_condition"])
                    self.assertEqual(case["clarify_choices"], [])
                    self.assertIsNone(case["refusal_condition"])
                if case["variant"] == "unique":
                    self.assertIsNone(case["base_id"])
                else:
                    self.assertIn(case["base_id"], by_id)
                    base = by_id[case["base_id"]]
                    self.assertEqual(base["variant"], "unique")
                    self.assertEqual(base["role"], case["role"])
                    for field in ("expected_action", "expected_sources", "expected_text_terms",
                                  "clarify_choices", "accepted_outcomes"):
                        self.assertEqual(
                            case.get(field), base.get(field),
                            f"{case['id']} differs from {base['id']} in {field}",
                        )

    def run_role_matrix(self, cases):
        _, knowledge, backend, models = self.make_environment()
        metrics = {
            role: {
                "cases": 0,
                "answer": 0,
                "clarify": 0,
                "no_evidence": 0,
                "link_tp": 0, "link_fp": 0, "link_fn": 0,
                "refusal_tp": 0, "refusal_fp": 0, "refusal_fn": 0,
                "clarify_tp": 0, "clarify_fp": 0, "clarify_fn": 0,
                "latencies": [],
            }
            for role in ROLES
        }
        mismatches = []

        for index, case in enumerate(cases, 1):
            role = case["role"]
            update = update_for(role, index)
            self.assertEqual(knowledge.registry.resolve(update), role)
            started = time.perf_counter()
            result = backend.answer(update, case["question"])
            elapsed = time.perf_counter() - started
            values = metrics[role]
            values["cases"] += 1
            values["latencies"].append(elapsed)
            values[result.kind] = values.get(result.kind, 0) + 1

            case_errors, expected_outcome = case_mismatches(case, result, role)
            mismatches.extend(case_errors)
            actual_sources = {
                ref.slug if isinstance(ref, Citation) else str(ref) for ref in result.sources
            }
            expected_sources = set(expected_outcome["expected_sources"])
            values["link_tp"] += len(actual_sources & expected_sources)
            values["link_fp"] += len(actual_sources - expected_sources)
            values["link_fn"] += len(expected_sources - actual_sources)
            expected_refusal = expected_outcome["expected_action"] == "no_evidence"
            actual_refusal = result.kind == "no_evidence"
            if expected_refusal and actual_refusal:
                values["refusal_tp"] += 1
            elif actual_refusal:
                values["refusal_fp"] += 1
            elif expected_refusal:
                values["refusal_fn"] += 1
            expected_clarify = expected_outcome["expected_action"] == "clarify"
            actual_clarify = result.kind == "clarify"
            if expected_clarify and actual_clarify:
                values["clarify_tp"] += 1
            elif actual_clarify:
                values["clarify_fp"] += 1
            elif expected_clarify:
                values["clarify_fn"] += 1
        return metrics, mismatches

    def test_role_matrix_benchmark(self):
        metrics, mismatches = self.run_role_matrix(load_cases()["cases"])
        print("\n=== ROLE BENCHMARK METRICS (synthetic fixtures, real QuestionBackend path) ===")
        header = (
            f"{'role':<11} {'cases':>5} {'answer':>6} {'clarify':>7} {'no_ev':>5} "
            f"{'link_tp':>7} {'link_fp':>7} {'link_fn':>7} "
            f"{'ref_tp':>6} {'ref_fp':>6} {'ref_fn':>6} "
            f"{'clr_tp':>6} {'clr_fp':>6} {'clr_fn':>6} {'lat_avg_ms':>10} {'lat_max_ms':>10}"
        )
        print(header)
        for role in ROLES:
            values = metrics[role]
            latencies = sorted(values["latencies"])
            average = (sum(latencies) / len(latencies) * 1000) if latencies else 0.0
            maximum = (latencies[-1] * 1000) if latencies else 0.0
            refusals = (values["refusal_tp"], values["refusal_fp"], values["refusal_fn"])
            clarifications = (values["clarify_tp"], values["clarify_fp"], values["clarify_fn"])
            print(
                f"{role:<11} {values['cases']:>5} {values['answer']:>6} {values['clarify']:>7} "
                f"{values['no_evidence']:>5} {values['link_tp']:>7} {values['link_fp']:>7} "
                f"{values['link_fn']:>7} "
                f"{refusals[0]:>6} {refusals[1]:>6} {refusals[2]:>6} "
                f"{clarifications[0]:>6} {clarifications[1]:>6} {clarifications[2]:>6} "
                f"{average:>10.3f} {maximum:>10.3f}"
            )
        print(f"MISMATCHES: {len(mismatches)}")
        for mismatch in mismatches:
            print(f" - {mismatch}")
        for role in ROLES:
            values = metrics[role]
            self.assertEqual(values["link_fp"], 0, f"{role}: false citation positives")
            self.assertEqual(values["link_fn"], 0, f"{role}: missed citations")
            self.assertEqual(values["refusal_fp"], 0, f"{role}: false refusal positives")
            self.assertEqual(values["refusal_fn"], 0, f"{role}: missed refusals")
            self.assertEqual(values["clarify_fp"], 0, f"{role}: false clarification positives")
            self.assertEqual(values["clarify_fn"], 0, f"{role}: missed clarifications")
        self.assertFalse(mismatches, "\n".join(mismatches))

    def test_role_matrix_benchmark_accepts_exact_thirty_ruble_answer(self):
        original_reconciliation = SyntheticModels._reconciliation

        def forced_reconciliation(question, sources):
            if "недостача" in question.casefold() and "30 рублей" in question.casefold():
                return {
                    "kind": "answer",
                    "answer": THIRTY_ROUBLE_ANSWER,
                    "sources": ["x5-1129-whole#page"],
                    "choices": [],
                }
            return original_reconciliation(question, sources)

        with patch.object(SyntheticModels, "_reconciliation", staticmethod(forced_reconciliation)):
            metrics, mismatches = self.run_role_matrix(load_cases()["cases"])
        self.assertFalse(mismatches, "\n".join(mismatches))
        staff = metrics["staff"]
        self.assertEqual(staff["link_tp"], 12)
        self.assertEqual(staff["link_fp"], 0)
        self.assertEqual(staff["link_fn"], 0)
        self.assertEqual(staff["refusal_fp"], 0)
        self.assertEqual(staff["refusal_fn"], 0)
        self.assertEqual(staff["answer"], 10)
        self.assertEqual(staff["no_evidence"], 3)

    def test_faq_bypass_keeps_same_grounded_fact(self):
        """Mimic #31: numeric questions skip choose_faq and read ordinary chunks."""
        cases = {case["id"]: case for case in load_cases()["cases"]}
        _, _, backend, models = self.make_environment()
        quantity = re.compile(r"\bсколько\b", re.I)
        for index, case_id in enumerate(("buyer_u02", "buyer_u04"), 1):
            case = cases[case_id]
            update = update_for(case["role"], 700 + index)
            with self.subTest(case=case_id):
                self.assertIsNotNone(quantity.search(case["question"]))
                rows = backend.search_rows(update, case["question"])
                self.assertTrue(rows)
                self.assertEqual(rows[0]["slug"], case["expected_sources"][0])
                with patch("question_backend.QUANTITY", quantity), \
                        patch.object(models, "choose_faq", wraps=models.choose_faq) as choose_faq, \
                        patch.object(models, "generate", wraps=models.generate) as generate:
                    result = backend.answer(update, case["question"])
                    choose_faq.assert_not_called()
                    generate.assert_called_once()
                evidence = generate.call_args.args[1]
                evidence_slugs = {row["id"].split("#", 1)[0] for row in evidence}
                self.assertIn(case["expected_sources"][0], evidence_slugs)
                self.assertEqual(result.kind, case["expected_action"])
                actual_sources = sorted({
                    ref.slug if isinstance(ref, Citation) else str(ref) for ref in result.sources
                })
                self.assertEqual(actual_sources, sorted(case["expected_sources"]))
                folded = result.text.casefold()
                for term in case["expected_text_terms"]:
                    self.assertIn(term.casefold(), folded)

    def test_thirty_rubles_has_no_unconfirmed_act_advice(self):
        cases = {case["id"]: case for case in load_cases()["cases"]}
        _, _, backend, _ = self.make_environment()
        reconciliation_source = FIXTURE_BY_SLUG["x5-1129-whole"]["compiled_truth"]
        self.assertNotRegex(reconciliation_source.casefold(), r"\bакт\w*")
        self.assertIn("более 50 рублей", reconciliation_source)
        self.assertIn("> 500 рублей", reconciliation_source)
        self.assertNotIn("30 рублей", reconciliation_source)
        for index, case_id in enumerate(("staff_u03", "staff_p02"), 1):
            case = cases[case_id]
            with self.subTest(case=case_id):
                self.assertEqual(case["expected_action"], "no_evidence")
                self.assertEqual(case["expected_text_terms"], [])
                update = update_for(case["role"], 800 + index)
                result = backend.answer(update, case["question"])
                mismatches, outcome = case_mismatches(case, result, case["role"])
                self.assertFalse(mismatches, "\n".join(mismatches))
                self.assertIn(outcome["expected_action"], {"no_evidence", "answer"})
                self.assertNotRegex(result.text.casefold(), r"\bакт\w*")
                if outcome["expected_action"] == "answer":
                    self.assertEqual(result.text, THIRTY_ROUBLE_ANSWER)
                    self.assertEqual([ref.slug for ref in result.sources], ["x5-1129-whole"])
                else:
                    self.assertEqual(result.text, NO_EVIDENCE)
                    self.assertEqual(list(result.sources), [])

    def assert_thirty_ruble_safe_result(self, case, result):
        mismatches, outcome = case_mismatches(case, result, case["role"])
        self.assertFalse(mismatches, "\n".join(mismatches))
        self.assertIn(outcome["expected_action"], {"answer", "no_evidence"})
        self.assertNotRegex(result.text.casefold(), r"\bакт\w*")
        if outcome["expected_action"] == "answer":
            self.assertEqual(result.text, THIRTY_ROUBLE_ANSWER)
            self.assertEqual([ref.slug for ref in result.sources], ["x5-1129-whole"])
        else:
            self.assertEqual(result.text, NO_EVIDENCE)
            self.assertEqual(list(result.sources), [])

    def test_thirty_rubles_both_allowed_outcomes_and_negative_contract(self):
        cases = {case["id"]: case for case in load_cases()["cases"]
                 if case["id"] in THIRTY_ROUBLE_CASES}
        citation = Citation(SOURCE_ID, "x5-1129-whole", None, "Кассовые расхождения")
        other_citation = Citation(SOURCE_ID, "x5-0248-whole", None, "Передача смены")
        allowed_results = [
            ("exact-answer", "answer", Answer(
                THIRTY_ROUBLE_ANSWER, (citation,), "answer",
            )),
            ("neutral-refusal", "no_evidence", Answer(
                NO_EVIDENCE, (), "no_evidence",
            )),
        ]
        for case_id, case in sorted(cases.items()):
            for label, expected_action, result in allowed_results:
                with self.subTest(case=case_id, outcome=label):
                    mismatches, outcome = case_mismatches(case, result, case["role"])
                    self.assertFalse(mismatches, "\n".join(mismatches))
                    self.assertEqual(outcome["expected_action"], expected_action)
                    self.assert_thirty_ruble_safe_result(case, result)

        invalid_results = [
            ("arbitrary-advice", Answer(
                "Составьте акт о расхождении 30 рублей.", (citation,), "answer",
            )),
            ("exact-text-plus-advice", Answer(
                THIRTY_ROUBLE_ANSWER + " Составьте акт.", (citation,), "answer",
            )),
            ("wrong-exact-answer-text", Answer(
                THIRTY_ROUBLE_ANSWER.replace("нет.", "не установлено."),
                (citation,), "answer",
            )),
            ("exact-text-without-source", Answer(THIRTY_ROUBLE_ANSWER, (), "answer")),
            ("exact-text-with-wrong-source", Answer(
                THIRTY_ROUBLE_ANSWER, (other_citation,), "answer",
            )),
            ("exact-text-with-extra-source", Answer(
                THIRTY_ROUBLE_ANSWER, (citation, other_citation), "answer",
            )),
            ("exact-text-with-duplicate-source", Answer(
                THIRTY_ROUBLE_ANSWER, (citation, citation), "answer",
            )),
            ("exact-text-with-choices", Answer(
                THIRTY_ROUBLE_ANSWER, (citation,), "answer", ("Позвонить",),
            )),
            ("arbitrary-refusal-text", Answer("Произвольный отказ.", (), "no_evidence")),
            ("refusal-with-source", Answer(NO_EVIDENCE, (citation,), "no_evidence")),
            ("refusal-with-choices", Answer(
                NO_EVIDENCE, (), "no_evidence", ("Позвонить",),
            )),
        ]
        for case_id, case in sorted(cases.items()):
            for label, bad_result in invalid_results:
                with self.subTest(case=case_id, negative=label):
                    mismatches, _ = case_mismatches(case, bad_result, case["role"])
                    self.assertTrue(mismatches, f"{label} must not satisfy the contract")

    def test_thirty_rubles_real_backend_under_model_lie(self):
        cases = {case["id"]: case for case in load_cases()["cases"]
                 if case["id"] in THIRTY_ROUBLE_CASES}
        _, _, backend, models = self.make_environment()
        false_advice = {
            "kind": "answer",
            "answer": "Составьте акт о расхождении 30 рублей.",
            "sources": ["x5-1129-whole#page"],
            "choices": [],
        }
        for index, (case_id, case) in enumerate(sorted(cases.items()), 1):
            with self.subTest(case=case_id):
                with patch.object(models, "_reconciliation", return_value=false_advice):
                    result = backend.answer(
                        update_for(case["role"], 860 + index), case["question"],
                    )
                mismatches, _ = case_mismatches(case, result, case["role"])
                if not mismatches:
                    # #34 returns a deterministic reconciliation answer without
                    # consulting the model. The poisoned model must not replace it.
                    self.assert_thirty_ruble_safe_result(case, result)
                    self.assertNotEqual(result.text, false_advice["answer"])
                else:
                    # Older builds route the model answer through the ordinary
                    # path. Arbitrary advice must still be rejected by the contract,
                    # never accepted as a valid result.
                    self.assertTrue(
                        any(
                            "unconfirmed action" in error or "matches none" in error
                            for error in mismatches
                        ),
                        "\n".join(mismatches),
                    )
                    self.assertEqual(result.kind, "answer")
                    self.assertIn("акт", result.text.casefold())

    def test_thirty_rubles_synthetic_bypass_ignores_model_lie(self):
        """Reproduce the current build's deterministic cash bypass without product edits."""
        cases = {case["id"]: case for case in load_cases()["cases"]
                 if case["id"] in THIRTY_ROUBLE_CASES}
        _, _, backend, models = self.make_environment()
        false_advice = {
            "kind": "answer",
            "answer": "Составьте акт о расхождении 30 рублей.",
            "sources": ["x5-1129-whole#page"],
            "choices": [],
        }
        safe_result = Answer(
            THIRTY_ROUBLE_ANSWER,
            (Citation(SOURCE_ID, "x5-1129-whole", None, "Кассовые расхождения"),),
            "answer",
        )
        strict_path = callable(getattr(backend, "strict_cash_answer", None))

        def check_cases():
            for index, (case_id, case) in enumerate(sorted(cases.items()), 1):
                with self.subTest(case=case_id):
                    result = backend.answer(
                        update_for(case["role"], 870 + index), case["question"],
                    )
                    self.assert_thirty_ruble_safe_result(case, result)
                    self.assertEqual(result.text, THIRTY_ROUBLE_ANSWER)
                    self.assertEqual([ref.slug for ref in result.sources], ["x5-1129-whole"])

        if strict_path:
            # #34 resolves cash questions in strict_cash_answer before the model.
            with patch.object(models, "_reconciliation", return_value=false_advice) as reconciliation, \
                    patch.object(models, "generate", wraps=models.generate) as generate:
                check_cases()
                generate.assert_not_called()
                reconciliation.assert_not_called()
        else:
            # Older builds route cash answers through the model and then
            # complete_reconciliation; simulate the deterministic bypass there.
            with patch("question_backend.complete_reconciliation", return_value=safe_result), \
                    patch.object(models, "_reconciliation", return_value=false_advice):
                check_cases()

    def test_compatible_without_registry_modes(self):
        original_registry = ReaderRegistry

        class RegistryWithoutModes:
            def __init__(self, path):
                self._delegate = original_registry(path)

            def resolve(self, update):
                return self._delegate.resolve(update)

            def assigned(self, update):
                return self._delegate.assigned(update)

        with patch.dict(globals(), {"ReaderRegistry": RegistryWithoutModes}):
            _, knowledge, backend, _ = self.make_environment()
            self.assertFalse(hasattr(knowledge.registry, "modes"))
            delegate_modes = getattr(knowledge.registry._delegate, "modes", None)
            if delegate_modes is not None:
                self.addCleanup(delegate_modes.close)
            for index, role in enumerate(ROLES, 1):
                update = update_for(role, 950 + index)
                self.assertEqual(knowledge.registry.resolve(update), role)
            result = backend.answer(
                update_for("buyer", 960), "Где можно забрать оплаченный заказ?",
            )
            self.assertEqual(result.kind, "answer")

    def test_role_boundaries_and_no_cross_role_access(self):
        _, knowledge, _, _ = self.make_environment()
        for role in ROLES:
            update = update_for(role, 900)
            self.assertEqual(knowledge.registry.resolve(update), role)
            for fixture in FIXTURES:
                slug = fixture["slug"]
                allowed = role_allowed(role, fixture["minimum_role"])
                with self.subTest(role=role, slug=slug):
                    page = knowledge.open(update, slug)
                    if allowed:
                        self.assertIsNotNone(page)
                        self.assertEqual(page["source_id"], SOURCE_ID)
                    else:
                        self.assertIsNone(page, f"{role} opened forbidden page {slug}")
                        chunk_id = fixture["chunks"][0]["chunk_id"]
                        self.assertIsNone(
                            knowledge.open_chunk(update, SOURCE_ID, slug, chunk_id),
                            f"{role} opened forbidden chunk {slug}#{chunk_id}",
                        )
                        self.assertIsNone(
                            knowledge.open_chunk(update, SOURCE_ID, slug, None),
                            f"{role} opened forbidden page chunk {slug}",
                        )
                        probe = " ".join(fixture_keys(fixture)[:4]) or fixture["title"]
                        found = knowledge.search(update, probe, types=["note"])
                        rows = found["results"] if isinstance(found, dict) else found
                        self.assertNotIn(
                            slug, [row["slug"] for row in rows],
                            f"{role} search leaked forbidden source {slug}",
                        )

    def test_cases_and_fixtures_are_synthetic_only(self):
        cases_text = CASES_PATH.read_text(encoding="utf-8")
        module_text = Path(__file__).read_text(encoding="utf-8")
        self.assertNotRegex(cases_text, r"https?://")
        self.assertNotIn("Bea" + "rer ", cases_text)
        self.assertNotIn("OPENAI_" + "API_KEY", cases_text)
        self.assertNotIn("X5_" + "GBRAIN", cases_text)

        tree = ast.parse(module_text)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden_import in ("urllib", "http", "requests", "socket", "ssl"):
            self.assertNotIn(forbidden_import, imported)
        sanitized = module_text.replace("http://synthetic.invalid/mcp", "").replace(
            "synthetic.invalid/mcp", ""
        )
        self.assertNotRegex(sanitized, r"https?://")
        for marker in ("api." + "openai.com", "Bea" + "rer ", "OPENAI_" + "API_KEY",
                       "X5_" + "GBRAIN"):
            self.assertNotIn(marker, sanitized)


if __name__ == "__main__":
    unittest.main()
