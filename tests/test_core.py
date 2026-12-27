"""Evermind core tests — run: python3 -m unittest discover -s tests -v"""
import io
import json
import os
import sys
import urllib.error
from contextlib import redirect_stdout
from email.message import Message
from unittest import mock
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evermind_core import (  # noqa: E402
    Evermind, LocalContextLayer, MekoContextLayer, MekoNotConfigured,
    MekoUnavailable, Memory, _NoRedirect, auto_tag, build_prompt,
    env_meko_runner, estimate_tokens, infer_due, infer_kind,
    make_context_layer, retrieve, token_dashboard,
)
from seed_data import seed_memories  # noqa: E402


def fresh_app(tmp):
    layer = LocalContextLayer(Path(tmp) / "memories.json")
    layer.replace_all(seed_memories())
    return Evermind(layer)


class CaptureTests(unittest.TestCase):
    def test_kind_inference(self):
        self.assertEqual(infer_kind("Decided: price is $19 for founders"), "decision")
        self.assertEqual(infer_kind("Met Maya who does video editing"), "person")
        self.assertEqual(infer_kind("Send the footage by tomorrow"), "task")
        self.assertEqual(infer_kind("Idea: what if the garden sleeps"), "idea")
        self.assertEqual(infer_kind("Great teardown https://example.com/x"), "link")
        self.assertEqual(infer_kind("Random thought about Tuesday"), "note")

    def test_auto_tag_and_due(self):
        tags = auto_tag("Follow up with Maya about the launch video #demo")
        self.assertIn("video", tags)
        self.assertIn("launch", tags)
        self.assertIn("follow-up", tags)
        self.assertIn("demo", tags)
        self.assertIsNotNone(infer_due("do it tomorrow"))
        self.assertEqual(infer_due("due 2027-01-17 please"), "2027-01-17")
        self.assertIsNone(infer_due("someday maybe"))

    def test_capture_persists_and_rejects_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            before = len(app.layer.list())
            m = app.capture("Met Sam who does motion design, follow up tomorrow")
            self.assertEqual(m.kind, "person")
            self.assertIsNotNone(m.due_at)
            self.assertEqual(len(app.layer.list()), before + 1)
            # A brand-new layer over the same file sees it: real persistence.
            reloaded = LocalContextLayer(Path(tmp) / "memories.json")
            self.assertIsNotNone(reloaded.get(m.id))
            with self.assertRaises(ValueError):
                app.capture("   ")


