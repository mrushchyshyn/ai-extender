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

MODEL = {"id": "m/x", "name": "M: X", "pricing": {"prompt": "0.000001", "completion": "0.000002"}}
seen = []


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
        if body["messages"][0]["content"] == "fail":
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

    def test_errors_are_passed_on(self):
        _, port = self.engine()
        self.assertEqual(post(port, "/v1/chat/completions", message("fail"))[0], 401)

    def test_other_websites_are_refused(self):
        _, port = self.engine()
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Host": "evil.example"}):
            self.assertEqual(post(port, "/v1/chat/completions", message(), **headers)[0], 403)

    def test_limits(self):
        engine, port = self.engine(budget_month=1)
        engine.usage.add(1, 0, 0, 0, engine.cfg, 0)
        self.assertEqual(post(port, "/v1/chat/completions", message())[0], 402)
        engine, port = self.engine(hours_per_day=1)
        engine.usage.add(0, 0, 0, 3600, engine.cfg, 0)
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
        self.app.engine.usage.add(10, 0, 0, 0, {"budget_month": 10, "hours_per_day": 24}, 0)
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

    def test_terminal_files(self):
        blocks = cli.code_blocks("Save as `src/a.py`:\n```python\nx = 1\n\ny = 2\n```\n\n1. Page\n   ```html\n   <p>\n   ```\n```js\nnot finished")
        self.assertEqual(blocks, [("python", "x = 1\n\ny = 2", "src/a.py"), ("html", "<p>", "index.html")])
        chat = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        chat.open_folder(str(self.dir))
        (self.dir / "a.txt").write_text("text", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(chat.with_files("see @a.txt, me@a.txt"), "File `a.txt`:\n```txt\ntext\n```\n\nsee @a.txt, me@a.txt")
            chat.write("new/b.py", "x")
            for path in ("../b.py", "C:/b.py", ""):
                self.assertRaises(cli.Failure, chat.write, path, "x")
            ax.CONFIG_FILE.write_text("{}", encoding="utf-8")
            self.assertRaises(cli.Failure, chat.add_file, ax.CONFIG_FILE.name)
        self.assertEqual((self.dir / "new" / "b.py").read_text(encoding="utf-8"), "x\n")

    def test_terminal_profiles(self):
        chat = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        chat.config(api_key="k", model="m/x")
        chat.set_profile(100000, 24)
        chat.new_chat()
        other = chat.profile_id({"budget": 50000, "hours": 8})
        chat.new_chat(other, "m/x")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            chat.send("hi")
        self.assertIn("of $50000", out.getvalue())
        self.assertEqual([(p["budget"], p["hours"]) for p in self.call("state")[1]["profiles"]], [(50000, 8)])
        self.assertEqual(self.call("state")[1]["budget"], 100000)   # the proxy for other apps keeps its own
        chat.set_model("m/x")
        self.assertEqual(self.call("state")[1]["budget"], 50000)

    def test_terminal_chat(self):
        chat = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        chat.config(api_key="k", model="m/x")
        chat.set_profile(100000, 24)
        chat.new_chat()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            chat.send("hi")
            chat.send("more")
        self.assertIn("four word text here", out.getvalue())
        self.assertEqual([m["content"] for m in seen[-1]["messages"]][::2], ["hi", "more"])
        saved = self.app.saved["chat"][chat.chat["id"]]
        self.assertEqual((len(saved["messages"]), saved["title"], saved["profile"]), (4, "hi", "100000-24"))
        with self.assertRaisesRegex(cli.Failure, "bad key"):
            chat.new_chat()
            chat.send("fail")
        self.assertEqual(chat.chat["messages"], [])


if __name__ == "__main__":
    unittest.main()
