"""Runs the proxy and the program against a fake OpenRouter; no key or internet is needed."""
import contextlib
import gzip
import http.client
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock as mock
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
script = []   # what the model answers to an agent: (text, [(tool, arguments)]) and maybe a part of the usage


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
            text, calls, *more = script.pop(0) if "tools" in body else ("SUMMARY", [])
            delta = {"content": text, "tool_calls": [{"index": i, "id": f"c{len(seen)}{i}", "type": "function", "function": {
                "name": name, "arguments": json.dumps(args)}} for i, (name, args) in enumerate(calls)]}
            cut = text.startswith("CUT")   # the answer has reached its longest length
            if text == "CUT":
                delta = {"reasoning": "Hmm"}
            return self.reply(b"data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": "length" if cut else None}], "provider": "P", "usage": {
                "prompt_tokens": ax.est_prompt(body), "completion_tokens": (body.get("max_tokens") if text == "CUT full" else 0) or 1000 if cut else 20, "cost": 0.001, **(more[0] if more else {})}}).encode() + b"\n\ndata: [DONE]\n\n")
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
        self.dir = Path(tmp.name).resolve()   # the system may give it under a short or linked name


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
        self.assertEqual([used["profiles"][0][k] for k in ("input", "cached", "output")], [50, 1000, 30])
        self.assertAlmostEqual(used["cost"], 50e-6 + 1000e-7 + 30 * 2e-6)   # cached tokens at their own price
        self.assertTrue(0.4 < took < 1.5, took)                # 30 tokens at 50 t/s

    def test_codex(self):
        status, data, took, used = self.run_request("/v1/responses", {"model": "gpt", "stream": True, "input": "hi"})
        got = events(data)
        self.assertEqual("".join(e.get("delta", "") for e in got), TEXT)
        self.assertEqual(got[-1]["type"], "response.completed")
        self.assertEqual(seen[-1]["model"], "m/x")
        self.assertEqual((used["in"], used["out"], used["cost"]), (1050, 30, 0.0002))
        self.assertEqual([used["profiles"][0][k] for k in ("input", "cached", "output")], [50, 1000, 30])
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

    def test_reading_takes_as_long_as_the_chosen_provider_costs(self):
        engine, port = self.engine(budget_month=100, hours_per_day=24)
        engine.prices = {"m/x": MODEL}
        lines = []
        engine.log = lines.append
        offers = [{"name": n, "slug": n.lower(), "tier": None, "down": False, "longest": 50000, "holds": False, "tools": True,
                   "pricing": {"prompt": str(p), "completion": "0.000002"}} for n, p in (("Dear", 1e-6), ("Cheap", 1e-7))]
        waits = []
        for engine.providers in (lambda *a, **k: [], lambda *a, **k: offers):   # at first only the price of the list is known
            engine.lanes.clear()
            post(port, "/v1/chat/completions", {"model": "m/x", "messages": [{"role": "user", "content": "word " * 200}]})
            waits.append(engine.token_seconds(engine.cfg, 200, "Cheap" if engine.providers() else "")[0])
        self.assertAlmostEqual(waits[0] / waits[1], 10)
        times = [int(line.split("reading for ")[1].split()[0]) for line in lines if "reading for" in line]
        self.assertGreater(times[0], 5 * max(times[1], 1) if times[1] else 1)

    def test_answer_is_paced_by_real_tokens(self):
        _, port = self.engine(read_tps=100, write_tps=100)
        start = time.monotonic()
        status, data = post(port, "/v1/chat/completions", message())
        self.assertEqual(status, 200)
        self.assertIn(b"[DONE]", data)
        self.assertAlmostEqual(time.monotonic() - start, 1.5, delta=0.4)   # 10 / 100 + 140 / 100

    def test_first_config(self):
        cfg = ax.clean_config({"api_key": "PASTE_KEY_HERE"})   # an old file without a key
        self.assertEqual((cfg["api_key"], cfg["read_tps"], cfg["write_tps"]), ("", 0, 0))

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

    def test_tokens_add_up_over_models_and_months(self):
        path, cfg = self.dir / "usage.json", {"budget_month": 10, "hours_per_day": 8}
        old = {"budget": 10.0, "hours": 8.0, "month": "2020-01", "spent": 3.0, "worked": 5.0, "day": "2020-01-01", "today": 5.0, "total": 5.0}
        ax.write_json(path, {"month": "2020-01", "profiles": {ax.profile_key(cfg): old}})   # saved before the tokens were counted
        kinds = lambda usage: [usage.get()["profiles"][0][k] for k in ("spent", "input", "cached", "output")]
        usage = ax.Usage(path)
        self.assertEqual(kinds(usage), [0, 0, 0, 0])
        usage.add(1, 1000, 20, {**cfg, "model": "a"}, 1, 900)
        usage.add(1, 500, 30, {**cfg, "model": "b"}, 1)
        usage.add(1, 10, 1, {**cfg, "model": "b"}, 1, 99)   # never less than nothing
        self.assertEqual(kinds(usage), [3, 600, 910, 51])
        data = ax.read_json(path)
        data["month"] = data["profiles"][ax.profile_key(cfg)]["month"] = "2020-01"
        ax.write_json(path, data)
        self.assertEqual(kinds(ax.Usage(path)), [0, 600, 910, 51])   # a new month clears the money only
        self.assertIn("1.56k", cli.usage_lines(ax.Usage(path).get()["profiles"][0])[-1])
        self.assertIn("Restart it", cli.usage_lines(old)[-1])   # an older program is still open
        self.assertEqual([cli.tokens(x) for x in (0, 950, 96_900, 999_499_999, 1_240_000_000, 12_300_000_000)], ["0", "950", "96.9k", "999M", "1.24B", "12.3B"])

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

    def test_settings_of_other_apps(self):
        model = {**MODEL, "id": "a/b-1:free", "name": "B", "context_length": 100000}
        with mock.patch.object(cli.Path, "home", return_value=self.dir):
            args, _ = cli.app_command("claude", model, 8787)
            self.assertEqual(args[0], "--settings")
            path = Path(args[1])
            own = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((own["env"]["ANTHROPIC_BASE_URL"], own["env"]["ANTHROPIC_MODEL"]), ("http://127.0.0.1:8787", "a/b-1:free"))
            self.assertEqual(own["permissions"], {"defaultMode": "default"})   # not auto mode: its checks don't fit a small budget
            path.write_text(json.dumps({"theme": "dark", "env": {"MINE": "1", "ANTHROPIC_MODEL": "old"}}), encoding="utf-8")
            cli.app_command("claude", model, 8787)   # what the user has added stays
            new = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual((new["theme"], new["env"], new["permissions"]), ("dark", {"MINE": "1", **own["env"]}, own["permissions"]))
            path.write_text(json.dumps({"permissions": {"defaultMode": "acceptEdits", "allow": ["Read"]}}), encoding="utf-8")
            cli.app_command("claude", model, 8787)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["permissions"], {"defaultMode": "acceptEdits", "allow": ["Read"]})
            _, env = cli.app_command("opencode", model, 8787)
            self.assertIn("a/b-1:free", json.loads(Path(env["OPENCODE_CONFIG"]).read_text(encoding="utf-8"))["provider"]["ai-extender"]["models"])
            path.write_text("{broken", encoding="utf-8")
            with self.assertRaisesRegex(cli.Failure, "Couldn't read"):
                cli.app_command("claude", model, 8787)
            self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

            args = cli.app_command("codex", model, 8787)[0]   # nothing is written
            self.assertEqual(args[::2], ["-c"] * 8)
            self.assertIn("model=a/b-1:free", args)
            self.assertIn("model_providers.ai-extender.base_url=http://127.0.0.1:8787/v1", args)
            self.assertEqual([x.name for x in self.dir.iterdir() if x.is_dir()], [".ai-extender"])
            with self.assertRaises(cli.Failure):
                cli.app_command("claude", {**model, "id": 'a/b" & calc'}, 8787)

    @unittest.skipUnless(os.name == "nt", "elsewhere the shell of the window sets PWD itself")
    def test_new_window_in_the_chosen_folder(self):
        with mock.patch.dict(os.environ, {"PWD": "C:\\old"}), mock.patch.object(cli.subprocess, "Popen") as start:   # as in Git Bash
            cli.new_window(["app"], self.dir, {"MINE": "1"})
        self.assertEqual(start.call_args.kwargs["cwd"], self.dir)
        self.assertEqual(start.call_args.kwargs["env"]["MINE"], "1")
        self.assertNotIn("PWD", start.call_args.kwargs["env"])

    def test_unknown_home_folder(self):
        chat = self.terminal()
        with mock.patch.object(cli.Path, "expanduser", side_effect=RuntimeError("no home")), self.assertRaises(cli.Failure):
            chat.open_folder("~nobody")

    def test_proxy_screen(self):
        terminal = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        heard = []
        self.app.heard = heard.append
        for i in range(12):
            self.app.log(f"Request {i}")
        self.app.log("Error 400: 错误\nsecond\x1b[2J line " + "x" * 300)
        self.assertEqual(len(heard), 13)   # the file gets every event
        terminal.state = terminal.program.call("state")
        for width, height in ((120, 40), (80, 24), (60, 20), (20, 5)):
            lines = terminal.proxy_screen("", ["Press Ctrl+C to stop."], width, height)
            self.assertLessEqual(len(lines), height)
            self.assertLess(max(map(len, lines)), width)
            self.assertFalse([x for x in lines if "\n" in x or "\x1b" in x])
            if height > 20:
                shown = [x[10:] for x in lines if re.match(r"\d\d:\d\d:\d\d  ", x)]
                self.assertEqual(shown[:-1], [f"Request {i}" for i in range(3, 12)])
                self.assertTrue(shown[-1].startswith("Error 400: 错误 second[2J line x"))
                self.assertIn(cli.profile_name(terminal.state), "\n".join(lines))
                self.assertIn("Spent this month", "\n".join(lines))
        self.assertEqual(cli.cut("\x1b[2mab错误\x1b[0m", 5), "\x1b[2mab错\x1b[0m")
        self.assertIn("5 Model  6 Profile  7 Caching", "\n".join(terminal.proxy_screen("", [], 120, 40, keys=True)))

    def test_proxy_screen_changes_model_and_profile(self):
        terminal = cli.Cli(cli.Program(f"http://127.0.0.1:{self.port}/?app={self.app.token}"))
        terminal.config(api_key="k", model="m/x", budget_month=10, hours_per_day=8, auto_speed=True)
        now = lambda: [terminal.program.call("state")[k] for k in ("id", "budget", "hours")]
        shape = {"input_modalities": ["text"], "output_modalities": ["text"]}
        models = {m["id"]: m for m in ({**MODEL, "architecture": shape}, {**MODEL, "id": "m/plain", "architecture": shape, "supported_parameters": [], "context_length": 32000})}
        lists = []

        def press(key, choice, *answers):
            def choose(title, header, find, words="", current=None):
                lists.append([value for value, _ in find("")])
                self.assertIn(current, lists[-1])
                return choice
            with mock.patch.object(cli, "choose", choose), mock.patch("builtins.input", side_effect=answers), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                terminal.press(key)
            return out.getvalue()
        with mock.patch.object(self.app.engine, "prices", models):
            self.assertIn("holds 32k tokens", press("5", "m/plain", ""))   # other apps may use a model without tools
            self.assertEqual(now(), ["m/plain", 10, 8])
            press("5", None)
            press("6", "new", "20", "six", "6")
            self.assertEqual(now(), ["m/plain", 20, 6])
            press("6", "new", KeyboardInterrupt)
            press("6", None)
            self.assertEqual(now(), ["m/plain", 20, 6])
            for name, budget, hours in (("10-8", 10, 8), ("20-6", 20, 6)):   # unused profiles stay in the list
                self.assertIn(name, lists[-1])
                press("6", name)
                self.assertEqual(now(), ["m/plain", budget, hours])
            terminal.program.call("put", kind="profile", item={"id": "10-8", "budget": 10, "hours": 8})   # an open window
            press("6", "new", "0", "24")
            self.assertIn("10-8", lists[-1])
            state = terminal.program.call("state")
            self.assertEqual((state["budget"], state["read"], state["write"]), (0, 0, 0))   # no limit
            press("6", "20-6")
            self.assertGreater(terminal.program.call("state")["write"], 0)
        for on in (True, False):
            press("7", None)
            self.assertEqual(terminal.program.call("state")["proxy_cache"], on)
            self.assertIn("on, experimental" if on else "off", "\n".join(terminal.proxy_screen("", [], 120, 40)))
        with mock.patch.object(self.app, "do_models", side_effect=ax.ApiError(502, "no internet")):
            press("5", None, "")   # says so and waits for Enter
        self.assertEqual(now(), ["m/plain", 20, 6])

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
            chat.command("/tokens")
        self.assertIn("of $50000", out.getvalue())
        self.assertRegex(out.getvalue(), r"Tokens used +150\b")   # below the bars
        self.assertRegex(out.getvalue(), r"\$50000 a month, 8 h a day +10 +0 +140 +150\b")
        self.assertEqual([(p["budget"], p["hours"]) for p in self.call("state")[1]["profiles"]], [(50000, 8)])
        self.assertEqual(self.call("state")[1]["budget"], 100000)   # the proxy for other apps keeps its own
        chat.set_model("m/x")
        self.assertEqual(self.call("state")[1]["budget"], 50000)

    # ── the experimental settings ──

    def offers(self, *rows):
        """The providers of the model: name, dollars per million tokens of the prompt, the answer and the repeated prompt."""
        self.app.engine.providers = lambda model, wait=0: [
            {"name": name, "slug": name.lower(), "tier": None, "down": False, "longest": 50000, "holds": True, "pricing": {
                "prompt": str(new / 1e6), "completion": str(answer / 1e6), "input_cache_read": str(again / 1e6)}} for name, new, answer, again in rows]

    def long_task(self, chat, answers):
        """The agent reads large files, a new one in every step."""
        for n in range(len(answers)):
            (self.dir / "work" / f"{n}.txt").write_text(f"file{n} " * 3000)
        script[:] = [(text, [("read_file", {"path": f"{n}.txt"})] * 2, *more) for n, (text, *more) in enumerate(answers)] + [("All done", [])]
        seen.clear()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(chat.send("read them all"))
        return out.getvalue()

    def test_experiments_are_off_until_chosen(self):
        self.offers(("Cheap", 0.02, 0.1, 0.018), ("Cached", 0.035, 0.22, 0.001))
        chat = self.terminal()
        self.long_task(chat, [("one",)] * 6)
        for body in seen:
            self.assertEqual(set(body), {"model", "stream", "messages", "tools", "usage", "provider", "path", "beta"})
            self.assertEqual(body["provider"]["order"], ["cheap", "cached"])
            self.assertEqual(body["messages"][0]["content"], ax.agent_prompt(str(self.dir / "work"), False))
        self.assertNotIn("notes", json.dumps(seen[-1]["messages"]))
        self.assertEqual(len(seen[-1]["messages"]), 20)
        self.assertNotIn("pace", chat.chat)
        self.assertFalse(self.app.engine.held.chats)

    def test_caching_chooses_the_provider_for_the_next_steps(self):
        self.offers(("Cheap", 0.02, 0.1, 0.018), ("Cached", 0.035, 0.22, 0.001))
        chat = self.terminal()
        chat.command("/caching on")
        self.long_task(chat, [("one",)] * 6)
        orders = [body["provider"]["order"][0] for body in seen]
        self.assertEqual((orders[0], orders[-1]), ("cheap", "cached"))   # a cache is worth it only for a long conversation
        self.assertEqual({body["session_id"] for body in seen}, {chat.chat["id"]})
        self.assertNotIn("agent_cache", seen[-1])
        seen.clear()
        script.clear()
        self.assertEqual(self.chat(100000), 200)   # an ordinary chat with the same budget
        self.assertEqual((seen[0]["provider"]["order"][0], "session_id" in seen[0]), ("cheap", False))

    def test_shown_speeds_are_of_the_last_step(self):
        chat = self.terminal()
        chat.command("/caching on")
        self.offers(("P", 1, 2, 0.1))
        settle = self.app.engine.settle
        self.app.engine.settle = lambda *a: time.sleep(0.3) or settle(*a)   # the end of the answer must wait for it
        (self.dir / "work" / "0.txt").write_text("word " * 3000)
        size = [{"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": n}} for n in (0, 500, 900)]
        script[:] = [("", [("read_file", {"path": "0.txt"})], size[0]), ("", [("read_file", {"path": "0.txt"})], size[1]), ("All done", [], size[2])]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(chat.send("read"))
        self.assertEqual(self.app.saved["chat"][chat.chat["id"]]["pace"]["share"], 0.9)

    def test_caching_keeps_the_budget_by_the_real_cost(self):
        self.offers(("P", 1, 2, 0.1))
        engine, chat = self.app.engine, "c"
        cfg = lambda: {**self.app.chat_config("m/x", {"budget": 1000, "hours": 24}), "cache": {"chat": chat, "ahead": 4}}
        rate = ax.month_seconds(24) / 1000
        body = {"messages": [{"role": "user", "content": "word " * 40000}]}
        size = ax.est_prompt(body)

        def ask(body, cached, usage=True):
            """The forecast of the reading and what the request has taken of the budget, in seconds."""
            c, up = cfg(), ax.Upstream(body, "k")
            engine.plan(c, body, ax.est_prompt(body), ax.est_prompt(body), set())
            forecast, tokens = engine.reading(c, "P", ax.est_prompt(body)), ax.est_prompt(body)
            up.provider, up.accepted, up.finished = "P", True, time.monotonic()
            up.raw_est = tokens
            if usage:
                up.usage = {"prompt_tokens": tokens, "completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": cached},
                            "cost": ((tokens - cached) + 0.1 * cached + 200) / 1e6}
            now = time.monotonic()
            return forecast, engine.settle(c, up, tokens, now, now) - now
        full = size / 1e6 * rate
        forecast, taken = ask(body, 0)
        self.assertAlmostEqual(forecast, full, delta=0.02 * full)
        self.assertAlmostEqual(taken, full + 2e-4 * rate, delta=0.02 * full)
        longer = {"messages": body["messages"] + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "go on"}]}
        forecast, taken = ask(longer, size)
        self.assertAlmostEqual(forecast, 0.1 * full, delta=0.02 * full)   # it was read a moment ago
        self.assertAlmostEqual(taken, 0.1 * full + 2e-4 * rate, delta=0.02 * full)
        self.assertGreater(ask(longer, 0)[1], full)            # the cache has failed: the budget still counts the real cost
        ask(longer, 0)
        self.assertGreater(ask(longer, 0)[0], 0.9 * full)      # and is no longer expected
        self.assertGreater(ask(longer, 0, usage=False)[1], 0.99 * full)   # a cancelled answer costs the full price
        spent, worked = engine.usage.of(cfg())
        self.assertAlmostEqual(worked, spent * rate, delta=0.02 * worked)
        # What the agent has counted ahead isn't counted again when an ordinary chat makes up for it
        c = {**cfg(), "cache": None}
        up = ax.Upstream(body, "k")
        up.provider, up.accepted, up.raw_est, up.usage = "P", True, 0, {"prompt_tokens": 1, "completion_tokens": 0, "cost": 0}
        now = time.monotonic()
        engine.settle(c, up, 1, now - 10, engine.counted[ax.profile_key(c)])
        self.assertLess(engine.usage.of(c)[1] - worked, 1)

    def test_caching_for_other_apps(self):
        mark = {"cache_control": {"type": "ephemeral"}}
        tools = [{"name": "read"}]
        text = lambda words, **more: [{"type": "text", "text": words, **more}]
        first = {"system": text("You help", **mark), "tools": tools, "messages": [{"role": "user", "content": text("word " * 9000, **mark)}]}
        # The mark moves to the last message, and the others may become plain text
        second = {**first, "messages": [{"role": "user", "content": "word " * 9000}, {"role": "assistant", "content": text("ok")},
                                        {"role": "user", "content": text("go on", **mark)}]}
        call = {"type": "function_call", "call_id": "1", "name": "read", "arguments": "{}"}
        codex = {"instructions": "You help", "tools": tools, "input": [{"role": "user", "content": "word " * 9000}]}
        for a, b in ((first, second), (codex, {**codex, "input": [*codex["input"], call, {"type": "function_call_output", "call_id": "1", "output": "x"}]})):
            self.assertEqual(ax.Held.name(a), ax.Held.name(b))
            self.assertEqual(ax.Held.parts(a), ax.Held.parts(b)[:len(ax.Held.parts(a))])
            self.assertAlmostEqual(ax.Held.parts(b)[-1][1], ax.est_prompt(b), delta=30)
        self.assertNotEqual(ax.Held.name(first), ax.Held.name({**first, "messages": [{"role": "user", "content": "Hi"}]}))
        self.assertEqual(ax.Held.name({"input": "Hi"}), ax.Held.name({"input": "Hi"}))

        self.offers(("P", 1, 2, 0.1))
        engine = self.app.engine
        handler = types.SimpleNamespace(engine=engine)
        config = lambda body: ax.Handler.config_for(handler, body)
        engine.cfg = ax.clean_config({"model": "m/x", "budget_month": 1000})
        self.assertNotIn("cache", config(first))   # off until chosen
        engine.cfg["proxy_cache"] = True
        self.assertEqual((config(first)["cache"]["ahead"], config({"messages": []})["cache"]["ahead"]), (4, 0))
        self.assertNotIn("cache", ax.AppHandler.config_for(handler, dict(first)))   # nothing changes for ordinary chats

        def plan(body, model="m/x", **known):
            cfg = {**config(body), "model": model, "offers": engine.providers("m/x")}
            return engine.plan(cfg, body, 100, 100, set()) and {k: body.get(k) for k in ("session_id", "cache_control")}
        self.assertEqual(plan({**codex}), {"session_id": ax.Held.name(codex), "cache_control": None})
        self.assertEqual(plan({**codex, "prompt_cache_key": "own"})["session_id"], None)
        self.assertEqual(plan({**codex, "session_id": "own"})["session_id"], "own")
        self.assertEqual(plan({**codex}, "anthropic/x")["cache_control"], {"type": "ephemeral"})
        self.assertEqual(plan({**first}, "anthropic/x")["cache_control"], None)   # it has marks of its own, and there may be only four
        self.assertEqual(plan({"input": "Hi"}, "anthropic/x")["cache_control"], None)   # there may be no next request

        # Codex's format names the provider only at the end, and the app doesn't see what we have asked for
        up = ax.Upstream({}, "k", ax.Responses, {"X-OpenRouter-Metadata": "enabled"})
        about = {"endpoints": {"available": [{"provider": "A", "selected": False}, {"provider": "B", "selected": True}]}}
        usage = {"input_tokens": 5, "output_tokens": 1, "is_byok": True}
        up._got({"type": "response.completed", "response": {"usage": usage, "openrouter_metadata": about}})
        self.assertEqual((up.provider, up.usage["is_byok"], up.events.get()["response"]), ("B", True, {"usage": usage}))
        up._got({"output": [], "openrouter_metadata": {**about, "attempts": [{"provider": "B", "status": 429}, {"provider": "A", "status": 200}]}})
        self.assertEqual((up.provider, up.events.get()), ("A", {"output": []}))

    def test_smart_summarizing(self):
        chat = self.terminal()
        notes = "<agent_notes>\nGoal: read them all\nDone: 0-3\nNext: read the others\n</agent_notes>\nGoing on"
        chat.command("/smart on")
        out = self.long_task(chat, [("one",), ("two",), ("three",), (notes,), ("five",)])
        self.assertIn("The agent has written notes in place of 2 earlier steps.", out)
        self.assertNotIn("agent_notes", out)
        asked = [i for i, body in enumerate(seen) if body["messages"][-1]["content"] == ax.NOTES_ASK]
        self.assertEqual(asked[0], 3)
        after = seen[4]["messages"]
        self.assertEqual([m["role"] for m in after], ["system", "user", "assistant", "tool", "tool", "assistant", "tool", "tool"])
        self.assertTrue(all(words in after[1]["content"] for words in ("read them all", ax.NOTES_HEAD, "Next: read the others")))
        self.assertTrue("file1" not in json.dumps(after) and "file2" in after[3]["content"] and "file3" in after[6]["content"])
        self.assertNotIn(ax.NOTES_LINE, json.dumps(after[1:]))
        whole = ax.model_messages(chat.chat["messages"], "m/x")   # with the setting off the conversation is whole again
        self.assertEqual(len(whole), 1 + 3 * 5 + 1)
        self.assertNotIn("Next: read the others", json.dumps(whole))

    def test_bad_notes_change_nothing(self):
        chat = self.terminal()
        chat.command("/smart on")
        self.long_task(chat, [("one",), ("two",), ("three",), ("no notes here",), ("five",)])
        self.assertIn(ax.NOTES_LINE, json.dumps(seen[-1]["messages"][1:]))
        self.assertIn("file0", json.dumps(seen[-1]["messages"]))
        self.assertFalse([m for m in chat.chat["messages"] if m["role"] == "compact"])

    def test_notes_alone_do_not_end_the_task(self):
        chat = self.terminal()
        chat.command("/smart on")
        for n in range(4):
            (self.dir / "work" / f"{n}.txt").write_text(f"file{n} " * 3000)
        read = [("", [("read_file", {"path": f"{n}.txt"})] * 2) for n in range(4)]
        script[:] = [*read[:3], ("<agent_notes>Goal: read four files. Next: read the fourth</agent_notes>", []), read[3], ("All done", [])]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(chat.send("read"))
        self.assertIn("All done", out.getvalue())
        self.assertEqual((script, len([m for m in chat.chat["messages"] if m.get("own")])), ([], 1))

    def test_notes_are_taken_out_of_any_pieces(self):
        def through(text, size, asked, called=False):
            out = ax.NotesOut(asked)
            return "".join(out.feed(text[i:i + size]) for i in range(0, len(text), size)) + out.finish(called), out.text
        notes, about = "<agent_notes>\na < b\n</agent_notes>", "The tag `<agent_notes>` begins them and `</agent_notes>` ends them"
        for size in (1, 5, 100):
            self.assertEqual(through(f"Hi <b> {notes}\nGo on, {about} <agent", size, True), (f"Hi <b> \nGo on, {about} <agent", "\na < b\n"))
            self.assertEqual(through(f"\n{notes}\nGo on", size, False), ("\n\nGo on", "\na < b\n"))
            self.assertEqual(through(about, size, False), (about, ""))   # an answer about the tags stays whole
            self.assertEqual(through("<agent_notes>the reply", size, False), ("the reply", ""))
            self.assertEqual(through("<agent_notes>half", size, True), ("", "half"))

    def test_unfinished_notes_do_not_end_the_task(self):
        chat = self.terminal()
        chat.command("/smart on")
        for n in range(4):
            (self.dir / "work" / f"{n}.txt").write_text(f"file{n} " * 3000)
        read = [("", [("read_file", {"path": f"{n}.txt"})] * 2) for n in range(4)]
        script[:] = [*read[:3], ("<agent_notes>Goal: read four files. Next: read the", []), read[3], ("All done", [])]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertTrue(chat.send("read"))
        self.assertIn("All done", out.getvalue())
        self.assertNotIn("Goal: read four", out.getvalue())

    def test_compacting_takes_the_notes_along(self):
        chat = self.terminal()
        chat.command("/smart on")
        self.long_task(chat, [("one",), ("two",), ("three",), ("<agent_notes>\nGoal: read them all\nDone: 0-3\nNext: others\n</agent_notes>",), ("five",)])
        seen.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            chat.command("/compact")
        text = seen[-1]["messages"][-1]["content"]
        self.assertTrue("Done: 0-3" in text and "file0" not in text)
        chat.chat["mode"] = "chat"   # an ordinary chat knows nothing about the notes
        run = ax.Run(self.app, chat.chat, compact=True)
        run.prepare()
        self.assertFalse(run.notes)

    def test_speeds_are_those_of_the_cheapest_provider(self):
        def offer(name, prompt, answer, **more):
            return {"provider_name": name, "tag": name.lower(), "status": 0, "supported_parameters": ["tools"],
                    "pricing": {"prompt": str(prompt), "completion": str(answer)}, **more}
        listed = {"provider_name": "Listed", "tag": "listed", "status": 0, "pricing": MODEL["pricing"], "supported_parameters": ["tools"]}
        p, a = (float(MODEL["pricing"][k]) for k in ("prompt", "completion"))
        found = [listed, offer("Down", p / 9, a / 9, status=-2), offer("Batch", p / 9, a / 9, service_tier="priority"),
                 offer("Plain", p / 4, a / 4, supported_parameters=[]), offer("Cheap", p / 2, a / 2)]
        engine, text = self.app.engine, {"input_modalities": ["text"], "output_modalities": ["text"]}
        data = gzip.compress(json.dumps({"data": {"endpoints": found}}).encode())
        answer = lambda *a, **k: contextlib.nullcontext(types.SimpleNamespace(read=lambda: data, headers={"Content-Encoding": "gzip"}))
        engine.offers.clear()
        with mock.patch.object(ax.urllib.request, "urlopen", answer):
            prices = self.app.do_offers({"ids": [MODEL["id"], "no/such", 5]})["prices"]
            self.assertEqual(prices, {MODEL["id"]: [p / 4, a / 4, p / 2, a / 2]})   # an agent needs tools
            (_, read, write), = cli.pick_models([{**MODEL, "architecture": text}], 10, 24, agent=True, best=prices)
            self.assertEqual((read, write), ax.budget_speeds(MODEL, 10, 24, [p / 2, a / 2]))
            self.assertEqual(engine.pay(MODEL["id"], 10), (p, a))   # an unknown provider still counts at the price of the list
        engine.offers.clear()
        with mock.patch.object(ax.urllib.request, "urlopen", side_effect=OSError("offline")):
            self.assertEqual(self.app.do_offers({"ids": [MODEL["id"]]})["prices"], {})
        engine.offers.clear()

    def test_agent_shows_errors(self):
        chat = self.terminal()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(cli.Failure, "bad key"):
            chat.send("fail")


if __name__ == "__main__":
    unittest.main()
