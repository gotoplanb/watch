"""A local stand-in for Jira (ADR-086): just enough of the REST API v2 to create, read, update, delete,
comment on and search issues, so Watch's "open a bug" route runs end to end without a Jira account.

    python local/jira-standin/standin.py --port 8014 [--data local/jira-standin/issues.json]

Loosely compatible, not complete: issues live in memory (or a JSON file with --data), keys are
<PROJECT>-<n>, any Authorization header is accepted unless JIRA_STANDIN_TOKEN is set, and search
understands only `project = KEY` and `labels = name`. Standard library only.
"""
import argparse
import base64
import json
import os
import re
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ISSUE = re.compile(r"^/rest/api/2/issue/([A-Z][A-Z0-9]*-\d+)(/comment)?/?$")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path=None):
        self.path, self.lock, self.issues, self.counter = path, threading.Lock(), {}, 0
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.issues, self.counter = saved["issues"], saved["counter"]

    def _save(self):
        if self.path:
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump({"issues": self.issues, "counter": self.counter}, fh, indent=2)

    def create(self, fields: dict) -> dict:
        project = (fields.get("project") or {}).get("key") or "WATCH"
        with self.lock:
            self.counter += 1
            key = f"{project}-{self.counter}"
            self.issues[key] = {"id": str(10000 + self.counter), "key": key,
                                "fields": {**fields, "created": now(), "updated": now(),
                                           "status": {"name": "To Do"}, "comment": {"comments": []}}}
            self._save()
            return self.issues[key]

    def get(self, key):
        return self.issues.get(key)

    def update(self, key, fields: dict) -> bool:
        with self.lock:
            if key not in self.issues:
                return False
            self.issues[key]["fields"].update({**fields, "updated": now()})
            self._save()
            return True

    def delete(self, key) -> bool:
        with self.lock:
            found = self.issues.pop(key, None) is not None
            self._save()
            return found

    def comment(self, key, body: str):
        with self.lock:
            if key not in self.issues:
                return None
            comments = self.issues[key]["fields"]["comment"]["comments"]
            item = {"id": str(len(comments) + 1), "body": body, "created": now()}
            comments.append(item)
            self._save()
            return item

    def search(self, jql: str) -> list:
        terms = dict(re.findall(r"(\w+)\s*=\s*\"?([\w-]+)\"?", jql or ""))
        found = list(self.issues.values())
        if "project" in terms:
            found = [i for i in found if i["key"].startswith(terms["project"] + "-")]
        if "labels" in terms:
            found = [i for i in found if terms["labels"] in i["fields"].get("labels", [])]
        return found


def make_handler(store: Store, base_url: str, token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet unless asked
            if os.environ.get("JIRA_STANDIN_VERBOSE"):
                super().log_message(fmt, *args)

        def _send(self, code, body=None):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            if not token:
                return True
            header = self.headers.get("Authorization", "")
            if header.startswith("Bearer "):
                return header[7:] == token
            if header.startswith("Basic "):
                return base64.b64decode(header[6:]).decode(errors="replace").split(":", 1)[-1] == token
            return False

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return {}

        def _route(self, method):
            if not self._authorized():
                return self._send(401, {"errorMessages": ["You are not authenticated."]})
            url = urlparse(self.path)
            if url.path.rstrip("/") == "/rest/api/2/myself":
                return self._send(200, {"accountId": "standin", "displayName": "Jira stand-in"})
            if url.path.rstrip("/") == "/rest/api/2/issue" and method == "POST":
                fields = self._body().get("fields") or {}
                if not fields.get("summary"):
                    return self._send(400, {"errors": {"summary": "You must specify a summary of the issue."}})
                issue = store.create(fields)
                return self._send(201, {"id": issue["id"], "key": issue["key"],
                                        "self": f"{base_url}/rest/api/2/issue/{issue['id']}"})
            if url.path.rstrip("/") == "/rest/api/2/search" and method == "GET":
                issues = store.search(parse_qs(url.query).get("jql", [""])[0])
                return self._send(200, {"startAt": 0, "maxResults": len(issues), "total": len(issues), "issues": issues})
            if url.path.startswith("/browse/") and method == "GET":  # the link Watch puts in the history
                issue = store.get(url.path.split("/")[2])
                return self._send(200, issue) if issue else self._send(404, {"errorMessages": ["Issue does not exist."]})
            match = ISSUE.match(url.path)
            if not match:
                return self._send(404, {"errorMessages": ["Not found in the stand-in."]})
            key, comment = match.groups()
            if comment and method == "POST":
                item = store.comment(key, str(self._body().get("body", "")))
                return self._send(201, item) if item else self._send(404, {"errorMessages": ["Issue does not exist."]})
            if method == "GET":
                issue = store.get(key)
                return self._send(200, issue) if issue else self._send(404, {"errorMessages": ["Issue does not exist."]})
            if method == "PUT":
                ok = store.update(key, self._body().get("fields") or {})
                return self._send(204) if ok else self._send(404, {"errorMessages": ["Issue does not exist."]})
            if method == "DELETE":
                return self._send(204) if store.delete(key) else self._send(404, {"errorMessages": ["Issue does not exist."]})
            return self._send(405, {"errorMessages": ["Method not allowed."]})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PUT(self):
            self._route("PUT")

        def do_DELETE(self):
            self._route("DELETE")

    return Handler


def serve(port=8014, data=None, host="127.0.0.1", token="") -> ThreadingHTTPServer:
    base = f"http://{host}:{port}"
    return ThreadingHTTPServer((host, port), make_handler(Store(data), base, token))


def main():
    parser = argparse.ArgumentParser(description="A local stand-in for Jira's REST API v2 (create, read, "
                                                 "update, delete, comment, search).")
    parser.add_argument("--port", type=int, default=8014)
    parser.add_argument("--data", default=None, help="keep issues in this JSON file between runs")
    args = parser.parse_args()
    server = serve(args.port, args.data, token=os.environ.get("JIRA_STANDIN_TOKEN", ""))
    print(f"Jira stand-in on http://127.0.0.1:{args.port} (browse issues at /rest/api/2/search)")
    server.serve_forever()


if __name__ == "__main__":
    main()
