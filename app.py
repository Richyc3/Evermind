#!/usr/bin/env python3
"""Evermind server — Python standard library only.

Run:  python3 app.py            (then open http://localhost:8765)
Env:  PORT=8765  HOST=127.0.0.1 (set HOST=0.0.0.0 on a host)
      EVERMIND_DATA=data/memories.json
      EVERMIND_CONTEXT_LAYER=local   (default; free, offline)
      EVERMIND_CONTEXT_LAYER=meko    (captures/edits/forgets mirror to a
                                      free Meko datapack; local cache
                                      stays the working store, and any
                                      Meko outage falls back to it)
      EVERMIND_MEKO_TRANSPORT=helper (local default; Muse secure storage)
      EVERMIND_MEKO_TRANSPORT=env    (demo build; MEKO_API_KEY +
                                      MEKO_DATAPACK_ID from the host's
                                      secret settings, never the repo)
Free-only: no payments, ever. See README for the Meko quota caution.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from evermind_core import Evermind, MekoNotConfigured, make_context_layer, token_dashboard
from seed_data import seed_memories

ROOT = Path(__file__).resolve().parent
DATA_PATH = Path(os.environ.get("EVERMIND_DATA", ROOT / "data" / "memories.json"))


def build_app() -> Evermind:
    try:
        layer = make_context_layer(DATA_PATH)
    except MekoNotConfigured as exc:
        print(f"[evermind] {exc}\n[evermind] Falling back to local layer.")
        from evermind_core import LocalContextLayer
        layer = LocalContextLayer(DATA_PATH)
    app = Evermind(layer)
    if not layer.list():
        layer.replace_all(seed_memories())
        print(f"[evermind] Seeded demo memories into {DATA_PATH}")
    return app


APP = build_app()
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/static/style.css": ("style.css", "text/css"),
          "/static/app.js": ("app.js", "text/javascript")}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # keep the console calm
        print(f"[evermind] {self.command} {self.path}")

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path in STATIC:
            name, ctype = STATIC[path]
            file = ROOT / "static" / name
            if not file.exists():
                return self._json({"error": "missing static file"}, 500)
            body = file.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/health":
            self._json({"ok": True, "layer": APP.layer.name,
                        "transport": getattr(APP.layer, "transport",
                                             None),
                        "memories": len(APP.layer.list())})
        elif path == "/api/memories":
            q = (query.get("q") or [""])[0].lower()
            kind = (query.get("kind") or [""])[0]
            items = APP.layer.list()
            if kind:
                items = [m for m in items if m.kind == kind]
            if q:
                items = [m for m in items
                         if q in m.text.lower() or q in " ".join(m.tags)]
            self._json({"memories": [m.to_dict() for m in items]})
        elif path == "/api/today":
            self._json(APP.today())
        elif path == "/api/dashboard":
            custom = (query.get("question") or [""])[0].strip()
            questions = [custom] if custom else None
            self._json(token_dashboard(APP.planner, questions))
        elif path == "/api/activity":
            self._json({"activity": list(reversed(APP.activity))})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        data = self._body()
        if path == "/api/memories":
            try:
                memory = APP.capture(data.get("text", ""),
                                     kind=data.get("kind") or None,
                                     due_at=data.get("due_at") or None)
            except ValueError as exc:
                return self._json({"error": str(exc)}, 400)
            self._json({"memory": memory.to_dict(),
                        "warning": getattr(APP.layer, "last_warning",
                                           None)}, 201)
        elif path == "/api/ask":
            question = (data.get("question") or "").strip()
            if not question:
                return self._json({"error": "Ask a question first."}, 400)
            self._json(APP.ask(question))
        elif path == "/api/reset":
            APP.layer.replace_all(seed_memories())
            APP.activity.clear()
            self._json({"ok": True, "memories": len(APP.layer.list())})
        else:
            self._json({"error": "not found"}, 404)

    def do_PATCH(self):
        path = urlparse(self.path).path
        if path.startswith("/api/memories/"):
            memory_id = path.rsplit("/", 1)[-1]
            data = self._body()
            changes = {k: data[k] for k in
                       ("text", "kind", "tags", "due_at", "status")
                       if k in data}
            if "text" in changes and not str(changes["text"]).strip():
                return self._json({"error": "Memory text can't be empty."}, 400)
            updated = APP.layer.update(memory_id, **changes)
            if updated is None:
                return self._json({"error": "memory not found"}, 404)
            APP._log("capture-agent", "Edited a memory — every agent sees "
                                      "the new version.")
            self._json({"memory": updated.to_dict(),
                        "warning": getattr(APP.layer, "last_warning",
                                           None)})
        else:
            self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        if path.startswith("/api/memories/"):
            memory_id = path.rsplit("/", 1)[-1]
            if APP.forget(memory_id):
                self._json({"ok": True, "forgotten": memory_id,
                            "warning": getattr(APP.layer,
                                               "last_warning", None)})
            else:
                self._json({"error": "memory not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    host = os.environ.get("HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[evermind] Running at http://localhost:{port} "
          f"(layer: {APP.layer.name}, memories: {len(APP.layer.list())})")
    print("[evermind] Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[evermind] Stopped. Your memories stay in "
              f"{DATA_PATH}.")
