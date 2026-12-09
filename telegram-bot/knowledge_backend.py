"""Read-only retrieval for trusted Telegram updates."""
from dataclasses import dataclass
import json
import re
import sqlite3
from threading import Lock
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class Reader:
    role: str
    grant: str


class ReaderRegistry:
    def __init__(self, path, site):
        self.path = path
        self.site = site

    def resolve(self, update):
        if "callback_query" in update:
            event = update["callback_query"]
            message = event.get("message", {})
        else:
            message = update.get("message", {})
            event = message
        sender_id = event.get("from", {}).get("id")
        if message.get("chat", {}).get("type") != "private" or type(sender_id) is not int:
            return Reader("buyer", "buyer")

        with sqlite3.connect(self.path) as connection:
            assignment = connection.execute(
                """SELECT role, grant_name FROM telegram_assignments
                WHERE telegram_user_id = ? AND (role = 'management' OR site = ?)
                  AND revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)""",
                (sender_id, self.site, int(time.time())),
            ).fetchone()
        if not assignment or assignment[0] not in ("staff", "management"):
            return Reader("buyer", "buyer")
        return Reader(*assignment)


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
            return self.call_locked(tool, arguments)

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
        except (URLError, OSError, ValueError):
            raise KnowledgeError("invalid_mcp_response") from None
        if "error" in data:
            raise KnowledgeError(data["error"].get("code", "mcp_error"))
        return data["result"]


class KnowledgeBackend:
    def __init__(self, registry, endpoint, source_id, grants):
        self.registry = registry
        self.source_id = source_id
        self.grants = {
            name: (role, GBrainClient(endpoint, token))
            for name, (role, token) in grants.items()
        }
        if self.grants["buyer"][0] != "buyer":
            raise ValueError("The buyer grant must use the buyer role.")

    def client_for(self, update):
        reader = self.registry.resolve(update)
        grant = self.grants.get(reader.grant)
        if grant is None or grant[0] != reader.role:
            grant = self.grants["buyer"]
        return grant[1]

    def search(self, update, question, *, semantic=True):
        arguments = {"query": question, "source_id": self.source_id, "limit": 10}
        if not semantic:
            arguments["match"] = "keyword"
        return self.client_for(update).call("query" if semantic else "search", arguments)

    def open(self, update, slug):
        try:
            return self.client_for(update).call("get_page", {
                "slug": slug, "source_id": self.source_id,
            })
        except KnowledgeError as exc:
            if exc.code in ("not_found", "page_not_found"):
                return None
            raise

    def open_original(self, update, document_id):
        if not re.fullmatch(r"X5-\d{4}", document_id):
            raise ValueError("Invalid document ID.")
        return self.open(update, document_id.lower() + "-whole")