class RetrievalTests(unittest.TestCase):
    def test_relevant_memory_ranks_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            hits = retrieve("Who do I know who does video editing?",
                            app.layer.list())
            self.assertTrue(hits)
            self.assertIn("Maya", hits[0]["memory"].text)
            self.assertEqual(hits[0]["memory"].kind, "person")

    def test_decision_question_finds_price_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            result = app.ask("What did I decide about the launch price?")
            self.assertTrue(result["sources"])
            self.assertIn("$19", result["sources"][0]["text"])
            self.assertIn("[1]", result["answer"])

    def test_unknown_question_is_honest(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            result = app.ask("What is my passport number?")
            self.assertEqual(result["sources"], [])
            self.assertIn("don't have a memory", result["answer"])


class TokenTests(unittest.TestCase):
    def test_estimator_is_deterministic_and_monotonic(self):
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("hello world"),
                         estimate_tokens("hello world"))
        self.assertGreater(estimate_tokens("hello brave new world"),
                           estimate_tokens("hello world"))

    def test_dashboard_savings_computed_from_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            dash = token_dashboard(app.planner)
            self.assertGreater(dash["totals"]["baseline_tokens"],
                               dash["totals"]["retrieval_tokens"])
            self.assertGreater(dash["totals"]["percent_saved"], 50)
            # Adding memories must grow the baseline — proof it is measured
            # from the live store, not a hard-coded claim.
            base_before = dash["totals"]["baseline_tokens"]
            for i in range(10):
                app.capture(f"Extra unrelated note number {i} about "
                            f"weather patterns and train schedules")
            dash_after = token_dashboard(app.planner)
            self.assertGreater(dash_after["totals"]["baseline_tokens"],
                               base_before)

    def test_prompt_contains_only_given_memories(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            one = app.layer.list()[:1]
            prompt = build_prompt("anything?", one)
            self.assertIn(one[0].text, prompt)
            self.assertLess(estimate_tokens(prompt),
                            estimate_tokens(build_prompt("anything?",
                                                         app.layer.list())))


class ForgetEditTodayTests(unittest.TestCase):
    def test_forget_removes_for_every_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            target = next(m for m in app.layer.list() if "Maya" in m.text
                          and m.kind == "person")
            self.assertTrue(app.forget(target.id))
            self.assertIsNone(app.layer.get(target.id))
            self.assertFalse(app.forget(target.id))  # already gone
            hits = retrieve("video editing Maya", app.layer.list())
            self.assertNotIn(target.id, [h["memory"].id for h in hits])

    def test_edit_updates_shared_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            m = app.capture("Launch price might be $25")
            updated = app.layer.update(m.id, text="Launch price is $19")
            self.assertEqual(updated.text, "Launch price is $19")
            result = app.ask("What is the launch price?")
            self.assertIn("$19", result["answer"])

    def test_today_resurfaces_due_decisions_followups(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = fresh_app(tmp)
            view = app.today()
            self.assertTrue(view["due_tasks"])
            self.assertTrue(view["open_decisions"])
            self.assertTrue(all(d["kind"] == "decision"
                                for d in view["open_decisions"]))
            # Marking a due task done removes it from Today.
            first = view["due_tasks"][0]
            app.layer.update(first["id"], status="done")
            ids = [d["id"] for d in app.today()["due_tasks"]]
            self.assertNotIn(first["id"], ids)


class FakeMekoRunner:
    """Records tool calls; never touches the network or Meko quota."""

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def __call__(self, tool, arguments):
        self.calls.append((tool, arguments))
        if tool == self.fail_on:
            raise MekoUnavailable("fake outage")
        if tool == "conversation_create":
            return {"id": "conv-test-1"}
        if tool == "memory_add":
            return {"id": "meko-mem-1"}
        if tool == "memory_update":
            return {"id": arguments["memory_id"], "updated": True}
        if tool == "memory_delete_by_id":
            return {"id": arguments["memory_id"], "deleted": True}
        if tool == "memory_get_by_id":
            return {"id": arguments["memory_id"], "memory": "stored text"}
        if tool == "memory_search":
            return {"results": [{
                "id": "meko-mem-1",
                "memory": "Evermind test memory about the launch price",
                "score": 0.91,
                "metadata": {"kind": "decision"}}]}
        raise AssertionError(f"unexpected tool {tool}")


class MekoAdapterTests(unittest.TestCase):
    def test_missing_helper_client_is_explicit_not_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MekoNotConfigured):
                MekoContextLayer(data_path=Path(tmp) / "memories.json",
                                 client_path=Path(tmp) / "nope.py")

    def test_capture_mirrors_to_meko_and_caches_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = MekoContextLayer(
                data_path=Path(tmp) / "memories.json", runner=runner,
                datapack_id="dp-test")
            m = layer.add(Memory(text="Decided: launch price is $19",
                                 kind="decision", tags=["launch"]))
            self.assertEqual(layer.last_meko_memory_id, "meko-mem-1")
            self.assertIsNone(layer.last_warning)
            self.assertEqual([c[0] for c in runner.calls],
                             ["conversation_create", "memory_add"])
            add_args = runner.calls[1][1]
            self.assertEqual(add_args["datapack_id"], "dp-test")
            self.assertEqual(add_args["conversation_id"], "conv-test-1")
            self.assertIn(m.id, add_args["metadata"])
            # Local cache holds it too, and the conversation id is cached
            # so a fresh layer does not create a second conversation.
            self.assertIsNotNone(layer.get(m.id))
            self.assertEqual(m.meko_id, "meko-mem-1")
            reloaded = LocalContextLayer(Path(tmp) / "memories.json")
            self.assertEqual(reloaded.get(m.id).meko_id, "meko-mem-1")
            runner2 = FakeMekoRunner()
            layer2 = MekoContextLayer(
                data_path=Path(tmp) / "memories.json", runner=runner2,
                datapack_id="dp-test")
            layer2.add(Memory(text="Another note"))
            self.assertEqual([c[0] for c in runner2.calls], ["memory_add"])

    def test_search_parses_meko_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = MekoContextLayer(
                data_path=Path(tmp) / "memories.json", runner=runner,
                datapack_id="dp-test")
            hits = layer.search("launch price decision")
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["id"], "meko-mem-1")
            self.assertIn("launch price", hits[0]["text"])
            search_args = runner.calls[-1][1]
            self.assertEqual(search_args["datapack_id"], "dp-test")

    def test_meko_outage_falls_back_to_local_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner(fail_on="memory_add")
            layer = MekoContextLayer(
                data_path=Path(tmp) / "memories.json", runner=runner,
                datapack_id="dp-test")
            m = layer.add(Memory(text="Saved during an outage"))
            self.assertIsNotNone(layer.get(m.id))  # capture never lost
            self.assertIsNone(m.meko_id)
            self.assertIn("Saved locally only", layer.last_warning)


    def _meko_layer(self, tmp, runner):
        return MekoContextLayer(
            data_path=Path(tmp) / "memories.json", runner=runner,
            datapack_id="dp-test")

    def test_edit_mirrors_text_to_meko(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = self._meko_layer(tmp, runner)
            m = layer.add(Memory(text="Launch price might be $25"))
            runner.calls.clear()
            updated = layer.update(m.id, text="Launch price is $19")
            self.assertEqual(updated.text, "Launch price is $19")
            self.assertIsNone(layer.last_warning)
            self.assertEqual([c[0] for c in runner.calls],
                             ["memory_update"])
            args = runner.calls[0][1]
            self.assertEqual(args["memory_id"], "meko-mem-1")
            self.assertEqual(args["text"], "Launch price is $19")
            self.assertEqual(args["datapack_id"], "dp-test")
            self.assertEqual(args["agent_id"], "evermind")

    def test_forget_deletes_in_meko_and_locally(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = self._meko_layer(tmp, runner)
            m = layer.add(Memory(text="Forget me everywhere"))
            runner.calls.clear()
            self.assertTrue(layer.delete(m.id))
            self.assertIsNone(layer.get(m.id))
            self.assertIsNone(layer.last_warning)
            self.assertEqual([c[0] for c in runner.calls],
                             ["memory_delete_by_id"])
            self.assertEqual(runner.calls[0][1]["memory_id"],
                             "meko-mem-1")
            self.assertFalse(layer.delete(m.id))  # already gone

    def test_edit_forget_without_meko_id_stay_local_and_say_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = self._meko_layer(tmp, runner)
            layer.replace_all(seed_memories())  # seed: no meko ids
            target = layer.list()[0]
            updated = layer.update(target.id, text="Edited seed memory")
            self.assertEqual(updated.text, "Edited seed memory")
            self.assertIn("no Meko id", layer.last_warning)
            self.assertTrue(layer.delete(target.id))
            self.assertIsNone(layer.get(target.id))
            self.assertIn("no Meko id", layer.last_warning)
            self.assertEqual(runner.calls, [])  # zero quota burned

    def test_meko_outage_on_edit_forget_keeps_local_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = self._meko_layer(tmp, runner)
            m = layer.add(Memory(text="Original text"))
            runner.fail_on = "memory_update"
            updated = layer.update(m.id, text="Edited during outage")
            self.assertEqual(updated.text, "Edited during outage")
            self.assertIn("Edited locally only", layer.last_warning)
            runner.fail_on = "memory_delete_by_id"
            self.assertTrue(layer.delete(m.id))
            self.assertIsNone(layer.get(m.id))  # never resurrects
            self.assertIn("may still exist", layer.last_warning)

    def test_replace_all_never_bulk_uploads_to_meko(self):
        with tempfile.TemporaryDirectory() as tmp:
            runner = FakeMekoRunner()
            layer = MekoContextLayer(
                data_path=Path(tmp) / "memories.json", runner=runner,
                datapack_id="dp-test")
            layer.replace_all(seed_memories())
            self.assertEqual(runner.calls, [])  # zero quota burned
            self.assertEqual(len(layer.list()), len(seed_memories()))


FAKE_KEY = "fake-test-key-not-a-real-secret"


class FakeHttpResponse:
    def __init__(self, payload, status=200, content_type="application/json",
                 session=None):
        self._body = payload if isinstance(payload, bytes) else \
            json.dumps(payload).encode()
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = content_type
        if session:
            self.headers["Mcp-Session-Id"] = session
        self._lines = io.BytesIO(self._body)

    def read(self):
        return self._body

    def readline(self):
        return self._lines.readline()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Scripted MCP server; records requests, never touches network."""

    def __init__(self, tool_result=None, sse=False, http_error=None):
        self.requests = []
        self.sse = sse
        self.http_error = http_error
        self.tool_result = tool_result or {
            "content": [{"type": "text",
                         "text": json.dumps({"id": "meko-env-1"})}]}

    def open(self, request, timeout=None):
        body = json.loads(request.data.decode())
        self.requests.append((request, body))
        if self.http_error:
            raise urllib.error.HTTPError(
                request.full_url, self.http_error, "nope", None, None)
        method = body["method"]
        if method == "initialize":
            return FakeHttpResponse(
                {"jsonrpc": "2.0", "id": body["id"], "result": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}}}},
                session="sess-test-1")
        if method == "notifications/initialized":
            return FakeHttpResponse(b"", status=202)
        if method == "tools/call":
            payload = {"jsonrpc": "2.0", "id": body["id"],
                       "result": self.tool_result}
            if self.sse:
                raw = (b"event: message\n"
                       b"data: " + json.dumps(payload).encode() + b"\n\n")
                return FakeHttpResponse(
                    raw, content_type="text/event-stream")
            return FakeHttpResponse(payload)
        raise AssertionError(f"unexpected method {method}")


class EnvTransportTests(unittest.TestCase):
    def test_env_runner_handshake_auth_session_and_result(self):
        opener = FakeOpener()
        out = io.StringIO()
        with redirect_stdout(out):
            run = env_meko_runner(opener=opener,
                                  environ={"MEKO_API_KEY": FAKE_KEY})
            result = run("memory_add", {"text": "hello"})
        self.assertEqual(result, {"id": "meko-env-1"})
        methods = [b["method"] for _, b in opener.requests]
        self.assertEqual(methods, ["initialize",
                                   "notifications/initialized",
                                   "tools/call"])
        for request, _ in opener.requests:
            self.assertEqual(request.headers["Authorization"],
                             f"Bearer {FAKE_KEY}")
            self.assertEqual(request.full_url,
                             "https://mcp.mekodata.ai/mcp")
        # Session + negotiated protocol ride on calls after initialize.
        call_req = opener.requests[2][0]
        self.assertEqual(call_req.headers["Mcp-session-id"],
                         "sess-test-1")
        self.assertEqual(call_req.headers["Mcp-protocol-version"],
                         "2025-06-18")
        self.assertNotIn(FAKE_KEY, out.getvalue())  # never logged

    def test_env_runner_parses_sse_tool_result(self):
        opener = FakeOpener(sse=True)
        run = env_meko_runner(opener=opener,
                              environ={"MEKO_API_KEY": FAKE_KEY})
        self.assertEqual(run("memory_search", {"query": "x"}),
                         {"id": "meko-env-1"})

    def test_missing_key_is_clear_and_never_calls_network(self):
        opener = FakeOpener()
        run = env_meko_runner(opener=opener, environ={})
        with self.assertRaises(MekoUnavailable) as ctx:
            run("memory_add", {"text": "hello"})
        self.assertIn("MEKO_API_KEY is not set", str(ctx.exception))
        self.assertEqual(opener.requests, [])

    def test_missing_key_layer_falls_back_locally_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ,
                                 {"MEKO_DATAPACK_ID": "dp-test"},
                                 clear=False):
                os.environ.pop("MEKO_API_KEY", None)
                layer = MekoContextLayer(
                    data_path=Path(tmp) / "memories.json",
                    transport="env")
            m = layer.add(Memory(text="Captured with no key set"))
            self.assertIsNotNone(layer.get(m.id))  # never lost
            self.assertIn("MEKO_API_KEY is not set", layer.last_warning)

    def test_http_error_never_leaks_key(self):
        opener = FakeOpener(http_error=401)
        run = env_meko_runner(opener=opener,
                              environ={"MEKO_API_KEY": FAKE_KEY})
        with self.assertRaises(MekoUnavailable) as ctx:
            run("memory_add", {"text": "hello"})
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertNotIn(FAKE_KEY, str(ctx.exception))

    def test_redirects_are_refused(self):
        with self.assertRaises(MekoUnavailable):
            _NoRedirect().redirect_request(
                None, None, 302, "Found", None, "https://example.com")

    def test_env_transport_requires_datapack_id_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(MekoNotConfigured) as ctx:
                    MekoContextLayer(
                        data_path=Path(tmp) / "memories.json",
                        transport="env")
            self.assertIn("MEKO_DATAPACK_ID", str(ctx.exception))

    def test_helper_datapack_from_gitignored_local_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "meko_config.json").write_text(
                json.dumps({"datapack_id": "dp-local"}))
            with mock.patch.dict(os.environ, {}, clear=True):
                layer = MekoContextLayer(
                    data_path=base / "memories.json",
                    runner=FakeMekoRunner())
            self.assertEqual(layer.datapack_id, "dp-local")
            self.assertEqual(layer.transport, "helper")

    def test_no_datapack_anywhere_is_a_setup_error_not_a_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(MekoNotConfigured):
                    MekoContextLayer(
                        data_path=Path(tmp) / "memories.json",
                        runner=FakeMekoRunner())

    def test_make_context_layer_selects_env_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"EVERMIND_CONTEXT_LAYER": "meko",
                   "EVERMIND_MEKO_TRANSPORT": "env",
                   "MEKO_DATAPACK_ID": "dp-test"}
            with mock.patch.dict(os.environ, env, clear=True):
                layer = make_context_layer(Path(tmp) / "memories.json")
            self.assertEqual(layer.transport, "env")
            self.assertEqual(layer.datapack_id, "dp-test")

    def test_unknown_transport_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(MekoNotConfigured):
                MekoContextLayer(data_path=Path(tmp) / "memories.json",
                                 datapack_id="dp-test",
                                 transport="carrier-pigeon")


if __name__ == "__main__":
    unittest.main()
