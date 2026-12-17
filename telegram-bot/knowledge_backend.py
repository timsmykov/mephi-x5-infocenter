"""Read-only retrieval for trusted Telegram updates."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPException
import re
import sqlite3
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROLES = ("buyer", "staff", "management")


class ReaderRegistry:
    def __init__(self, path, modes=None):
        self.path = path
        self.lock = Lock()
        self.modes = sqlite3.connect(modes or ":memory:", check_same_thread=False)
        self.modes.execute("CREATE TABLE IF NOT EXISTS simulations (sender INTEGER PRIMARY KEY, role TEXT NOT NULL)")

    @staticmethod
    def sender(update):
        return (update.get("callback_query") or update.get("message", {})).get("from", {}).get("id")

    def resolve(self, update):
        assigned = self.assigned(update)
        if assigned != "management":
            return assigned
        with self.lock:
            row = self.modes.execute("SELECT role FROM simulations WHERE sender=?", (self.sender(update),)).fetchone()
        return row[0] if row and row[0] in ROLES else assigned

    def switch(self, update, role):
        if role not in ROLES or self.assigned(update) != "management":
            return False
        with self.lock, self.modes:
            self.modes.execute("INSERT OR REPLACE INTO simulations VALUES (?,?)", (self.sender(update), role))
        return True

    def assigned(self, update):
        if "callback_query" in update:
            event = update["callback_query"]
            message = event.get("message", {})
        else:
            message = update.get("message", {})
            event = message
        sender_id = event.get("from", {}).get("id")
        if message.get("chat", {}).get("type") != "private" or type(sender_id) is not int:
            return "buyer"

        with closing(sqlite3.connect(self.path)) as connection:
            assignment = connection.execute(
                """SELECT role FROM telegram_assignments
                WHERE telegram_user_id = ? AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)""",
                (sender_id, int(time.time())),
            ).fetchone()
        if not assignment or assignment[0] not in ROLES:
            return "buyer"
        return assignment[0]


class KnowledgeError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class GBrainClient:
    def __init__(self, endpoint, token):
        self.endpoint = endpoint
        self.token = token
        self.session = None
        self.version = "2025-03-26"
        self.request_id = 0
        self.initialized = False
        self.lock = Lock()

    def call(self, tool, arguments):
        with self.lock:
            try:
                try:
                    return self.call_locked(tool, arguments)
                except KnowledgeError as exc:
                    if exc.code != "http_404" or not self.session:
                        raise
                    # The server expired its MCP session. Retry this read once.
                    self.session = None
                    self.initialized = False
                    return self.call_locked(tool, arguments)
            except (KeyError, TypeError, AttributeError) as exc:
                raise KnowledgeError("invalid_mcp_response") from exc

    def call_locked(self, tool, arguments):
        if not self.initialized:
            initialized = self.send("initialize", {
                "protocolVersion": self.version, "capabilities": {},
                "clientInfo": {"name": "x5-infocenter", "version": "0.1"},
            })
            self.version = initialized["protocolVersion"]
            self.send("notifications/initialized", {}, notification=True)
            self.initialized = True
        result = self.send("tools/call", {"name": tool, "arguments": arguments})
        if "structuredContent" in result:
            data = result["structuredContent"]
        else:
            texts = [block["text"] for block in result.get("content", []) if block["type"] == "text"]
            try:
                data = json.loads(texts[0])
            except (ValueError, IndexError):
                if result.get("isError") and texts and "not found" in texts[0].lower():
                    raise KnowledgeError("not_found") from None
                raise KnowledgeError("invalid_tool_result") from None
        if result.get("isError") or (isinstance(data, dict) and "error" in data):
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):
                code = error.get("code", "tool_error")
            else:
                code = data.get("code", "tool_error") if isinstance(data, dict) else "tool_error"
            raise KnowledgeError(code)
        return data

    def send(self, method, params, notification=False):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.version,
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self.request_id += 1
            body["id"] = self.request_id
        request = Request(self.endpoint, json.dumps(body).encode(), headers=headers)
        try:
            with urlopen(request, timeout=35) as response:
                self.session = response.headers.get("Mcp-Session-Id", self.session)
                if notification:
                    return None
                if response.headers.get_content_type() == "text/event-stream":
                    data = None
                    for line in response:
                        if line.startswith(b"data:"):
                            event = json.loads(line[5:])
                            if event.get("id") == self.request_id:
                                data = event
                                break
                    if data is None:
                        raise KnowledgeError("invalid_mcp_stream")
                else:
                    data = json.load(response)
        except HTTPError as exc:
            raise KnowledgeError(f"http_{exc.code}") from None
        except (HTTPException, URLError, OSError, ValueError):
            raise KnowledgeError("invalid_mcp_response") from None
        if "error" in data:
            raise KnowledgeError(data["error"].get("code", "mcp_error"))
        return data["result"]


class KnowledgeBackend:
    def __init__(self, registry, endpoint, source_id, tokens, *, extra_sources=None):
        self.registry = registry
        self.source_id = source_id
        self.clients_by_source = {}
        for source, keys in {source_id: tokens, **(extra_sources or {})}.items():
            if set(keys) != set(ROLES) or not all(keys.values()) or len(set(keys.values())) != len(ROLES):
                raise ValueError("Configure one distinct read token per role and source.")
            self.clients_by_source[source] = {role: GBrainClient(endpoint, key) for role, key in keys.items()}

    def client_for(self, update):
        return self.clients_by_source[self.source_id][self.registry.resolve(update)]

    def search(self, update, question, *, semantic=True, limit=25, types=None):
        role = self.registry.resolve(update)

        def lookup(source, clients):
            arguments = {"query": question, "source_id": source, "limit": limit}
            if types is not None:
                arguments["types"] = types
            if not semantic:
                arguments["match"] = "keyword"
            return clients[role].call("query" if semantic else "search", arguments)

        if len(self.clients_by_source) == 1:
            return lookup(self.source_id, self.clients_by_source[self.source_id])
        rows = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            searches = [pool.submit(lookup, source, clients) for source, clients in self.clients_by_source.items()]
            for search in searches:
                found = search.result()
                rows.extend(found["results"] if isinstance(found, dict) else found)
        return sorted(rows, key=lambda row: row.get("score") or 0, reverse=True)[:limit]

    def open(self, update, slug):
        role = self.registry.resolve(update)
        for source, clients in self.clients_by_source.items():
            try:
                return clients[role].call("get_page", {"slug": slug, "source_id": source})
            except KnowledgeError as exc:
                if exc.code not in ("not_found", "page_not_found", "permission_denied"):
                    raise
        return None

    def open_chunk(self, update, source_id, slug, chunk_id):
        clients = self.clients_by_source.get(source_id)
        if not clients:
            return None
        if chunk_id is None:
            page = self.open(update, slug)
            if (page and page.get("source_id") == source_id and page.get("slug") == slug
                    and page.get("type") == "note" and page.get("compiled_truth")):
                return {**page, "window": {"text": page["compiled_truth"]}}
            return None
        role = self.registry.resolve(update)
        try:
            page = clients[role].call("get_page", {
                "slug": slug, "source_id": source_id, "around_chunk_id": chunk_id, "context_lines": 0,
            })
        except KnowledgeError as exc:
            if exc.code in ("not_found", "page_not_found", "permission_denied", "revision_changed"):
                return None
            raise
        if page.get("source_id") == source_id and page.get("slug") == slug and page.get("window", {}).get("text"):
            return page
        return None

    def open_original(self, update, document_id):
        if not re.fullmatch(r"X5-\d{4}", document_id):
            raise ValueError("Invalid document ID.")
        return self.open(update, document_id.lower() + "-whole")
