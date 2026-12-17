"""Read-only Telegram Mini App. The public web shell has no corpus or API key."""
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sqlite3
from threading import BoundedSemaphore, Thread
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from knowledge_backend import KnowledgeError

DOCS_URL = os.getenv("X5_DOCS_URL", "")
ORIGIN = "https://" + urlsplit(DOCS_URL).netloc
LABELS = {"buyer": "Покупатель", "staff": "Сотрудник", "management": "Менеджер"}


def document_button(ref=None):
    query = {"source": ref.source_id, "slug": ref.slug, "chunk": ref.chunk_id or ""} if ref else {}
    return {"web_app": {"url": DOCS_URL + ("?" + urlencode(query) if ref else "")}}


def verified_update(raw, token):
    if not isinstance(raw, str) or not raw or len(raw) > 10000:
        raise ValueError()
    items = parse_qsl(raw, strict_parsing=True, keep_blank_values=True, max_num_fields=40)
    values = dict(items)
    if len(values) != len(items):
        raise ValueError()
    signature = values.pop("hash", "")
    payload = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
    if not hmac.compare_digest(signature, hmac.digest(secret, payload.encode(), hashlib.sha256).hex()):
        raise ValueError()
    if not -30 <= time.time() - int(values["auth_date"]) <= 900:
        raise ValueError()
    uid = json.loads(values["user"])["id"]
    if type(uid) is not int or uid <= 0:
        raise ValueError()
    return {"message": {"chat": {"type": "private", "id": uid}, "from": {"id": uid}}}


def clean(text):
    return re.sub(r"(?im)^\s*acl[a-z0-9_-]+\s*$", "\n", text or "").strip()


def lookup(k, u, data):
    role = k.registry.resolve(u)
    result = {"role": LABELS[role]}
    slug = data.get("slug", "")
    source = data.get("source", "")
    query = " ".join(data.get("query", "").split())[:150]
    if not slug and re.fullmatch(r"(?i)(?:[xх]5-)?[0-9]{4}", query):
        doc = k.open_original(u, "X5-" + query[-4:])
        if not doc or doc.get("type") != "note":
            raise LookupError()
        source, slug = doc["source_id"], doc["slug"]
    if slug:
        clients = k.clients_by_source.get(source)
        if not clients or not re.fullmatch("[a-z0-9_-]{1,160}", slug):
            raise LookupError()
        page = clients[role].call("get_page", {"source_id": source, "slug": slug})
        if (not page or page.get("slug") != slug or page.get("source_id") != source
                or page.get("type") != "note" or not page.get("compiled_truth") or page.get("deleted_at")):
            raise LookupError()
        excerpt = ""
        if data.get("chunk"):
            fragment = k.open_chunk(u, source, slug, int(data["chunk"]))
            if not fragment:
                raise LookupError()
            excerpt = clean(fragment["window"]["text"])
        result.update(title=page.get("title") or slug, text=clean(page["compiled_truth"]), excerpt=excerpt)
    elif query:
        rows = k.search(u, query, semantic=False, types=["note"])
        items = {}
        for r in (rows["results"] if isinstance(rows, dict) else rows):
            key = (r["source_id"], r["slug"])
            items.setdefault(key, {"source": key[0], "slug": key[1], "title": r.get("title") or key[1]})
        result["items"] = list(items.values())
    if k.registry.resolve(u) != role:
        raise LookupError()
    return result


def start(knowledge, token):
    capacity = BoundedSemaphore(6)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, result=None):
            content = json.dumps(result, ensure_ascii=False).encode() if result else b""
            self.send_response(code)
            self.send_header("Access-Control-Allow-Origin", ORIGIN)
            self.send_header("Access-Control-Allow-Methods", "POST")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_OPTIONS(self):
            self.respond(204)

        def do_POST(self):
            if self.path != "/x5-docs-api" or self.headers.get("Origin") != ORIGIN:
                return self.respond(403)
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 16384:
                    raise ValueError()
                data = json.loads(self.rfile.read(length))
                user = verified_update(data["auth"], token)
            except (TypeError, LookupError, ValueError, RecursionError):
                return self.respond(401)
            if not capacity.acquire(blocking=False):
                return self.respond(429)
            try:
                result = lookup(knowledge, user, data)
            except (LookupError, TypeError, ValueError, AttributeError, KnowledgeError):
                return self.respond(404)
            except sqlite3.Error:
                return self.respond(503)
            finally:
                capacity.release()
            self.respond(200, result)

    server = ThreadingHTTPServer(("0.0.0.0", 8091), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server

