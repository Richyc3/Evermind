"""Evermind core: three agents sharing one context layer.

The context layer is an adapter interface. LocalContextLayer (JSON file)
is the free, offline working store. MekoContextLayer mirrors captures
into a free Meko datapack and searches it, over one of two transports:

- ``helper`` (local default): the Muse custom.meko helper client
  injects the API key from Muse secure storage; this code never
  sees a key.
- ``env`` (Slice 4 demo build): a direct Streamable-HTTP MCP client
  reads MEKO_API_KEY from the process environment at call time only
  (set it in the host's secret settings, never in code, a repo, or
  chat) and calls https://mcp.mekodata.ai/mcp with a Bearer header.
  The key is never logged, printed, or stored by this code.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import threading
import time
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

KINDS = ("note", "link", "task", "person", "decision", "idea")

STOPWORDS = {
    "a", "an", "the", "i", "me", "my", "we", "you", "what", "when", "where",
    "who", "whom", "did", "do", "does", "is", "are", "was", "were", "about",
    "of", "to", "for", "in", "on", "at", "and", "or", "that", "this", "it",
    "with", "from", "have", "has", "had", "any", "anything", "tell", "show",
    "remind", "remember", "please", "evermind",
}

TAG_KEYWORDS = {
    "launch": ("launch", "release", "ship", "publish", "waitlist", "founders"),
    "pricing": ("price", "pricing", "$", "cost", "paid", "free tier"),
    "video": ("video", "edit", "editor", "reel", "shorts", "youtube", "tiktok"),
    "design": ("design", "logo", "emblem", "color", "font", "layout"),
    "health": ("dentist", "doctor", "gym", "sleep", "walk", "appointment"),
    "family": ("mom", "dad", "sister", "brother", "family", "birthday"),
    "work": ("job", "application", "interview", "shift", "resume"),
    "money": ("budget", "rent", "bill", "invoice", "bank"),
    "idea": ("idea", "what if", "maybe we", "concept"),
    "follow-up": ("follow up", "follow-up", "check in", "reach out", "call back", "email back"),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def tokenize(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9']+", text.lower()) if t not in STOPWORDS]


def estimate_tokens(text: str) -> int:
    """Deterministic token estimate, identical for baseline and retrieval.

    Counts word and punctuation units — close enough to compare two prompts
    fairly, and fully reproducible from the strings actually built. It is an
    estimator, not a vendor tokenizer; the README says so plainly.
    """
    if not text:
        return 0
    return len(re.findall(r"\w+|[^\w\s]", text))


@dataclass
class Memory:
    text: str
    kind: str = "note"
    tags: list[str] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    created_at: str = field(default_factory=now_iso)
    due_at: str | None = None          # ISO date, for tasks / follow-ups
    status: str = "open"               # open | done
    captured_by: str = "capture-agent"
    meko_id: str | None = None         # id in the Meko datapack, if mirrored

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Memory":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


# --------------------------------------------------------------------------
# Context-layer adapter. Everything above this line is storage-agnostic;
# agents only ever talk to this interface. That is the Meko seam.
# --------------------------------------------------------------------------

class ContextLayer(Protocol):
    name: str
    def add(self, memory: Memory) -> Memory: ...
    def list(self) -> list[Memory]: ...
    def get(self, memory_id: str) -> Memory | None: ...
    def update(self, memory_id: str, **changes) -> Memory | None: ...
    def delete(self, memory_id: str) -> bool: ...
    def replace_all(self, memories: list[Memory]) -> None: ...


class LocalContextLayer:
    """Free local implementation: one JSON file, no account, no network."""

    name = "local-json"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._memories: list[Memory] = []
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._memories = [Memory.from_dict(d) for d in raw]
            except (json.JSONDecodeError, TypeError):
                self._memories = []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([m.to_dict() for m in self._memories], indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)

    def add(self, memory: Memory) -> Memory:
        with self._lock:
            self._memories.append(memory)
            self._save()
        return memory

    def list(self) -> list[Memory]:
        with self._lock:
            return sorted(self._memories, key=lambda m: m.created_at, reverse=True)

    def get(self, memory_id: str) -> Memory | None:
        return next((m for m in self._memories if m.id == memory_id), None)

    def update(self, memory_id: str, **changes) -> Memory | None:
        with self._lock:
            m = self.get(memory_id)
            if m is None:
                return None
            for k, v in changes.items():
                if k in Memory.__dataclass_fields__ and k != "id":
                    setattr(m, k, v)
            self._save()
            return m

    def delete(self, memory_id: str) -> bool:
        with self._lock:
            before = len(self._memories)
            self._memories = [m for m in self._memories if m.id != memory_id]
            if len(self._memories) == before:
                return False
            self._save()
            return True

    def replace_all(self, memories: list[Memory]) -> None:
        with self._lock:
            self._memories = list(memories)
            self._save()


class MekoNotConfigured(RuntimeError):
    pass


class MekoUnavailable(RuntimeError):
    pass


DEFAULT_MEKO_CLIENT = (Path.home() / "workspace" / "custom-connectors"
                       / "custom.meko" / "bin" / "client.py")
# Fixed endpoint for the env transport. Deliberately not configurable
# via environment, so a stray env var can never redirect the API key
# to another host.
MEKO_MCP_ENDPOINT = "https://mcp.mekodata.ai/mcp"
MEKO_PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26"}


def _parse_tool_result(result: dict) -> dict:
    """Normalize an MCP tools/call result into its JSON payload dict.

    Handles structuredContent and text-content JSON; raises
    MekoUnavailable on tool errors so callers can fall back locally.
    """
    if not isinstance(result, dict):
        raise MekoUnavailable("Meko returned a non-object result")
    if result.get("isError"):
        raise MekoUnavailable("Meko tool call reported an error")
    payload = result.get("structuredContent")
    if isinstance(payload, dict):
        if payload.get("error"):
            raise MekoUnavailable(f"Meko error: {payload['error']}")
        return payload
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                parsed = json.loads(block.get("text") or "")
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                if parsed.get("error"):
                    raise MekoUnavailable(f"Meko error: {parsed['error']}")
                return parsed
            if isinstance(parsed, list):
                return {"results": parsed}
    return result


def subprocess_meko_runner(client_path: str | Path):
    """Build a runner that calls the custom.meko helper client.

    Arguments go through a temp JSON file (deleted after the call); no
    secret is ever in argv, env, or files — the helper injects the
    credential from Muse secure storage itself.
    """
    client_path = Path(client_path)

    def run(tool: str, arguments: dict) -> dict:
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                    "w", suffix=".json", delete=False,
                    encoding="utf-8") as fh:
                json.dump(arguments, fh)
                tmp = fh.name
            proc = subprocess.run(
                [sys.executable, str(client_path), "call-tool",
                 "--name", tool, "--arguments-file", tmp],
                capture_output=True, text=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MekoUnavailable(f"Meko helper did not run: {exc}") from exc
        finally:
            if tmp:
                Path(tmp).unlink(missing_ok=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise MekoUnavailable(
                f"Meko helper failed for {tool}: {detail or 'no output'}")
        try:
            return _parse_tool_result(json.loads(proc.stdout))
        except json.JSONDecodeError as exc:
            raise MekoUnavailable(
                f"Meko helper returned invalid JSON for {tool}") from exc

    return run


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Authenticated requests never follow redirects (key safety)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MekoUnavailable(
            "Meko MCP endpoint redirected; refusing to follow it with "
            "an Authorization header. Verify the endpoint.")


def env_meko_runner(endpoint: str = MEKO_MCP_ENDPOINT, opener=None,
                    environ=None):
    """Build a runner that calls Meko MCP directly (demo build).

    The API key is read from MEKO_API_KEY in the environment at call
    time only, sent as a Bearer header to the fixed HTTPS endpoint,
    and never logged, printed, or stored. Each call negotiates the
    MCP protocol (initialize + notifications/initialized), keeps the
    server's session header for that call, then invokes tools/call —
    mirroring the verified custom.meko helper's shape. Redirects are
    disabled. ``opener``/``environ`` are injectable for fake tests.
    """
    if not endpoint.startswith("https://"):
        raise MekoNotConfigured("Meko MCP endpoint must be HTTPS.")

    def run(tool: str, arguments: dict) -> dict:
        env = environ if environ is not None else os.environ
        api_key = (env.get("MEKO_API_KEY") or "").strip()
        if not api_key:
            raise MekoUnavailable(
                "MEKO_API_KEY is not set. Set it in the host's secret "
                "settings (never in code, a repo, or chat), or run "
                "the free local layer. Captures still save locally.")
        client = _EnvMcpClient(endpoint, api_key, opener=opener)
        client.initialize()
        result = client.send("tools/call",
                             {"name": tool, "arguments": arguments})
        return _parse_tool_result(result)

    return run


class _EnvMcpClient:
    """Minimal Streamable-HTTP MCP client, stdlib only, no retries."""

    def __init__(self, endpoint, api_key, opener=None):
        self.endpoint = endpoint
        self._api_key = api_key
        self.opener = opener or urllib.request.build_opener(_NoRedirect())
        self.session = None
        self.protocol = "2025-11-25"
        self.sequence = 0

    def send(self, method, params, *, notification=False):
        self.sequence += 1
        request_id = None if notification else self.sequence
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            body["id"] = request_id
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol,
            "Authorization": f"Bearer {self._api_key}",
            "User-Agent": "evermind-demo/1.0",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.endpoint, data=json.dumps(body).encode(),
            headers=headers, method="POST")
        try:
            with self.opener.open(request, timeout=45) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    if not all(33 <= ord(c) <= 126 for c in session):
                        raise MekoUnavailable(
                            "Meko returned an invalid session header")
                    self.session = session
                if notification:
                    if response.status == 202:
                        return None
                    raise MekoUnavailable(
                        "Meko did not accept the initialization "
                        "notification")
                return self._read_result(response, request_id)
        except urllib.error.HTTPError as exc:
            # Status only — never echo a response body next to a key.
            hint = (" Check MEKO_API_KEY in the host's secret "
                    "settings." if exc.code in (401, 403) else "")
            raise MekoUnavailable(
                f"Meko MCP returned HTTP {exc.code}; the operation "
                f"was not replayed.{hint}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MekoUnavailable(
                "Meko MCP request did not complete; check any write "
                f"before retrying ({type(exc).__name__}).") from None

    @staticmethod
    def _decode(payload, request_id):
        try:
            message = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise MekoUnavailable(
                "Meko returned an invalid JSON-RPC message") from None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise MekoUnavailable(
                "Meko returned an invalid JSON-RPC message")
        if type(message.get("id")) is not int or message["id"] != request_id:
            return None
        if "error" in message:
            raise MekoUnavailable(
                "Meko returned a JSON-RPC error; the operation was "
                "not replayed")
        if not isinstance(message.get("result"), dict):
            raise MekoUnavailable("Meko returned no result object")
        return message["result"]

    @classmethod
    def _read_result(cls, response, request_id):
        content_type = response.headers.get_content_type()
        if content_type == "application/json":
            result = cls._decode(response.read(), request_id)
            if result is None:
                raise MekoUnavailable("Meko returned the wrong request ID")
            return result
        if content_type != "text/event-stream":
            raise MekoUnavailable("Meko returned an unsupported "
                                  "content type")
        data = []
        while True:
            line = response.readline()
            if not line:
                raise MekoUnavailable(
                    "Meko event stream ended before the matching result")
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip(b" "))
            elif not line and data:
                result = cls._decode(b"\n".join(data), request_id)
                data.clear()
                if result is not None:
                    return result

    def initialize(self):
        result = self.send("initialize", {
            "protocolVersion": self.protocol,
            "capabilities": {},
            "clientInfo": {"name": "evermind", "version": "1"},
        })
        protocol = result.get("protocolVersion")
        capabilities = result.get("capabilities")
        if (not isinstance(protocol, str)
                or protocol not in MEKO_PROTOCOLS
                or not isinstance(capabilities, dict)
                or not isinstance(capabilities.get("tools"), dict)):
            raise MekoUnavailable(
                "Meko did not negotiate a supported tool protocol")
        self.protocol = protocol
        self.send("notifications/initialized", {}, notification=True)


class MekoContextLayer:
    """Meko-backed shared context, with the local store as working cache.

    Capture, search, edit and forget go through Meko (memory_add /
    memory_search / memory_update / memory_delete_by_id on the
    Evermind datapack); timeline/today/dashboard read the local
    cache so merely opening the app never burns free-tier quota (the
    free allowances are one-time and do not reset). If Meko is
    unreachable, captures still save locally and `last_warning` says
    why — the demo never breaks and never silently pretends.

    Edit/forget (Slice 3) apply locally first, then mirror to Meko
    via memory_update / memory_delete_by_id when the record carries
    a meko_id. Records without one (seed/demo, pre-Slice-3 captures,
    outage saves) stay local-only and `last_warning` says so plainly.
    memory_update replaces text only, so kind/tags/due/status edits
    remain local metadata.

    Transports: ``helper`` (local default) lets the custom.meko
    helper inject the key from Muse secure storage — this code
    never sees it. ``env`` (Slice 4 demo build) calls the MCP
    endpoint directly with MEKO_API_KEY read from the environment
    at call time only; a missing key warns and falls back locally.
    """

    name = "meko"

    def __init__(self, data_path: str | Path | None = None,
                 datapack_id: str | None = None,
                 runner=None, client_path: str | Path | None = None,
                 conversation_cache: str | Path | None = None,
                 transport: str | None = None):
        self.transport = (transport
                          or os.environ.get("EVERMIND_MEKO_TRANSPORT")
                          or "helper").lower()
        if self.transport not in ("helper", "env"):
            raise MekoNotConfigured(
                "EVERMIND_MEKO_TRANSPORT must be 'helper' (local, "
                "Muse secure storage) or 'env' (demo build, "
                f"MEKO_API_KEY from the environment); got "
                f"{self.transport!r}.")
        self.datapack_id = self._resolve_datapack_id(
            datapack_id, data_path)
        self.local = LocalContextLayer(data_path) if data_path else None
        if runner is not None:
            self._run = runner
        elif self.transport == "env":
            # Key is read at call time, so a missing secret boots the
            # app and warns on capture instead of crashing the demo.
            self._run = env_meko_runner()
        else:
            client = Path(client_path
                          or os.environ.get("MEKO_CLIENT_PATH")
                          or DEFAULT_MEKO_CLIENT)
            if not client.exists():
                raise MekoNotConfigured(
                    "Meko layer selected but the custom.meko helper "
                    f"client was not found at {client}. Set "
                    "MEKO_CLIENT_PATH, use "
                    "EVERMIND_MEKO_TRANSPORT=env with MEKO_API_KEY, "
                    "or run the free local layer.")
            self._run = subprocess_meko_runner(client)
        if conversation_cache is not None:
            self._conversation_cache = Path(conversation_cache)
        elif data_path is not None:
            self._conversation_cache = (Path(data_path).parent
                                        / "meko_conversation.json")
        else:
            self._conversation_cache = None
        self._conversation_id: str | None = None
        self.last_warning: str | None = None
        self.last_meko_memory_id: str | None = None

    def _resolve_datapack_id(self, explicit, data_path) -> str:
        """Datapack id from explicit arg / env / local-only config.

        No id is hard-coded (Slice 4 scrub), so a public repo never
        publishes one. The env transport requires MEKO_DATAPACK_ID;
        the helper transport may also read git-ignored local files
        next to the data store: meko_config.json, then the cached
        conversation file written by earlier slices.
        """
        candidate = explicit or os.environ.get("MEKO_DATAPACK_ID")
        if candidate:
            return candidate
        if self.transport == "helper" and data_path is not None:
            base = Path(data_path).parent
            for name in ("meko_config.json", "meko_conversation.json"):
                try:
                    cached = json.loads(
                        (base / name).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(cached, dict) and cached.get("datapack_id"):
                    return cached["datapack_id"]
        raise MekoNotConfigured(
            "Meko layer selected but no datapack id is configured. "
            "Set MEKO_DATAPACK_ID in the environment (host secret/"
            "variable settings for a deploy; never commit it), or "
            "for local helper use put {\"datapack_id\": \"...\"} in "
            "the git-ignored data/meko_config.json. Or run the free "
            "local layer.")
    # -- conversation handling: create once, cache locally (git-ignored)
    def conversation_id(self) -> str:
        if self._conversation_id:
            return self._conversation_id
        if self._conversation_cache and self._conversation_cache.exists():
            try:
                cached = json.loads(
                    self._conversation_cache.read_text(encoding="utf-8"))
                if cached.get("conversation_id"):
                    self._conversation_id = cached["conversation_id"]
                    return self._conversation_id
            except (json.JSONDecodeError, OSError):
                pass
        result = self._run("conversation_create", {
            "agent_id": "evermind",
            "title": "Evermind shared memory",
            "datapack_id": self.datapack_id,
        })
        cid = (result.get("id") or result.get("conversation_id")
               or (result.get("conversation") or {}).get("id"))
        if not cid:
            raise MekoUnavailable(
                "conversation_create returned no conversation id")
        self._conversation_id = cid
        if self._conversation_cache:
            try:
                self._conversation_cache.parent.mkdir(parents=True,
                                                      exist_ok=True)
                self._conversation_cache.write_text(json.dumps(
                    {"conversation_id": cid,
                     "datapack_id": self.datapack_id}, indent=2),
                    encoding="utf-8")
            except OSError:
                pass  # cache is an optimization, never a failure mode
        return cid

    # -- writes: local first (never lose a capture), then mirror to Meko
    def add(self, memory: Memory) -> Memory:
        if self.local is not None:
            self.local.add(memory)
        try:
            result = self._run("memory_add", {
                "text": memory.text,
                "conversation_id": self.conversation_id(),
                "agent_id": "evermind",
                "datapack_id": self.datapack_id,
                "metadata": json.dumps({
                    "evermind_id": memory.id, "kind": memory.kind,
                    "tags": memory.tags, "due_at": memory.due_at,
                    "status": memory.status,
                    "captured_by": memory.captured_by,
                    "created_at": memory.created_at}),
            })
            self.last_meko_memory_id = (
                result.get("id") or result.get("memory_id")
                or ((result.get("results") or [{}])[0].get("id")
                    if result.get("results") else None))
            if self.last_meko_memory_id:
                memory.meko_id = self.last_meko_memory_id
                if self.local is not None:
                    self.local.update(memory.id,
                                      meko_id=memory.meko_id)
            self.last_warning = None
        except MekoUnavailable as exc:
            self.last_warning = (f"Saved locally only; Meko mirror "
                                 f"failed: {exc}")
            print(f"[evermind] WARNING: {self.last_warning}")
            if self.local is None:
                raise
        return memory

    # -- reads: search is the metered Meko call; list() stays local
    def search(self, query: str, limit: int = 10) -> list[dict]:
        """One metered memory_search against the Evermind datapack."""
        result = self._run("memory_search", {
            "query": query,
            "conversation_id": self.conversation_id(),
            "agent_id": "evermind",
            "datapack_id": self.datapack_id,
            "limit": limit,
        })
        rows = result.get("results") or result.get("memories") or []
        hits = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            meta = row.get("metadata") or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except json.JSONDecodeError:
                    meta = {}
            hits.append({
                "id": row.get("id") or row.get("memory_id"),
                "text": (row.get("memory") or row.get("text")
                         or row.get("content") or ""),
                "score": row.get("score"),
                "metadata": meta,
            })
        return hits

    def list(self) -> list[Memory]:
        return self.local.list() if self.local is not None else []

    def get(self, memory_id: str) -> Memory | None:
        return self.local.get(memory_id) if self.local is not None else None

    def _warn(self, message: str) -> None:
        self.last_warning = message
        print(f"[evermind] WARNING: {message}")

    def update(self, memory_id: str, **changes) -> Memory | None:
        """Edit locally first (never lose the edit), then mirror text.

        memory_update overwrites text only; kind/tags/due/status stay
        local metadata. No meko_id means local-only, said out loud.
        """
        if self.local is None:
            return None
        updated = self.local.update(memory_id, **changes)
        if updated is None:
            return None
        if not updated.meko_id:
            self._warn("Edited locally only; this memory has no Meko "
                       "id (seed/demo or pre-sync capture), so nothing "
                       "was updated in the datapack.")
            return updated
        try:
            self._run("memory_update", {
                "memory_id": updated.meko_id,
                "text": updated.text,
                "conversation_id": self.conversation_id(),
                "agent_id": "evermind",
                "datapack_id": self.datapack_id,
            })
            self.last_warning = None
        except MekoUnavailable as exc:
            self._warn(f"Edited locally only; Meko update failed: {exc}")
        return updated

    def delete(self, memory_id: str) -> bool:
        """Forget locally first (never resurrect), then delete in Meko.

        The meko_id is read before the local record goes. A Meko
        failure keeps the local forget and warns that the datapack
        copy may still exist — it never silently pretends otherwise.
        """
        if self.local is None:
            return False
        existing = self.local.get(memory_id)
        if existing is None:
            return False
        meko_id = existing.meko_id
        if not self.local.delete(memory_id):
            return False
        if not meko_id:
            self._warn("Forgotten locally only; this memory had no "
                       "Meko id, so nothing was deleted in the "
                       "datapack.")
            return True
        try:
            self._run("memory_delete_by_id", {
                "memory_id": meko_id,
                "conversation_id": self.conversation_id(),
                "agent_id": "evermind",
                "datapack_id": self.datapack_id,
            })
            self.last_warning = None
        except MekoUnavailable as exc:
            self._warn("Forgotten locally; Meko delete failed, so the "
                       f"datapack copy may still exist: {exc}")
        return True

    def replace_all(self, memories: list[Memory]) -> None:
        # Local demo reset only. Never bulk-uploads seed data to Meko:
        # free memory adds are a one-time allowance.
        if self.local is not None:
            self.local.replace_all(memories)


def make_context_layer(data_path: str | Path) -> ContextLayer:
    choice = os.environ.get("EVERMIND_CONTEXT_LAYER", "local").lower()
    if choice == "meko":
        return MekoContextLayer(data_path=data_path)
    return LocalContextLayer(data_path)


# --------------------------------------------------------------------------
# Capture agent: messy input in, structured memory out.
# --------------------------------------------------------------------------

URL_RE = re.compile(r"https?://\S+")


def infer_kind(text: str) -> str:
    low = text.lower()
    if URL_RE.search(text) and len(text.split()) <= 12:
        return "link"
    if any(w in low for w in ("decided", "decision:", "we chose", "going with",
                              "final call", "decide whether", "open decision")):
        return "decision"
    if re.search(r"\b(met|talked to|spoke with|introduced to)\b", low) or \
            re.search(r"\b(knows|expert in|does)\b.*\b(editing|design|marketing|code)\b", low):
        return "person"
    if re.search(r"^(todo|task|remind me|need to|must|call|email|send|buy|book|pay|finish|submit)\b", low) \
            or "due " in low or "by tomorrow" in low:
        return "task"
    if any(w in low for w in ("idea:", "what if", "idea -")):
        return "idea"
    return "note"


def auto_tag(text: str) -> list[str]:
    low = text.lower()
    tags = [tag for tag, words in TAG_KEYWORDS.items()
            if any(w in low for w in words)]
    tags += [t.lower() for t in re.findall(r"#(\w+)", text)]
    return sorted(set(tags))


def infer_due(text: str, today: datetime | None = None) -> str | None:
    today = today or datetime.now(timezone.utc)
    low = text.lower()
    m = re.search(r"\b(20\d\d-\d\d-\d\d)\b", text)
    if m:
        return m.group(1)
    if "tomorrow" in low:
        return (today + timedelta(days=1)).date().isoformat()
    if "today" in low or "tonight" in low:
        return today.date().isoformat()
    m = re.search(r"in (\d+) days", low)
    if m:
        return (today + timedelta(days=int(m.group(1)))).date().isoformat()
    return None


class CaptureAgent:
    name = "capture-agent"

    def __init__(self, layer: ContextLayer):
        self.layer = layer

    def capture(self, text: str, kind: str | None = None,
                due_at: str | None = None) -> Memory:
        text = text.strip()
        if not text:
            raise ValueError("Nothing to capture — the box was empty.")
        chosen = kind if kind in KINDS else infer_kind(text)
        memory = Memory(text=text, kind=chosen, tags=auto_tag(text),
                        due_at=due_at or infer_due(text),
                        captured_by=self.name)
        return self.layer.add(memory)


# --------------------------------------------------------------------------
# Retrieval: TF-IDF-style scoring with intent boosts and an explanation.
# This is what makes the token dashboard honest — only these memories
# enter the retrieval prompt.
# --------------------------------------------------------------------------

def retrieve(question: str, memories: list[Memory], k: int = 4) -> list[dict]:
    q_terms = tokenize(question)
    if not q_terms or not memories:
        return []
    docs = {m.id: Counter(tokenize(m.text + " " + " ".join(m.tags)))
            for m in memories}
    n = len(memories)
    df = Counter()
    for counts in docs.values():
        df.update(counts.keys())
    idf = {t: math.log((n + 1) / (df.get(t, 0) + 1)) + 1.0 for t in q_terms}

    low_q = question.lower()
    intent_kind = None
    if low_q.startswith(("who", "whom")) or "who " in low_q:
        intent_kind = "person"
    elif any(w in low_q for w in ("decide", "decided", "decision", "chose", "choose")):
        intent_kind = "decision"
    elif any(w in low_q for w in ("due", "task", "todo", "need to do")):
        intent_kind = "task"

    scored = []
    for m in memories:
        counts = docs[m.id]
        matched = [t for t in q_terms if counts.get(t)]
        if not matched:
            continue
        score = sum((1 + math.log(counts[t])) * idf[t] for t in matched)
        score *= 0.6 + 0.4 * (len(matched) / len(q_terms))   # coverage
        if intent_kind and m.kind == intent_kind:
            score *= 1.6
        if any(t in m.tags for t in q_terms):
            score *= 1.25
        scored.append({"memory": m, "score": round(score, 3),
                       "matched_terms": matched})
    scored.sort(key=lambda r: r["score"], reverse=True)
    if scored:
        # Drop weak tail hits: sending near-irrelevant memories would
        # waste the very tokens this project exists to save.
        cutoff = 0.35 * scored[0]["score"]
        return [r for r in scored if r["score"] >= cutoff][:k]
    if intent_kind:
        # "What tasks are due soon?" shares no words with the tasks
        # themselves — answer from the kind the question is about.
        pool = [m for m in memories
                if m.kind == intent_kind and m.status == "open"]
        pool.sort(key=lambda m: (m.due_at or "9999-99-99", m.created_at))
        return [{"memory": m, "score": 0.0,
                 "matched_terms": [f"kind:{intent_kind}"]}
                for m in pool[:k]]
    return []


def format_memory(m: Memory) -> str:
    bits = [f"[{m.kind}] {m.created_at[:10]}"]
    if m.due_at:
        bits.append(f"due {m.due_at}")
    if m.tags:
        bits.append("tags: " + ", ".join(m.tags))
    return f"({' · '.join(bits)}) {m.text}"


PROMPT_HEADER = ("You are Evermind. Answer only from the memories below. "
                 "Cite each fact with its memory number. If the memories "
                 "do not answer the question, say so.\n\nMemories:\n")


def build_prompt(question: str, memories: list[Memory]) -> str:
    body = "\n".join(f"{i}. {format_memory(m)}"
                     for i, m in enumerate(memories, 1)) or "(none)"
    return f"{PROMPT_HEADER}{body}\n\nQuestion: {question}\nAnswer:"


# --------------------------------------------------------------------------
# Planner agent: grounded, extractive answers with source cards.
# No LLM call in Slice 1 (free-only) — the answer is composed from the
# retrieved memories themselves, so every sentence is traceable.
# --------------------------------------------------------------------------

class PlannerAgent:
    name = "planner-agent"

    def __init__(self, layer: ContextLayer):
        self.layer = layer

    def ask(self, question: str, k: int = 4) -> dict:
        memories = self.layer.list()
        start = time.perf_counter()
        hits = retrieve(question, memories, k=k)
        retrieval_ms = (time.perf_counter() - start) * 1000

        start = time.perf_counter()
        baseline_prompt = build_prompt(question, memories)
        baseline_ms = (time.perf_counter() - start) * 1000

        retrieved = [h["memory"] for h in hits]
        retrieval_prompt = build_prompt(question, retrieved)

        if hits:
            lines = [f"{h['memory'].text} [{i}]"
                     for i, h in enumerate(hits, 1)]
            answer = "From your memories — " + " ".join(lines)
        else:
            answer = ("I don't have a memory that answers that yet. "
                      "Capture it and I'll remember it next time.")

        baseline_tokens = estimate_tokens(baseline_prompt)
        retrieval_tokens = estimate_tokens(retrieval_prompt)
        saved = (round(100 * (1 - retrieval_tokens / baseline_tokens), 1)
                 if baseline_tokens else 0.0)
        return {
            "question": question,
            "answer": answer,
            "sources": [{**h["memory"].to_dict(), "score": h["score"],
                         "matched_terms": h["matched_terms"]} for h in hits],
            "metrics": {
                "memories_total": len(memories),
                "memories_retrieved": len(retrieved),
                "baseline_tokens": baseline_tokens,
                "retrieval_tokens": retrieval_tokens,
                "tokens_saved": baseline_tokens - retrieval_tokens,
                "percent_saved": saved,
                "retrieval_ms": round(retrieval_ms, 2),
                "baseline_assembly_ms": round(baseline_ms, 2),
                # Extractive answer: every sentence cites a memory by
                # construction. Stated, not dressed up as a quality score.
                "grounded_sentences": len(hits),
                "answer_sentences": len(hits) if hits else 0,
            },
        }


BENCHMARK_QUESTIONS = [
    "What did I decide about the launch price?",
    "Who do I know who does video editing?",
    "What tasks are due soon?",
    "What was the idea about the garden streak?",
    "When is my dentist appointment?",
    "What did Maya say about the launch video?",
]


def token_dashboard(planner: PlannerAgent,
                    questions: list[str] | None = None) -> dict:
    """Baseline vs retrieval, computed live from the actual store."""
    rows = []
    for q in (questions or BENCHMARK_QUESTIONS):
        result = planner.ask(q)
        rows.append({"question": q, **result["metrics"],
                     "top_source": (result["sources"][0]["text"]
                                    if result["sources"] else None)})
    total_base = sum(r["baseline_tokens"] for r in rows)
    total_retr = sum(r["retrieval_tokens"] for r in rows)
    return {
        "rows": rows,
        "totals": {
            "baseline_tokens": total_base,
            "retrieval_tokens": total_retr,
            "tokens_saved": total_base - total_retr,
            "percent_saved": (round(100 * (1 - total_retr / total_base), 1)
                              if total_base else 0.0),
            "questions": len(rows),
        },
        "method": ("Same question, same prompt template. Baseline stuffs "
                   "every memory in; Evermind sends only retrieved ones. "
                   "Tokens estimated by one deterministic counter applied "
                   "to both prompt strings, computed live from the store."),
    }


# --------------------------------------------------------------------------
# Follow-up agent: resurfaces what matters today from the same memory.
# --------------------------------------------------------------------------

class FollowUpAgent:
    name = "follow-up-agent"

    def __init__(self, layer: ContextLayer):
        self.layer = layer

    def today(self, on: datetime | None = None) -> dict:
        today = (on or datetime.now(timezone.utc)).date()
        horizon = today + timedelta(days=3)
        memories = self.layer.list()
        due, decisions, follow_ups = [], [], []
        for m in memories:
            if m.status != "open":
                continue
            due_date = None
            if m.due_at:
                try:
                    due_date = datetime.fromisoformat(m.due_at).date()
                except ValueError:
                    due_date = None
            if m.kind == "task" and due_date and due_date <= horizon:
                due.append({**m.to_dict(),
                            "overdue": due_date < today,
                            "due_in_days": (due_date - today).days})
            elif m.kind == "decision":
                decisions.append(m.to_dict())
            elif "follow-up" in m.tags or (m.kind == "person" and due_date
                                           and due_date <= horizon):
                follow_ups.append(m.to_dict())
        due.sort(key=lambda d: d["due_at"])
        return {"date": today.isoformat(), "due_tasks": due,
                "open_decisions": decisions, "follow_ups": follow_ups}


class Evermind:
    """The three agents, one shared context layer, one activity trail."""

    def __init__(self, layer: ContextLayer):
        self.layer = layer
        self.capture_agent = CaptureAgent(layer)
        self.planner = PlannerAgent(layer)
        self.follow_up = FollowUpAgent(layer)
        self.activity: list[dict] = []

    def _log(self, agent: str, event: str) -> None:
        self.activity.append({"at": now_iso(), "agent": agent, "event": event})
        self.activity = self.activity[-30:]

    def capture(self, text, kind=None, due_at=None) -> Memory:
        m = self.capture_agent.capture(text, kind=kind, due_at=due_at)
        self._log("capture-agent",
                  f"Saved a {m.kind} memory — now shared with Planner "
                  f"and Follow-up.")
        return m

    def ask(self, question: str, k: int = 4) -> dict:
        result = self.planner.ask(question, k=k)
        self._log("planner-agent",
                  f"Answered from {result['metrics']['memories_retrieved']} "
                  f"of {result['metrics']['memories_total']} memories "
                  f"({result['metrics']['percent_saved']}% fewer tokens "
                  f"than stuffing them all in).")
        return result

    def today(self) -> dict:
        view = self.follow_up.today()
        self._log("follow-up-agent",
                  f"Resurfaced {len(view['due_tasks'])} due tasks, "
                  f"{len(view['open_decisions'])} open decisions, "
                  f"{len(view['follow_ups'])} follow-ups.")
        return view

    def forget(self, memory_id: str) -> bool:
        ok = self.layer.delete(memory_id)
        if ok:
            self._log("capture-agent", "Forgot a memory at your request — "
                                       "gone for every agent.")
        return ok
