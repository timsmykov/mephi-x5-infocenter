"""Run the isolated B01 access contract over GBrain MCP."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "telegram-bot"))
from knowledge_backend import KnowledgeBackend, Reader, ReaderRegistry


def message(sender, chat_id=90000, detail=None):
    return {"message": {"from": {"id": sender}, "chat": {"id": chat_id, "type": "private"},
                        "text": detail or "Проверка поиска"}}


def matches(data):
    if isinstance(data, dict):
        data = data["results"]
    if not isinstance(data, list):
        raise AssertionError("Unexpected search result shape")
    return {entry["slug"] for entry in data}


def create_registry(path, accounts):
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE telegram_assignments (
            telegram_user_id INTEGER PRIMARY KEY,
            site TEXT NOT NULL, role TEXT NOT NULL, grant_name TEXT NOT NULL,
            expires_at INTEGER, revoked_at INTEGER
        )""")
        db.executemany("INSERT INTO telegram_assignments VALUES (?, ?, ?, ?, ?, ?)", accounts)


def run(endpoint, policy, tokens, keyword_only=False):
    records = policy["records"]
    originals = {record["id"] for record in records if record["slug"].endswith("-whole")}
    assert len(originals) == 36 and len(records) == 50
    with TemporaryDirectory() as temp:
        path = Path(temp) / "assignments.sqlite3"
        accounts = []
        events = {"buyer": message(20000, chat_id=20001)}
        for sender, (profile, reader) in enumerate(policy["readers"].items(), 20000):
            if profile != "buyer":
                events[profile] = message(sender)
                accounts.append((sender, "store-b01", reader["role"], profile, None, None))
        accounts += [
            (21000, "store-other", "management", "manager", None, None),
            (21001, "store-b01", "management", "manager", int(time.time()) - 60, None),
            (21002, "store-b01", "staff", "manager", None, None),
            (21003, "store-other", "staff", "cashier", None, None),
        ]
        create_registry(path, accounts)
        registry = ReaderRegistry(path, "store-b01")
        grants = {name: (reader["role"], tokens[name]) for name, reader in policy["readers"].items()}
        backend = KnowledgeBackend(registry, endpoint, policy["source_id"], grants)
        assert registry.resolve(events["buyer"]) == Reader("buyer", "buyer")
        callback = {"callback_query": {"from": {"id": 20000},
                    "message": {"chat": {"id": 20001, "type": "private"}}, "data": "role:director"}}
        assert registry.resolve(callback) == Reader("buyer", "buyer")
        assert registry.resolve(message(21000)) == Reader("management", "manager")
        assert registry.resolve(message(21003)) == Reader("buyer", "buyer")
        assert registry.resolve(message(21001)) == Reader("buyer", "buyer")

        def test_role(entry):
            profile, event = entry
            reader = policy["readers"][profile]
            assert registry.resolve(event) == Reader(reader["role"], profile)
            groups = {"public", *reader["groups"]}
            allowed = {r["slug"] for r in records if groups.intersection(r["groups"])}
            for record in records:
                slug = record["slug"]
                data = backend.open(event, slug)
                assert (data is not None) == (slug in allowed), (profile, "read", slug)
                if data:
                    assert data["slug"] == slug, (profile, "slug", slug)
                found = matches(backend.search(event, record["marker"], semantic=False))
                assert (slug in found) == (slug in allowed), (profile, "keyword", slug)
                assert found <= allowed, (profile, "leak", found - allowed)

            if reader["role"] == "management":
                assert len(allowed) == len(records), (profile, "management coverage")
                assert all(doc.lower() + "-whole" in allowed for doc in originals)
            return profile, {"readable": len(allowed), "denied": len(records) - len(allowed),
                             "direct_reads": len(records), "keyword_searches": len(records),
                             "originals": sum(doc.lower() + "-whole" in allowed for doc in originals)}

        with ThreadPoolExecutor(max_workers=6) as pool:
            matrix = dict(pool.map(test_role, events.items()))

        semantic = [
            ("buyer", "Как получить заказ самовывозом в зоне выдачи и что подготовить?", "x5-1018-public"),
            ("cashier", "Порядок передачи смены между кассирами, как оформить пересменку?", "x5-0248-whole"),
            ("floor", "Сотрудник магазина проверяет товар при приёмке, когда оформить расхождение?", "x5-0627-whole"),
            ("shift", "Какие полномочия и задачи у начальника смены магазина при открытии и закрытии?", "x5-1023-whole"),
            ("manager", "Управляющий магазином контролирует первичные документы по закрытию расходов OPEX", "x5-0384-whole"),
            ("specialist", "Кто получает ежемесячный сводный отчет по сервисным метрикам всех магазинов?", "x5-0340-report"),
        ]
        semantic_cases = [] if keyword_only else semantic
        for profile, question, target in semantic_cases:
            allowed = {r["slug"] for r in records if {"public", *policy["readers"][profile]["groups"]}.intersection(r["groups"])}
            found = matches(backend.search(events[profile], question))
            assert target in found, (profile, "semantic target", target, sorted(found))
            assert found <= allowed, (profile, "semantic leak", found - allowed)

        assert backend.open_original(events["buyer"], "X5-1018") is None
        assert backend.open_original(events["cashier"], "X5-1018")["slug"] == "x5-1018-whole"
        assert backend.open(callback, "x5-1023-whole") is None
        assert backend.open(message(21000), "x5-0384-whole")["slug"] == "x5-0384-whole"
        assert backend.open(message(21003), "x5-0248-whole") is None
        assert backend.open(message(21001), "x5-0384-whole") is None
        assert backend.open(message(21002), "x5-0384-whole") is None
        assert backend.open(events["manager"], "x5-0340-report")["slug"] == "x5-0340-report"
        assert backend.open(events["specialist"], "x5-0340-report")["slug"] == "x5-0340-report"
        assert backend.open_original(events["shift"], "X5-0164")["frontmatter"]["original_edition_status"] == "архив"
        assert backend.open_original(events["floor"], "X5-0164") is None
        assert backend.open_original(events["manager"], "X5-0610")["slug"] == "x5-0610-whole"
        assert backend.open_original(events["cashier"], "X5-0610") is None

        manager_id = events["manager"]["message"]["from"]["id"]
        with sqlite3.connect(path) as db:
            db.execute("UPDATE telegram_assignments SET revoked_at = ? WHERE telegram_user_id = ?",
                       (int(time.time()), manager_id))
        assert backend.open(events["manager"], "x5-0384-whole") is None
        assert backend.open(events["manager"], "x5-1018-public")["slug"] == "x5-1018-public"

        return {"source": policy["source_id"], "matrix": matrix, "semantic_cases": len(semantic_cases),
                "checks": ["Telegram sender instead of chat ID", "menu does not assign roles",
                           "management across stores", "other-store staff and expiry", "grant must match the role",
                           "all management originals", "archive labelled", "revocation"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint")
    parser.add_argument("policy", type=Path)
    parser.add_argument("tokens", type=Path)
    parser.add_argument("--keyword-only", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args.endpoint, json.loads(args.policy.read_text()),
                         json.loads(args.tokens.read_text()), args.keyword_only), ensure_ascii=False, indent=2))
