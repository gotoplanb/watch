"""A local stand-in for LaunchDarkly (ADR-088): just enough of the REST API v2 to create, read, change and
delete flags, so Watch's telemetry quiet mode lifts and restores a watched service's flag end to end
without a LaunchDarkly account.

    python local/launchdarkly-standin/standin.py --port 8015 [--data local/launchdarkly-standin/flags.json]

Loosely compatible, not complete:
- GET    /api/v2/flags/{project}                list flags
- POST   /api/v2/flags/{project}                create a flag: {key, name, variations: [{value}], environments?}
- GET    /api/v2/flags/{project}/{key}          read a flag (with every environment)
- PATCH  /api/v2/flags/{project}/{key}          semantic patch (Content-Type: ...domain-model=launchdarkly.semanticpatch)
                                                with environmentKey and instructions: turnFlagOn, turnFlagOff,
                                                updateFallthroughVariationOrRollout {variationId}, updateOffVariation {variationId}
- DELETE /api/v2/flags/{project}/{key}          delete a flag
- GET    /api/v2/projects/{project}             a minimal project with its environments

A new flag gets environments `production` and `test`, on, falling through to its first variation. Any
Authorization header is accepted unless LAUNCHDARKLY_STANDIN_TOKEN is set. Standard library only.
"""
import argparse
import json
import os
import re
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

FLAGS = re.compile(r"^/api/v2/flags/([\w.-]+)/?$")
FLAG = re.compile(r"^/api/v2/flags/([\w.-]+)/([\w.-]+)/?$")
PROJECT = re.compile(r"^/api/v2/projects/([\w.-]+)/?$")
ENVIRONMENTS = ("production", "test")
SEMANTIC = "domain-model=launchdarkly.semanticpatch"


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Store:
    def __init__(self, path=None):
        self.path, self.lock, self.flags = path, threading.Lock(), {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                self.flags = json.load(fh)

    def _save(self):
        if self.path:
            with open(self.path, "w", encoding="utf-8") as fh:
                json.dump(self.flags, fh, indent=2)

    def listing(self, project):
        return [flag for (proj, _), flag in self._items() if proj == project]

    def _items(self):
        return [(tuple(k.split("/", 1)), v) for k, v in self.flags.items()]

    def get(self, project, key):
        return self.flags.get(f"{project}/{key}")

    def create(self, project, body: dict) -> dict:
        key = body.get("key", "")
        variations = body.get("variations") or []
        if not key or not variations:
            raise Rejected(400, "key and variations are required")
        with self.lock:
            if f"{project}/{key}" in self.flags:
                raise Rejected(409, f"flag {key} already exists")
            flag = {"key": key, "name": body.get("name", key), "kind": "multivariate",
                    "variations": [{"_id": str(uuid.uuid4()), "value": v["value"], "name": v.get("name", "")}
                                   for v in variations],
                    "environments": {env: {"on": True, "fallthrough": {"variation": 0}, "offVariation": 0,
                                           "_version": 1, "lastModified": int(time.time() * 1000)}
                                     for env in body.get("environments") or ENVIRONMENTS},
                    "_version": 1, "creationDate": int(time.time() * 1000)}
            self.flags[f"{project}/{key}"] = flag
            self._save()
            return flag

    def patch(self, project, key, body: dict) -> dict:
        with self.lock:
            flag = self.flags.get(f"{project}/{key}")
            if flag is None:
                raise Rejected(404, f"no flag {key}")
            env = flag["environments"].get(body.get("environmentKey", ""))
            if env is None:
                raise Rejected(400, "environmentKey names no environment of this flag")
            ids = {v["_id"]: i for i, v in enumerate(flag["variations"])}
            for step in body.get("instructions") or []:
                kind = step.get("kind")
                if kind in ("turnFlagOn", "turnFlagOff"):
                    env["on"] = kind == "turnFlagOn"
                elif kind in ("updateFallthroughVariationOrRollout", "updateOffVariation"):
                    if step.get("variationId") not in ids:
                        raise Rejected(400, "variationId names no variation of this flag")
                    if kind == "updateOffVariation":
                        env["offVariation"] = ids[step["variationId"]]
                    else:
                        env["fallthrough"] = {"variation": ids[step["variationId"]]}
                else:
                    raise Rejected(400, f"unsupported instruction {kind!r}")
            env["_version"] += 1
            env["lastModified"] = int(time.time() * 1000)
            env["lastComment"] = body.get("comment", "")
            flag["_version"] += 1
            self._save()
            return flag

    def delete(self, project, key) -> bool:
        with self.lock:
            gone = self.flags.pop(f"{project}/{key}", None) is not None
            self._save()
            return gone


def make_handler(store: Store, token: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, body=None):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                raise Rejected(400, "body isn't JSON") from None

        def _route(self, method):
            if token and self.headers.get("Authorization", "") != token:
                return self._send(401, {"code": "unauthorized", "message": "Invalid access token"})
            path = urlparse(self.path).path
            try:
                return self._dispatch(method, path)
            except Rejected as exc:
                return self._send(exc.status, {"code": "invalid_request", "message": str(exc)})

        def _dispatch(self, method, path):
            if (m := PROJECT.match(path)) and method == "GET":
                return self._send(200, {"key": m[1], "environments": {"items": [{"key": e} for e in ENVIRONMENTS]}})
            if m := FLAGS.match(path):
                if method == "GET":
                    return self._send(200, {"items": store.listing(m[1])})
                if method == "POST":
                    return self._send(201, store.create(m[1], self._body()))
            if m := FLAG.match(path):
                project, key = m[1], m[2]
                if method == "GET":
                    flag = store.get(project, key)
                    return self._send(200, flag) if flag else self._send(404, {"code": "not_found", "message": "Unknown resource"})
                if method == "PATCH":
                    if SEMANTIC not in self.headers.get("Content-Type", ""):
                        raise Rejected(415, "only semantic patch is supported here")
                    return self._send(200, store.patch(project, key, self._body()))
                if method == "DELETE":
                    return self._send(204) if store.delete(project, key) else self._send(404, {"code": "not_found"})
            return self._send(404, {"code": "not_found", "message": "Unknown resource"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PATCH(self):
            self._route("PATCH")

        def do_DELETE(self):
            self._route("DELETE")

    return Handler


def serve(port=8015, data=None, host="127.0.0.1", token="") -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(Store(data), token))


def main():
    parser = argparse.ArgumentParser(description="A local stand-in for LaunchDarkly's REST API v2 (flags).")
    parser.add_argument("--port", type=int, default=8015)
    parser.add_argument("--data", default=None, help="keep flags in this JSON file between runs")
    args = parser.parse_args()
    server = serve(args.port, args.data, token=os.environ.get("LAUNCHDARKLY_STANDIN_TOKEN", ""))
    print(f"LaunchDarkly stand-in on http://127.0.0.1:{args.port} (list flags at /api/v2/flags/<project>)")
    server.serve_forever()


if __name__ == "__main__":
    main()
