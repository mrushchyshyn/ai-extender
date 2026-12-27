"""Runs the proxy and the program against a fake OpenRouter; no key or internet is needed."""
import contextlib
import http.client
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_extender as ax

spec = importlib.util.spec_from_file_location("cli", Path(ax.__file__).with_name("ai-extender-cli.py"))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

MODEL = {"id": "m/x", "name": "M: X", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
         "supported_parameters": ["tools"], "context_length": 200000}
seen = []
script = []   # what the model answers to an agent: (text, [(tool, arguments)])


TEXT = "four word text here " * 5
STREAMS = {
    "/messages": [
        {"type": "message_start", "message": {"content": [], "usage": {
            "input_tokens": 50, "cache_read_input_tokens": 1000, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": TEXT}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"input_tokens": None, "output_tokens": 30}},
        {"type": "message_stop"}],
    "/responses": [
        {"type": "response.created", "response": {"id": "r"}},
        {"type": "response.output_text.delta", "delta": TEXT},
        {"type": "response.completed", "response": {"id": "r", "usage": {
            "input_tokens": 1050, "input_tokens_details": {"cached_tokens": 1000}, "output_tokens": 30, "cost": 0.0002}}}],
}


class FakeOpenRouter(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(json.dumps({"data": [MODEL]}).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        seen.append({**body, "path": self.path, "beta": self.headers.get("anthropic-beta")})
        if self.path in STREAMS:
            return self.reply(b"".join(b"event: " + e["type"].encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n"
                                       for e in STREAMS[self.path]))
        if script:
            text, calls = script.pop(0) if "tools" in body else ("SUMMARY", [])
            delta = {"content": text, "tool_calls": [{"index": i, "id": f"c{len(seen)}{i}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}} for i, (name, args) in enumerate(calls)]}
            cut = text.startswith("CUT")   # the answer has reached its longest length
            if text == "CUT":
                delta = {"reasoning": "Hmm"}
            return self.reply(b"data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": "length" if cut else None}], "provider": "P", "usage": {
                "prompt_tokens": ax.est_prompt(body), "completion_tokens": (body.get("max_tokens") if text == "CUT full" else 0) or 1000 if cut else 20, "cost": 0.001}}).encode() + b"\n\ndata: [DONE]\n\n")
        if body["messages"][-1]["content"] == "fail":
            return self.reply(b'{"error": {"message": "bad key", "code": 401}}', 401)
        # 100 estimated tokens, 140 real ones
        parts = [{"choices": [{"delta": {"content": "four word text here "}}]} for _ in range(20)]
        parts.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 140, "cost": 0.001}})
        self.reply(b"".join(b"data: " + json.dumps(p).encode() + b"\n\n" for p in parts) + b"data: [DONE]\n\n")


def post(port, path, body, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    c.request("POST", path, json.dumps(body), headers)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


def message(text="hi", **extra):
    return {"stream": True, "messages": [{"role": "user", "content": text}], **extra}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenRouter)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        ax.API = f"http://127.0.0.1:{cls.fake.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)


def events(data):
    """Checks that every event is named after its type and returns them all."""
    out = []
    for block in data.decode().strip().split("\n\n"):
        name, body = block.split("\n")
        out.append(json.loads(body.removeprefix("data: ")))
        assert name == "event: " + out[-1]["type"], block
    return out


class Agents(Base):
    """The formats that Claude Code and Codex speak."""

    def run_request(self, path, body, **headers):
        engine = ax.Engine(ax.clean_config({"api_key": "k", "model": "m/x", "read_tps": 0, "write_tps": 50}),
                           ax.Usage(self.dir / "u.json"), lambda text: None)
        engine.prices = {"m/x": {"pricing": {**MODEL["pricing"], "input_cache_read": "0.0000001"}}}
        server, stopped = engine.listen(0, ax.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(stopped.set)
        started = time.monotonic()
        status, data = post(server.server_port, path, body, **headers)
        return status, data, time.monotonic() - started, engine.usage.get()

    def test_claude_code(self):
        status, data, took, used = self.run_request("/v1/messages?beta=true", {
            "model": "claude", "stream": True, "system": "s", "messages": [{"role": "user", "content": "hi"}]},
            **{"anthropic-beta": "b1"})
        got = events(data)
        self.assertEqual(status, 200)
        self.assertEqual("".join(e["delta"].get("text", "") for e in got if e["type"] == "content_block_delta"), TEXT)
        self.assertGreater(len(got), 15)                       # the text was split into words
        self.assertEqual(got[-1]["type"], "message_stop")
        self.assertEqual((seen[-1]["model"], seen[-1]["path"], seen[-1]["beta"]), ("m/x", "/messages", "b1"))
        self.assertNotIn("usage", seen[-1])
        self.assertEqual((used["in"], used["out"]), (1050, 30))
        self.assertAlmostEqual(used["cost"], 50e-6 + 1000e-7 + 30 * 2e-6)   # cached tokens at their own price
        self.assertTrue(0.4 < took < 1.5, took)                # 30 tokens at 50 t/s

    def test_codex(self):
        status, data, took, used = self.run_request("/v1/responses", {"model": "gpt", "stream": True, "input": "hi"})
        got = events(data)
        self.assertEqual("".join(e.get("delta", "") for e in got), TEXT)
        self.assertEqual(got[-1]["type"], "response.completed")
        self.assertEqual(seen[-1]["model"], "m/x")
        self.assertEqual((used["in"], used["out"], used["cost"]), (1050, 30, 0.0002))
        self.assertTrue(0.4 < took < 1.5, took)

    def test_errors_and_counting(self):
        status, data, *_ = self.run_request("/v1/messages", {"input": "hi"})
        self.assertEqual((status, json.loads(data)["type"]), (400, "error"))
        status, data, _, used = self.run_request("/v1/messages/count_tokens", {"messages": [{"role": "user", "content": "x" * 400}]})
        self.assertEqual((status, json.loads(data)["input_tokens"], used["requests"]), (200, 104, 0))
        failed = ax.Responses.error(ax.ApiError(402, "no money"), True)
        self.assertEqual((failed["type"], failed["response"]["error"]["message"]), ("response.failed", "no money"))


class Proxy(Base):
    def engine(self, **cfg):
        cfg = ax.clean_config({"api_key": "k", "model": "m/x", "read_tps": 0, "write_tps": 0, **cfg})
        engine = ax.Engine(cfg, ax.Usage(self.dir / "usage.json"), lambda text: None)
        server, stopped = engine.listen(0, ax.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(stopped.set)
        return engine, server.server_port

    def test_answer_is_paced_by_real_tokens(self):
        _, port = self.engine(read_tps=100, write_tps=100)
        start = time.monotonic()
        status, data = post(port, "/v1/chat/completions", message())
        self.assertEqual(status, 200)
        self.assertIn(b"[DONE]", data)
        self.assertAlmostEqual(time.monotonic() - start, 1.5, delta=0.4)   # 10 / 100 + 140 / 100

    def test_model_comes_from_the_config(self):
        _, port = self.engine()
        post(port, "/v1/chat/completions", message(model="other", models=["z"]))
        self.assertEqual(seen[-1]["model"], "m/x")
        self.assertNotIn("models", seen[-1])

    def test_budget_never_pauses(self):
        engine, port = self.engine(read_tps=1000, write_tps=200)
        lane = engine.lanes[ax.profile_key(engine.cfg)]
        lane.paid_until = time.monotonic() + ax.EVEN_OUT   # so the answer comes twice as slowly, but at once
        start = time.monotonic()
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        c.request("POST", "/v1/chat/completions", json.dumps(message(provider={"order": ["dear"], "ignore": ["z"]})))
        r = c.getresponse()
        r.readline()
        self.assertLess(time.monotonic() - start, 0.5)
        r.read()
        c.close()
        self.assertAlmostEqual(time.monotonic() - start, 1.4, delta=0.4)   # 140 / 200 * 2
        self.assertEqual(seen[-1]["provider"], {"ignore": ["z"], "sort": "price"})

    def test_dear_provider_is_slower(self):
        engine = ax.Engine(ax.clean_config({"model": "m/x", "budget_month": 26.784, "hours_per_day": 24, "write_tps": 5}),
                           ax.Usage(self.dir / "u.json"), lambda text: None)   # $0.00001 a second
        engine.prices = {"m/x": MODEL}
        offer = lambda name, prompt, answer, *overrides: {"name": name, "slug": name.lower(), "tier": None, "down": False, "pricing": {
            "prompt": prompt, "completion": answer, "overrides": overrides}}
        engine.offers["m/x"] = {"again": time.monotonic() + 99, "loading": None, "list": [
            offer("Reader", 0.000005, 0.000001), offer("Dear", 0.000003, 0.000008),
            offer("Cheap", 0.0000005, 0.0000005, {"min_prompt_tokens": 50000, "prompt": 0.000009})]}
        self.assertAlmostEqual(engine.token_seconds(engine.cfg, 100)[1], 0.2)
        self.assertAlmostEqual(engine.token_seconds(engine.cfg, 100, "Dear")[0], 0.3)   # it reads more slowly too
        self.assertAlmostEqual(engine.token_seconds(engine.cfg, 100, "Dear")[1], 0.8)
        self.assertAlmostEqual(engine.token_seconds(engine.cfg, 100, "Cheap")[1], 0.05)
        order = lambda tokens_in: [o["name"] for o in engine.cheapest(engine.cfg, tokens_in)]
        self.assertEqual(order(100), ["Cheap", "Reader", "Dear"])
        self.assertEqual(order(10000), ["Cheap", "Dear", "Reader"])   # with a long prompt its price matters more
        self.assertEqual(order(60000), ["Dear", "Reader", "Cheap"])   # and some prices are higher then

    def test_errors_are_passed_on(self):
        _, port = self.engine()
        self.assertEqual(post(port, "/v1/chat/completions", message("fail"))[0], 401)

    def test_other_websites_are_refused(self):
        _, port = self.engine()
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"}):
            self.assertEqual(post(port, "/v1/chat/completions", message(), **headers)[0], 403)

    def test_estimates_learn_from_real_counts(self):
        usage = ax.Usage(self.dir / "usage.json")
        usage.learn("m", 10, 100)   # too short to tell
        self.assertEqual(usage.ratio("m"), 1)
        usage.learn("m", 1300, 1000)
        self.assertAlmostEqual(usage.ratio("m"), 1.3)
        usage.learn("m", 1100, 1000)
        usage.learn("m", None, 1000)
        self.assertAlmostEqual(usage.ratio("m"), 1.2)
        usage.add(0, 0, 0, {"budget_month": 10, "hours_per_day": 24}, 0)
        self.assertAlmostEqual(ax.Usage(self.dir / "usage.json").ratio("m"), 1.2)

    def test_attachments_are_noticed(self):
        self.assertFalse(ax.has_media([{"role": "user", "content": "hi"}, {"role": "tool", "content": [{"type": "text", "text": "x"}]}]))
        self.assertTrue(ax.has_media([{"role": "user", "content": [{"type": "text", "text": "x"}, {"type": "file", "file": {}}]}]))
        self.assertTrue(ax.has_media([{"role": "user", "content": [{"type": "tool_result", "content": [{"type": "image"}]}]}]))
        self.assertFalse(ax.has_media("hi"))
        ax.est_prompt({"messages": [{"content": [{"type": "tool_use", "input": {"type": ["a"]}}]}]})

    def test_long_changes_say_how_much_is_hidden(self):
        for size in (5, 199, 200, 285):
            plus, minus, diff, hidden = ax.diff_of("", "\n".join(f"line {i}" for i in range(size)))
            shown = sum(x.startswith("+") for x in diff.split("\n"))
            self.assertEqual((plus, minus, shown + hidden), (size, 0, size))
        old = [f"line {i}" for i in range(2000)]
        new = [x + "!" if i % 10 == 0 else x for i, x in enumerate(old)]
        plus, minus, diff, hidden = ax.diff_of("\n".join(old), "\n".join(new))
        shown = sum(not x.startswith("@@") for x in diff.split("\n"))
        self.assertEqual((plus, minus, shown + hidden), (200, 200, 200 * 6 - 2))   # two lines around every change

    def test_limits(self):
        engine, port = self.engine(budget_month=1)
        engine.usage.add(1, 0, 0, engine.cfg, 0)
        self.assertEqual(post(port, "/v1/chat/completions", message())[0], 402)
        engine, port = self.engine(hours_per_day=1)
        engine.usage.add(5, 0, 0, engine.cfg, 3599)   # hours are counted by the clock, whatever was spent
        self.assertEqual(post(port, "/v1/chat/completions", message())[0], 200)
        engine.usage.add(0, 0, 0, engine.cfg, 1)
        self.assertEqual(post(port, "/v1/chat/completions", message())[0], 429)


class Program(Base):
    def setUp(self):
        super().setUp()
        for name in ("CONFIG_FILE", "USAGE_FILE", "CHATS_FILE", "SESSION_FILE"):
            old = getattr(ax, name)
            self.addCleanup(setattr, ax, name, old)
            setattr(ax, name, self.dir / old.name)
        self.app = ax.App(window=False)
        self.app.load_models()
        server, stopped = self.app.engine.listen(0, ax.AppHandler, app=self.app)
        self.port = server.server_port
        self.app.address = f"127.0.0.1:{self.port}"
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(stopped.set)

    def call(self, name, **data):
        status, body = post(self.port, "/app/" + name, data, **{"X-App-Token": self.app.token})
        return status, json.loads(body)

    def chat(self, budget):
        return post(self.port, "/v1/chat/completions", message(model="m/x", profile={"budget": budget, "hours": 24}),
                    **{"X-App-Token": self.app.token})[0]

    def test_token_is_required(self):
        self.assertEqual(post(self.port, "/app/state", {})[0], 403)
        self.assertEqual(post(self.port, "/v1/chat/completions", message())[0], 403)

    def test_key_never_leaves_the_program(self):
        status, state = self.call("config", api_key="secret-key", model="m/x")
        self.assertEqual((status, state["has_key"]), (200, True))
        self.assertNotIn("secret-key", json.dumps(state))

    def test_speeds_follow_the_price(self):
        state = self.call("config", model="m/x", budget_month=26.784, hours_per_day=24)[1]
        self.assertEqual((state["read"], state["write"]), (10, 5))   # $0.00001 a second
        old = MODEL["pricing"]
        self.addCleanup(MODEL.update, pricing=old)
        MODEL["pricing"] = {"prompt": "0.000002", "completion": "0.000004"}
        self.app.load_models()
        state = self.call("state")[1]
        self.assertEqual((state["read"], state["write"]), (5, 2.5))

    def test_a_spent_profile_does_not_stop_the_others(self):
        self.call("config", api_key="k", model="m/x")
        self.app.engine.usage.add(10, 0, 0, {"budget_month": 10, "hours_per_day": 24}, 0)
        self.assertEqual(self.chat(10), 402)
        self.assertEqual(self.chat(100000), 200)

    def test_files_stay_inside_the_folder(self):
        folder = self.dir / "project"
        folder.mkdir()
        self.assertEqual(self.call("files", folder=str(folder))[0], 403)   # not attached yet
        self.app.saved["folders"].append(str(folder))
        self.assertEqual(self.call("save", folder=str(folder), path="sub/a.py", content="x")[0], 200)
        for path in ("../x.py", "C:/x.py", "/x.py", "", "..", "sub/../../y"):
            self.assertEqual(self.call("save", folder=str(folder), path=path, content="x")[0], 400, path)

    def test_terminal_model_list(self):
        def model(name, cost):
            return {**MODEL, "id": "a/" + name, "name": name, "pricing": {"prompt": cost, "completion": cost},
                    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}}
        models = [model("Free", "0"), model("Slow One", "0.00001"), model("Fast One", "0.000001")]
        names = lambda words: [m["name"] for m, _, _ in cli.pick_models(models, 10, 8, words)]
        self.assertEqual(names(""), ["Fast One", "Slow One", "Free"])
        self.assertEqual(names("one slow"), ["Slow One"])

    def terminal(self):
        """The CLI agent in a folder of its own."""
        script.clear()
        attach = ax.ATTACH_FILE, ax.COPIES_DIR
        ax.ATTACH_FILE, ax.COPIES_DIR = self.dir / "attach.json", self.dir / "copies"
        self.addCleanup(lambda: (setattr(ax, "ATTACH_FILE", attach[0]), setattr(ax, "COPIES_DIR", attach[1])))
        chat = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        chat.config(api_key="k", model="m/x")
        chat.set_profile(100000, 24)
        (self.dir / "work").mkdir()
        chat.open_folder(str(self.dir / "work"))
        chat.new_chat()
        return chat

    def test_agent_changes_files_and_puts_them_back(self):
        chat = self.terminal()
        file = self.dir / "work" / "sub" / "a.txt"
        script[:] = [("Look", [("write_file", {"path": "sub/a.txt", "content": "one\n"})]),
                     ("", [("edit_file", {"path": "sub/a.txt", "old": "one", "new": "two"}), ("write_file", {"path": "../out.txt", "content": "x"})]),
                     ("All done", [])]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(chat.send("do it"))
            self.assertEqual(file.read_text(), "two\n")
            self.assertFalse((self.dir / "out.txt").exists())
            chat.command("/undo")
        self.assertFalse(file.exists())
        self.assertIn("All done", out.getvalue())
        self.assertIn("Edited sub/a.txt", out.getvalue())
        self.assertEqual([m["role"] for m in seen[-1]["messages"]], ["system", "user", "assistant", "tool", "assistant", "tool", "tool"])

    def test_agent_asks_before_commands(self):
        chat = self.terminal()
        asked = []
        chat.question = lambda ask, still: asked.append(ask["what"]) or "no"
        script[:] = [("", [("run_command", {"command": "echo x> made.txt"})]), ("ok", [])]
        with contextlib.redirect_stdout(io.StringIO()):
            chat.send("run")
            self.assertEqual((asked, (self.dir / "work" / "made.txt").exists()), (["echo x> made.txt"], False))
            chat.question = lambda ask, still: "yes"
            script[:] = [("", [("run_command", {"command": "echo x> made.txt"})]), ("ok", [])]
            chat.send("again")
        self.assertTrue((self.dir / "work" / "made.txt").exists())

    def test_agent_compacts_a_long_conversation(self):
        chat = self.terminal()
        chat.settings["context"] = 8000
        chat.new_chat()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for n in range(4):
                script[:] = [("answer " * 900, [])]
                chat.send(f"question {n} " + "word " * 900)
        self.assertIn("compacted", out.getvalue())
        text = json.dumps(seen[-1]["messages"])
        self.assertTrue("SUMMARY" in text and "question 0" not in text and "question 3" in text)

    def test_agent_survives_lost_requests(self):
        chat = self.terminal()
        real, lost = chat.program.call, []

        def shaky(name, **data):   # the program gets the first request of each kind, but its reply is lost
            out = real(name, **data)
            if name.startswith("agent_") and name not in lost:
                lost.append(name)
                raise cli.Lost("no reply")
            return out
        chat.program.call = shaky
        script[:] = [("", [("write_file", {"path": "a.txt", "content": "one"})]), ("All done", [])]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(chat.send("do it"))
        self.assertLessEqual({"agent_start", "agent_watch"}, set(lost))
        self.assertEqual([m["role"] for m in chat.chat["messages"]], ["user", "assistant", "tool", "assistant"])

    def test_agent_asks_for_a_longer_answer(self):
        chat = self.terminal()
        old, ax_model = MODEL["supported_parameters"], self.app.engine.prices["m/x"]
        self.addCleanup(MODEL.update, supported_parameters=old)
        ax_model["supported_parameters"] = MODEL["supported_parameters"] = ["tools", "max_tokens"]
        self.app.engine.providers = lambda model, wait=0: [{"name": "P", "slug": "p", "pricing": MODEL["pricing"], "tier": None, "down": False, "longest": 50000},
                                                         {"name": "Q", "slug": "q/fp8", "pricing": {"prompt": "0.000003", "completion": "0.000003"},
                                                          "tier": None, "down": False, "longest": 3000}]
        limits = lambda: [m.get("max_tokens") for m in seen]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            seen.clear()
            script[:] = [("CUT", []), ("", [("list_files", {})]), ("CUT here", []), ("All done", [])]
            self.assertTrue(chat.send("think"))
            self.assertEqual(limits(), [None, 3000, 3000])   # stays until the task is done
            self.assertEqual([m["provider"]["order"] for m in seen], [["p", "q/fp8"], ["q/fp8"], ["q/fp8"]])   # P has ended it too early
            self.assertIn("Write “continue”", out.getvalue())
            self.assertTrue(chat.send("continue"))
            script[:] = [("CUT", []), ("CUT", [])]
            with self.assertRaisesRegex(cli.Failure, "1000 tokens, on thinking"):
                chat.send("again")
            chat.chat["settings"]["max_tokens"] = 500   # the user's own limit isn't changed
            chat.save_chat()
            seen.clear()
            script[:] = [("CUT", [])]
            with self.assertRaisesRegex(cli.Failure, "Raise that limit"):
                chat.send("own")
            self.assertEqual(limits(), [500])

    def test_agent_raises_its_own_limit(self):
        chat = self.terminal()
        self.addCleanup(MODEL.update, supported_parameters=MODEL["supported_parameters"])
        self.app.engine.prices["m/x"]["supported_parameters"] = MODEL["supported_parameters"] = ["tools", "max_tokens"]
        self.app.engine.providers = lambda model, wait=0: [
            {"name": "P", "slug": "p", "pricing": MODEL["pricing"], "tier": None, "down": False, "longest": 50000}]
        with contextlib.redirect_stdout(io.StringIO()):
            seen.clear()
            script[:] = [("CUT full", [("list_files", {})])] * 4 + [("All done", [])]
            self.assertTrue(chat.send("a big file"))
        self.assertEqual([m.get("max_tokens") for m in seen], [None, 4000, 16000, 50000, 50000])

    def test_terminal_says_that_the_program_was_closed(self):
        program = cli.Program.__new__(cli.Program)
        program.token = "old"

        def call(name, **data):
            if program.token == "old":
                program.token = "new"   # another copy has opened
                raise cli.Lost("no answer")
            raise cli.Failure("The agent isn't working in this chat.")
        program.call = call
        with self.assertRaisesRegex(cli.Lost, "was closed"):
            program.insist("agent_watch", id="x")
        with self.assertRaisesRegex(cli.Failure, "isn't working"):
            program.insist("agent_watch", id="x")

    def test_agent_works_until_the_task_is_done(self):
        chat = self.terminal()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            script[:] = [("", [("list_files", {})])] * 70 + [("All done", [])]
            self.assertTrue(chat.send("long"))
            self.assertIn("All done", out.getvalue())
            chat.command("/steps 2")
            script[:] = [("", [("list_files", {})])] * 3
            chat.send("short")
            self.assertEqual(len(script), 1)
            self.assertIn("stopped after 2 steps", out.getvalue())
            chat.command("/steps max")
            self.assertIn("No limit of steps", out.getvalue())
        script.clear()

    def test_agent_reads_any_output(self):
        folder = self.dir / "out"
        folder.mkdir()
        tools = ax.Tools(str(folder), ax.Copies("x"), lambda kind, what: True, 5000, False, threading.Event())
        link = "\x1b]8;;http://x\x1b\\name\x1b]8;;\x1b\\"
        for text, shown in (("<!-- a -->\n" * 60 + "<template>", "<template>"), (link + "\nERROR: 3 failed\ndone\x07", "ERROR: 3 failed"),
                            ((link + "\n") * 20000 + "end", "end")):
            tools.execute = lambda command, seconds: (text, 0, "")
            started = time.monotonic()
            self.assertIn(shown, tools.call("run_command", json.dumps({"command": "x"}))["content"])
            self.assertLess(time.monotonic() - started, 3)

    def test_agent_prompt_is_short(self):
        self.assertLess(ax.est_prompt({"messages": [{"role": "system", "content": ax.agent_prompt(str(self.dir), True)}], "tools": ax.TOOLS}), 2000)

    def test_terminal_profiles(self):
        chat = self.terminal()
        chat.open_folder(str(self.dir))
        other = chat.profile_id({"budget": 50000, "hours": 8})
        chat.new_chat(other, "m/x")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            chat.send("hi")
        self.assertIn("of $50000", out.getvalue())
        self.assertEqual([(p["budget"], p["hours"]) for p in self.call("state")[1]["profiles"]], [(50000, 8)])
        self.assertEqual(self.call("state")[1]["budget"], 100000)   # the proxy for other apps keeps its own
        chat.set_model("m/x")
        self.assertEqual(self.call("state")[1]["budget"], 50000)

    def test_agent_shows_errors(self):
        chat = self.terminal()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(cli.Failure, "bad key"):
            chat.send("fail")


if __name__ == "__main__":
    unittest.main()
