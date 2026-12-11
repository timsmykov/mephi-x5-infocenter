"""Run three-tier corpus access checks over GBrain MCP."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))
from knowledge_backend import KnowledgeBackend, KnowledgeError, ReaderRegistry, ROLES


def message(sender, chat_id=90000, detail=None):
    return {"message": {"from": {"id": sender}, "chat": {"id": chat_id, "type": "private"},
                        "text": detail or "Проверка поиска"}}


def search_slugs(data):
    if isinstance(data, dict):
        data = data["results"]
    if not isinstance(data, list):
        raise AssertionError("Unexpected search result shape")
    return [entry["slug"] for entry in data]


def create_registry(path, accounts):
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE telegram_assignments (
            telegram_user_id INTEGER PRIMARY KEY,
            site TEXT NOT NULL, role TEXT NOT NULL, grant_name TEXT NOT NULL,
            expires_at INTEGER, revoked_at INTEGER
        )""")
        db.executemany("INSERT INTO telegram_assignments VALUES (?, ?, ?, ?, ?, ?)", accounts)


def test_semantic(backend, events, cases, allowed_by_role):
    known = allowed_by_role["management"]
    results = []
    for role, question, target in cases:
        row = {"role": role, "question": question, "target": target}
        results.append(row)
        try:
            returned = search_slugs(backend.search(events[role], question, limit=10))
        except KnowledgeError as exc:
            row.update(status="query_error", error_code=exc.code)
            continue
        except (AssertionError, KeyError, TypeError):
            row.update(status="query_error", error_code="invalid_search_result")
            continue

        allowed = allowed_by_role[role]
        found = set(returned)
        blocked = (found & known) - allowed
        read_errors = {}
        for slug in sorted(found - known):
            try:
                if backend.open(events[role], slug) is None:
                    blocked.add(slug)
            except KnowledgeError as exc:
                read_errors[slug] = exc.code

        target_rank = returned.index(target) + 1 if target in found else None
        row.update(returned=returned, target_rank=target_rank, blocked=sorted(blocked),
                   read_errors=read_errors)
        if blocked:
            row["status"] = "access_failure"
        elif read_errors:
            row["status"] = "access_check_error"
        elif target is not None and target_rank is None:
            row["status"] = "target_missing"
        else:
            row["status"] = "passed"
    return results


def run(endpoint, policy, tokens, keyword_only=False, semantic_only=False):
    records = policy["records"]
    originals = {record["id"] for record in records if record["slug"].endswith("-whole")}
    batch = policy.get("batch_id", "B01")
    assert len(originals) == policy.get("original_count", 36) and len(records) >= len(originals) > 0
    assert len({record["slug"] for record in records}) == len(records)
    with TemporaryDirectory() as temp:
        path = Path(temp) / "assignments.sqlite3"
        events = {"buyer": message(20000, chat_id=20001), "staff": message(20001), "management": message(20002)}
        accounts = [
            (20001, "store-b01", "staff", "cashier", None, None),
            (20002, "store-b01", "management", "manager", None, None),
            (21000, "store-other", "management", "shift", None, None),
            (21001, "store-b01", "management", "manager", int(time.time()) - 60, None),
            (21002, "store-b01", "unknown", "manager", None, None),
            (21003, "store-other", "staff", "floor", None, None),
        ]
        create_registry(path, accounts)
        registry = ReaderRegistry(path)
        backend = KnowledgeBackend(registry, endpoint, policy["source_id"], tokens)
        assert registry.resolve(events["buyer"]) == "buyer"
        callback = {"callback_query": {"from": {"id": 20000},
                    "message": {"chat": {"id": 20001, "type": "private"}}, "data": "role:director"}}
        assert registry.resolve(callback) == "buyer"
        assert registry.resolve(message(21001)) == "buyer"
        assert registry.resolve(message(21002)) == "buyer"
        for role, secondary in (("buyer", 21004), ("staff", 21003), ("management", 21000)):
            assert registry.resolve(message(secondary)) == role
            assert backend.client_for(message(secondary)) is backend.client_for(events[role])

        allowed_by_role = {
            role: {record["slug"] for record in records if ROLES.index(record["minimum_role"]) <= index}
            for index, role in enumerate(ROLES)
        }

        def test_role(entry):
            role, event = entry
            assert registry.resolve(event) == role
            allowed = allowed_by_role[role]
            for record in records:
                slug = record["slug"]
                if slug.endswith("-whole"):
                    data = backend.open_original(event, record["id"])
                else:
                    data = backend.open(event, slug)
                assert (data is not None) == (slug in allowed), (role, "read", slug)
                if data:
                    assert data["slug"] == slug, (role, "slug", slug)
                    if "original_sha256" in record:
                        assert data["frontmatter"]["original_sha256"] == record["original_sha256"], (role, "sha256", slug)
                        assert data["frontmatter"]["original_edition_status"] == record["edition_status"], (role, "edition", slug)
                found = set(search_slugs(backend.search(event, record["marker"], semantic=False, limit=10)))
                assert (slug in found) == (slug in allowed), (role, "keyword", slug)
                blocked_here = (found & allowed_by_role["management"]) - allowed
                assert not blocked_here, (role, "keyword leak", blocked_here)
                for other_slug in found - allowed_by_role["management"]:
                    assert backend.open(event, other_slug) is not None, (role, "cross-batch keyword leak", other_slug)

            if role == "management":
                assert len(allowed) == len(records), (role, "management coverage")
                assert all(doc.lower() + "-whole" in allowed for doc in originals)
            return role, {"readable": len(allowed), "denied": len(records) - len(allowed),
                             "direct_reads": len(records), "keyword_searches": len(records),
                             "originals": sum(doc.lower() + "-whole" in allowed for doc in originals)}

        semantic = [
            ("buyer", "Как получить заказ самовывозом в зоне выдачи и что подготовить?", "x5-1018-public"),
            ("staff", "Порядок передачи смены между кассирами, как оформить пересменку?", "x5-0248-whole"),
            ("staff", "Сотрудник магазина проверяет товар при приёмке, когда оформить расхождение?", "x5-0627-whole"),
            ("management", "Какие полномочия и задачи у начальника смены магазина при открытии и закрытии?", "x5-1023-whole"),
            ("management", "Управляющий магазином контролирует первичные документы по закрытию расходов OPEX", "x5-0384-whole"),
            ("management", "Кто получает ежемесячный сводный отчет по сервисным метрикам всех магазинов?", "x5-0340-report"),
        ]
        semantic_cases = [] if keyword_only else (semantic if batch == "B01" else policy["semantic_cases"])
        def semantic_report():
            results = test_semantic(backend, events, semantic_cases, allowed_by_role)
            return {"batch": batch, "source": policy["source_id"], "semantic_cases": len(results),
                    "semantic_results": results}

        if semantic_only:
            return semantic_report()

        with ThreadPoolExecutor(max_workers=len(ROLES)) as pool:
            matrix = dict(pool.map(test_role, events.items()))

        report = {"batch": batch, "source": policy["source_id"], "semantic_cases": 0}
        if semantic_cases:
            report = semantic_report()

        if batch == "B01":
            assert backend.open_original(events["buyer"], "X5-1018") is None
            assert backend.open_original(events["staff"], "X5-1018")["slug"] == "x5-1018-whole"
            assert backend.open(callback, "x5-1023-whole") is None
            assert backend.open(message(21000), "x5-0384-whole")["slug"] == "x5-0384-whole"
            for event in (events["staff"], message(21003)):
                for slug in ("x5-0248-whole", "x5-0627-whole", "x5-0610-public"):
                    assert backend.open(event, slug)["slug"] == slug
                assert backend.open(event, "x5-0340-report") is None
            assert backend.open(message(21001), "x5-0384-whole") is None
            assert backend.open(message(21002), "x5-0384-whole") is None
            assert backend.open(events["management"], "x5-0340-report")["slug"] == "x5-0340-report"
            assert backend.open_original(events["management"], "X5-0164")["frontmatter"]["original_edition_status"] == "неактуальная редакция"
            assert backend.open_original(events["staff"], "X5-0164") is None
            assert backend.open_original(events["management"], "X5-0610")["slug"] == "x5-0610-whole"
            assert backend.open_original(events["staff"], "X5-0610") is None

            manager_id = events["management"]["message"]["from"]["id"]
            with sqlite3.connect(path) as db:
                db.execute("UPDATE telegram_assignments SET revoked_at = ? WHERE telegram_user_id = ?",
                           (int(time.time()), manager_id))
            assert backend.open(events["management"], "x5-0384-whole") is None
            assert backend.open(events["management"], "x5-1018-public")["slug"] == "x5-1018-public"

        else:
            assert backend.client_for(callback) is backend.client_for(events["buyer"])
            assert backend.client_for(message(21001)) is backend.client_for(events["buyer"])
            assert backend.client_for(message(21002)) is backend.client_for(events["buyer"])
            assert backend.client_for(message(21000)) is backend.client_for(events["management"])
            for slug in sorted(allowed_by_role["staff"] - allowed_by_role["buyer"])[:1]:
                assert backend.open(message(21003), slug)["slug"] == slug
                assert backend.open(callback, slug) is None
            manager_id = events["management"]["message"]["from"]["id"]
            with sqlite3.connect(path) as db:
                db.execute("UPDATE telegram_assignments SET revoked_at = ? WHERE telegram_user_id = ?",
                           (int(time.time()), manager_id))
            assert backend.client_for(events["management"]) is backend.client_for(events["buyer"])
            for slug in sorted(allowed_by_role["management"] - allowed_by_role["buyer"])[:1]:
                assert backend.open(events["management"], slug) is None

        report.update(matrix=matrix, checks=[
            "Telegram sender instead of chat ID", "menu does not assign roles",
            "same rights within every tier across stores and functions", "expiry and unknown role",
            "all management originals", "revocation",
        ] + (["historical edition labelled"] if batch == "B01" else []))
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    parser.add_argument("policy", type=Path)
    parser.add_argument("tokens", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--keyword-only", action="store_true", help="Run direct reads and keyword search.")
    mode.add_argument("--semantic-only", action="store_true", help="Run semantic scenarios and report every result.")
    args = parser.parse_args()
    report = run(args.endpoint, json.loads(args.policy.read_text()), json.loads(args.tokens.read_text()),
                 keyword_only=args.keyword_only, semantic_only=args.semantic_only)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if any(row["status"] != "passed" for row in report.get("semantic_results", [])):
        sys.exit(1)
