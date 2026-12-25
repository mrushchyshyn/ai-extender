"""AI Extender — a local OpenRouter proxy that stretches a model's work over time.

Run:     python ai_extender.py      (only Python 3.9+ is needed, no third-party modules)
         --no-window  opens no window, only prints the address
Files:   keep index.html next to this file, it is the program's interface
Client:  base_url = http://127.0.0.1:8787/v1,  any string works as the client's key.

How one request works (each budget processes one at a time, the rest wait in its queue):
  1. "Reading": the proxy waits  prompt_tokens / read_tps  seconds.
     Parallel mode: the prompt goes to the model at once and the answer is buffered.
  2. "Answering": the proxy delivers the answer no faster than write_tps.
  3. The model usually finishes long before the delivery does. From then on the real tokens
     and cost are known, and the rest of the answer is paced by them instead of the estimate.
     Only a difference that couldn't be evened out this way delays the next request.

Budget speeds (recalculated whenever the prices change): every second of work may cost at most
  r = budget / (31 days * hours per day * 3600),
so read_tps = r / input_price and write_tps = r / output_price. At these speeds
the cost doesn't depend on the ratio of prompt length to answer length.
"""
import codecs
import collections
import copy
import hmac
import json
import math
import os
import queue
import re
import secrets
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

VERSION = "1.0.0"
FROZEN = getattr(sys, "frozen", False)   # the compiled program: its data is kept next to the .exe
HERE = Path(sys.executable if FROZEN else __file__).resolve().parent
CONFIG_FILE = HERE / "ai_extender_config.json"
USAGE_FILE = HERE / "ai_extender_usage.json"
CHATS_FILE = HERE / "ai_extender_chats.json"
SESSION_FILE = HERE / "ai_extender_session.json"   # the address of the running copy
HTML_FILE = Path(getattr(sys, "_MEIPASS", HERE)) / "index.html"   # packed inside the compiled program
API = "https://openrouter.ai/api/v1"

DAYS = 31            # the longest month, so the budget lasts in any month
PRICES_EVERY = 1800  # seconds between checks for new prices
PING_EVERY = 10      # seconds of silence before the client gets a keep-alive
MAX_BODY = 64 * 1024 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost", "host.docker.internal"}

DEFAULTS = {
    "api_key": "",
    "model": "",
    "read_tps": 50.0,            # 0 = unlimited
    "write_tps": 10.0,           # 0 = unlimited
    "hours_per_day": 24.0,
    "budget_month": 0.0,         # 0 = no limit
    "parallel_read": True,
    "auto_speed": True,          # calculate both speeds from the budget and the model's current price
    "port": 8787,
}


# ───────────────────────────── config ─────────────────────────────

def key_ok(key):
    """The key is filled in and isn't the placeholder from the HTML page."""
    return bool(key) and key != "PASTE_KEY_HERE" and key.isascii() and key.isprintable() and " " not in key


def clean_config(raw):
    """Validates a config dict; raises ValueError with a readable message."""
    if not isinstance(raw, dict):
        raise ValueError("The config must be a JSON object.")
    cfg = dict(DEFAULTS)
    for name in ("api_key", "model"):
        cfg[name] = str(raw.get(name) or "").strip()
    limits = {
        "read_tps": (0, 1e9, "Reading speed"),
        "write_tps": (0, 1e9, "Answer speed"),
        "hours_per_day": (0.1, 24, "Hours per day"),
        "budget_month": (0, 1e9, "Budget"),
        "port": (1, 65535, "Port"),
    }
    for name, (low, high, title) in limits.items():
        try:
            value = float(str(raw.get(name, DEFAULTS[name])).strip().replace(",", "."))
        except ValueError:
            raise ValueError(f"{title}: enter a number.") from None
        if not low <= value <= high:  # catches NaN too
            raise ValueError(f"{title}: must be from {low:g} to {high:g}.")
        cfg[name] = int(value) if isinstance(DEFAULTS[name], int) else value
    for name in ("parallel_read", "auto_speed"):
        cfg[name] = raw.get(name, DEFAULTS[name])
        if not isinstance(cfg[name], bool):
            raise ValueError(f"{name} must be true or false.")
    return cfg


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ───────────────────────────── calculations ─────────────────────────────

def price(model, name):
    try:
        return float(model["pricing"].get(name) or 0)
    except (TypeError, ValueError):
        return 0.0


def month_seconds(hours):
    return DAYS * hours * 3600


def floor_sig(x):
    """Rounds down to 3 significant digits, like the page does."""
    if x <= 0:
        return 0.0
    exp = 2 - math.floor(math.log10(x))
    return float(f"{math.floor(x * 10 ** exp) / 10 ** exp:.3g}") if exp >= 0 else float(math.floor(x / 10 ** -exp) * 10 ** -exp)


def budget_speeds(model, budget, hours):
    """The top (read_tps, write_tps) for this budget, or None if there is no budget or price."""
    if not model or not budget:
        return None
    pay = [price(model, "prompt"), price(model, "completion")]
    if min(pay) < 0:
        return None
    return tuple(floor_sig(budget / month_seconds(hours) / p) if p else 0.0 for p in pay)


def profile_key(cfg):
    return f"{float(cfg['budget_month'])}-{float(cfg['hours_per_day'])}"


def request_seconds(read_tps, write_tps, prompt, answer):
    return (prompt / read_tps if read_tps else 0) + (answer / write_tps if write_tps else 0)


def est_tokens(text):
    """Rough estimate: ~4 Latin or ~2.2 Cyrillic characters per token."""
    if not text:
        return 0
    latin = len(text.encode("ascii", "ignore"))
    return max(1.0, latin / 4 + (len(text) - latin) / 2.2)


NOT_TEXT = {"type", "role", "id", "call_id", "tool_use_id", "cache_control", "signature", "encrypted_content"}
MEDIA = {"image_url", "input_audio", "file", "video_url", "image", "document", "input_image", "input_file"}


def est_prompt(body):
    def walk(x):
        if isinstance(x, str):
            return est_tokens(x)
        if isinstance(x, list):
            return sum(map(walk, x))
        if isinstance(x, dict):
            if x.get("type") in MEDIA:
                return 1000  # base64 must not be counted as text
            return sum(walk(v) for k, v in x.items() if k not in NOT_TEXT)
        return 0
    messages = body.get("messages") or body.get("input") or []
    tools = body.get("tools")
    return (walk(messages) + (4 * len(messages) if isinstance(messages, list) else 0)
            + walk(body.get("system")) + walk(body.get("instructions"))
            + (est_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0))


# ───────────────────────────── API formats ─────────────────────────────

def message_text(msg):
    """All billable text in a delta or message: answer, reasoning, function calls."""
    if not isinstance(msg, dict):
        return ""
    parts = [msg.get("content"), msg.get("reasoning")]
    for call in msg.get("tool_calls") or []:
        fn = call.get("function") or {}
        parts += [fn.get("name"), fn.get("arguments")]
    return "".join(p for p in parts if isinstance(p, str))


def split_text(text):
    return re.findall(r"\s*\S{1,12}|\s+", text)


class Chat:
    """OpenAI Chat Completions: OpenCode, our own chat and most other programs."""
    path, needs, extra = "/chat/completions", "messages", {"usage": {"include": True}}
    ping = b": AI Extender\n\n"
    done = b"data: [DONE]\n\n"
    last = ()             # events that end the answer; this format ends with [DONE] instead

    @staticmethod
    def pack(obj):
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    @staticmethod
    def error(e, started):
        return e.body

    @staticmethod
    def text(obj):
        return "".join(message_text(c.get("delta") or c.get("message")) for c in obj.get("choices") or [])

    @staticmethod
    def thinks(obj):
        return any((c.get("delta") or c.get("message") or {}).get("reasoning") for c in obj.get("choices") or [])

    @staticmethod
    def usage(obj, before):
        return obj.get("usage") or before

    @staticmethod
    def split(obj):
        """Splits a large piece of text into words so a slow answer flows evenly."""
        choices = obj.get("choices") or []
        delta = (choices[0].get("delta") or {}) if len(choices) == 1 else {}
        text = delta.get("content")
        if not isinstance(text, str) or len(text) < 9 or message_text(delta) != text:
            return [obj]
        words = split_text(text)
        pieces = []
        for i, word in enumerate(words):
            piece = copy.deepcopy(obj)
            piece["choices"][0]["delta"]["content"] = word
            if i < len(words) - 1:
                piece.pop("usage", None)
                piece["choices"][0]["finish_reason"] = None
            pieces.append(piece)
        return pieces


class Events(Chat):
    """What the two formats with named events have in common."""
    extra, done = {}, b""

    @staticmethod
    def pack(obj):
        return b"event: " + str(obj.get("type", "message")).encode() + b"\n" + Chat.pack(obj)

    @staticmethod
    def count(u, tokens_in, details):
        """The token counts under the names of the chat format."""
        return {"prompt_tokens": tokens_in, "completion_tokens": u.get("output_tokens") or 0, "cost": u.get("cost"),
                "completion_tokens_details": details or {}}


class Messages(Events):
    """Anthropic Messages: Claude Code."""
    path, last = "/messages", ("message_stop", "error")
    ping = b'event: ping\ndata: {"type": "ping"}\n\n'

    @staticmethod
    def error(e, started):
        err = e.body["error"]
        return {"type": "error", "error": err if isinstance(err, dict) and "type" in err else {
            "type": {401: "authentication_error", 402: "billing_error", 403: "permission_error", 404: "not_found_error",
                     413: "request_too_large", 429: "rate_limit_error"}.get(
                         e.status, "invalid_request_error" if e.status < 500 else "api_error"),
            "message": str(err.get("message") if isinstance(err, dict) else err)}}

    @staticmethod
    def text(obj):
        def block(b):
            return "".join(v for v in (b.get("text"), b.get("thinking"), b.get("partial_json")) if isinstance(v, str)) \
                + (json.dumps(b["input"]) if b.get("input") else "")
        if isinstance(obj.get("content"), list):          # a whole answer
            return "".join(map(block, obj["content"]))
        return block(obj.get("delta") or obj.get("content_block") or {})

    @staticmethod
    def thinks(obj):
        return bool((obj.get("delta") or {}).get("thinking")) or any(
            b.get("thinking") for b in obj.get("content") or [] if isinstance(b, dict))

    @classmethod
    def usage(cls, obj, before):
        # message_start has the prompt's tokens, message_delta comes at the end; a null adds nothing
        new = (obj.get("message") or obj).get("usage") or {}
        if not new:
            return before
        raw = {**((before or {}).get("raw") or {}), **{k: v for k, v in new.items() if v is not None}}
        cached = [raw.get(k) or 0 for k in ("cache_read_input_tokens", "cache_creation_input_tokens")]
        u = cls.count(raw, (raw.get("input_tokens") or 0) + sum(cached), {
            "reasoning_tokens": (raw.get("output_tokens_details") or {}).get("thinking_tokens")})
        return {**u, "raw": raw, "cached": cached, "partial": obj.get("type") == "message_start"}

    @staticmethod
    def split(obj):
        delta = obj.get("delta") or {}
        name = {"text_delta": "text", "thinking_delta": "thinking"}.get(delta.get("type"))
        if not name or len(delta.get(name) or "") < 9:
            return [obj]
        return [{**obj, "delta": {**delta, name: word}} for word in split_text(delta[name])]


class Responses(Events):
    """OpenAI Responses: Codex."""
    path, needs = "/responses", "input"
    last = ("response.completed", "response.incomplete", "response.failed", "response.done", "error")
    ping = b'event: keepalive\ndata: {"type": "keepalive"}\n\n'

    @staticmethod
    def error(e, started):
        if not started:
            return e.body
        err = e.body["error"]
        message = str(err.get("message") if isinstance(err, dict) else err)
        return {"type": "response.failed", "response": {"object": "response", "status": "failed", "output": [],
                                                        "error": {"code": str(e.status), "message": message}}}

    @staticmethod
    def text(obj):
        if isinstance(obj.get("output"), list):           # a whole answer
            return "".join(v for item in obj["output"] for v in (
                item.get("arguments"), item.get("input"),
                *(p.get("text") for name in ("content", "summary") for p in item.get(name) or [])) if isinstance(v, str))
        return obj["delta"] if isinstance(obj.get("delta"), str) else ""

    @staticmethod
    def thinks(obj):
        return str(obj.get("type")).startswith("response.reasoning") or any(
            i.get("type") == "reasoning" and (i.get("summary") or i.get("content")) for i in obj.get("output") or [])

    @classmethod
    def usage(cls, obj, before):
        u = (obj.get("response") or obj).get("usage")
        if not u:
            return before
        cached = u.get("input_tokens_details") or {}
        return {**cls.count(u, u.get("input_tokens") or 0, u.get("output_tokens_details")),
                "cached": [cached.get("cached_tokens") or 0, cached.get("cache_write_tokens") or 0]}

    @staticmethod
    def split(obj):
        if obj.get("type") not in ("response.output_text.delta", "response.reasoning_text.delta",
                                   "response.reasoning_summary_text.delta") or len(Responses.text(obj)) < 9:
            return [obj]
        return [{**obj, "delta": word} for word in split_text(obj["delta"])]


FORMATS = (Chat, Messages, Responses)


# ───────────────────────────── usage tracking ─────────────────────────────

class Usage:
    """This month's spending and today's working time; survives a restart."""

    def __init__(self, path):
        self.path, self.lock = path, threading.Lock()
        self.data = {"month": "", "cost": 0.0, "in": 0, "out": 0, "requests": 0,
                     "day": "", "busy": 0.0, "profiles": {}}
        try:
            saved = read_json(path)
            self.data.update({k: saved[k] for k in self.data
                              if type(saved.get(k)) in (type(self.data[k]), int)})
        except (OSError, ValueError, AttributeError):
            pass

    def _roll(self):
        month, day = time.strftime("%Y-%m"), time.strftime("%Y-%m-%d")
        if self.data["month"] != month:
            self.data.update({"month": month, "cost": 0.0, "in": 0, "out": 0, "requests": 0})
        if self.data["day"] != day:
            self.data.update({"day": day, "busy": 0.0})
        for p in self.data["profiles"].values():
            p.setdefault("worked", p["total"])   # saved before these counters appeared
            p.setdefault("busy", p["today"])
            if p["month"] != month:
                p.update(month=month, spent=0.0, worked=0.0)
            if p["day"] != day:
                p.update(day=day, today=0.0, busy=0.0)

    def get(self):
        with self.lock:
            self._roll()
            return {**self.data, "profiles": [dict(p) for p in self.data["profiles"].values()]}

    def of(self, cfg):
        """This month's spending and today's busy seconds of the config's profile."""
        with self.lock:
            self._roll()
            p = self.data["profiles"].get(profile_key(cfg))
            return (p["spent"], p["busy"]) if p else (0.0, 0.0)

    def add(self, cost, tokens_in, tokens_out, busy, cfg, worked):
        """worked: seconds from the start of the request to the end of its answer."""
        with self.lock:
            self._roll()
            d = self.data
            d["cost"] += cost
            d["in"] += round(tokens_in)
            d["out"] += round(tokens_out)
            d["requests"] += 1
            d["busy"] += busy
            budget, hours = float(cfg["budget_month"]), float(cfg["hours_per_day"])
            p = d["profiles"].setdefault(profile_key(cfg), {
                "budget": budget, "hours": hours, "month": d["month"], "spent": 0.0,
                "worked": 0.0, "day": d["day"], "today": 0.0, "busy": 0.0, "total": 0.0})
            p["spent"] += cost
            p["busy"] += busy
            p["today"] += worked
            p["worked"] += worked
            p["total"] += worked
            write_json(self.path, d)


# ───────────────────────────── proxy ─────────────────────────────

class ClientGone(Exception):
    pass


class ProxyStopped(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, message, body=None):
        super().__init__(message)
        self.status = status
        self.body = body if isinstance(body, dict) and "error" in body else {
            "error": {"message": message, "code": status}}


class Upstream(threading.Thread):
    """A background request to OpenRouter. Puts results in the events queue."""

    def __init__(self, body, key, form=Chat, headers=None):
        super().__init__(daemon=True)
        self.form, self.headers = form, headers or {}
        self.body, self.key, self.streaming = body, key, bool(body.get("stream"))
        self.events = queue.Queue()
        self.cancel = threading.Event()
        self.error = None       # ApiError
        self.usage = None       # known when the model has finished
        self.early = None       # a part of it known from the start
        self.thinks = False     # the model shows its reasoning
        self.answer_est = 0.0   # estimate of the tokens generated so far
        self.accepted = False   # the model has started, so the request is billable

    def run(self):
        try:
            req = urllib.request.Request(
                API + self.form.path, json.dumps(self.body).encode(),
                {**self.headers, "Authorization": "Bearer " + self.key, "Content-Type": "application/json",
                 "X-Title": "AI Extender"})
            with urllib.request.urlopen(req, timeout=600) as resp:
                self.accepted = True
                if self.streaming:
                    self._read_stream(resp)
                else:
                    self._got(json.loads(resp.read()))
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
                body = json.loads(raw)
            except (OSError, ValueError):
                body = None
            self.error = ApiError(e.code, f"OpenRouter: HTTP {e.code}", body)
        except Exception as e:  # network, TLS, dropped connection, broken JSON
            self.error = ApiError(502, f"No response from OpenRouter: {e}")
        self.events.put(None)

    def _read_stream(self, resp):
        for line in resp:
            if self.cancel.is_set():
                return
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return
            obj = json.loads(data)
            self._got(obj)
            if obj.get("type") in self.form.last:
                return
        raise ConnectionError("the connection dropped in the middle of the answer")

    def _got(self, obj):
        usage = self.form.usage(obj, self.usage or self.early)
        if usage and usage.get("partial"):
            self.early = usage      # only the prompt is counted so far
        else:
            self.usage = usage if usage is not self.early else self.usage
        self.answer_est += est_tokens(self.form.text(obj))
        self.thinks = self.thinks or self.form.thinks(obj)
        self.events.put(obj)

    def visible_ratio(self):
        """Real tokens per estimated one, without reasoning that was billed but never shown."""
        u = self.usage or {}
        real = u.get("completion_tokens") or 0
        if not self.thinks:
            real -= (u.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        return real / self.answer_est if real > 0 and self.answer_est else 1.0


class Lane:
    """The queue of one profile: a busy or paused profile doesn't hold up the others."""

    def __init__(self):
        self.line = collections.deque()   # [0] is the request being served
        self.free_at = 0.0                # when the next request may start


class Engine:
    def __init__(self, cfg, usage, log=print):
        self.cfg, self.usage, self.log = cfg, usage, log
        self.prices = {}              # model id -> model object
        self.state = "stopped"
        self.cond = threading.Condition()
        self.lanes = collections.defaultdict(Lane)   # profile key -> its queue
        self.server = None
        self.stopped = threading.Event()

    def listen(self, port, handler, **extra):
        """Starts a local server. Returns it and the event that ends its requests."""
        stopped = threading.Event()
        bound = type("Bound", (handler,), {"engine": self, "stopped": stopped, **extra})
        server = Server(("127.0.0.1", port), bound)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, stopped

    def queued(self):
        """How many requests are being served and how many wait behind them."""
        with self.cond:
            sizes = [len(lane.line) for lane in self.lanes.values() if lane.line]
        return len(sizes), sum(sizes) - len(sizes)

    def start(self):
        self.server, self.stopped = self.listen(self.cfg["port"], Handler)
        self.state = "waiting for requests"
        self.log(f"Proxy started: http://127.0.0.1:{self.cfg['port']}/v1")

    def stop(self):
        if self.server:
            self.stopped.set()
            self.server.shutdown()
            self.server.server_close()
            self.server = None
            self.state = "stopped"
            self.log("Proxy stopped")

    def check_limits(self, cfg):
        spent, busy = self.usage.of(cfg)
        if cfg["budget_month"] and spent >= cfg["budget_month"]:
            raise ApiError(402, f"AI Extender: the monthly budget of ${cfg['budget_month']:g} is used up.")
        if cfg["hours_per_day"] < 24 and busy >= cfg["hours_per_day"] * 3600:
            raise ApiError(429, f"AI Extender: the daily limit of {cfg['hours_per_day']:g} h is used up.")

    def bill(self, cfg, up, prompt_est):
        """Tokens in, tokens out, cost and how many seconds of the budget they take."""
        u = up.usage or {"prompt_tokens": (up.early or {}).get("prompt_tokens"), "cached": (up.early or {}).get("cached")}
        tokens_in = u.get("prompt_tokens") or prompt_est
        tokens_out = u.get("completion_tokens") or up.answer_est
        cost = u.get("cost")
        if cost is None:
            m = self.prices.get(cfg["model"], {"pricing": {}})
            cost = tokens_in * price(m, "prompt") + tokens_out * price(m, "completion")
            for count, name in zip(u.get("cached") or (), ("input_cache_read", "input_cache_write")):
                if price(m, name):  # a repeated prompt has its own price
                    cost += count * (price(m, name) - price(m, "prompt"))
        hold = request_seconds(cfg["read_tps"], cfg["write_tps"], tokens_in, tokens_out)
        if cfg["budget_month"]:  # the real cost: dearer provider, long context, plugins
            hold = max(hold, cost * month_seconds(cfg["hours_per_day"]) / cfg["budget_month"])
        return tokens_in, tokens_out, cost, hold

    def settle(self, cfg, up, prompt_est, started):
        """Records the request. Returns the earliest moment the next one may start."""
        if not up or not up.accepted:
            return 0.0
        tokens_in, tokens_out, cost, hold = self.bill(cfg, up, prompt_est)
        worked = time.monotonic() - started
        hold = max(hold, worked)
        try:
            self.usage.add(cost, tokens_in, tokens_out, hold, cfg, worked)
        except OSError as e:
            self.log(f"Couldn't save usage: {e}")
        self.log(f"Done: {tokens_in:.0f} in / {tokens_out:.0f} out tokens, ${cost:.6f}, {hold:.0f} s")
        return started + hold


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    # On Windows SO_REUSEADDR would let two programs take the same port
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        pass  # connections dropped by the client are routine


class Handler(BaseHTTPRequestHandler):
    engine = None
    show_tokens = False   # adds the token count to every piece, for the speed shown on our page
    stopped = None
    form = Chat           # the API format of the current request
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    # ── helpers ──

    def allowed(self):
        """Stops other websites in the browser from spending money through the local port."""
        origin = self.headers.get("Origin")
        host = urlsplit("//" + self.headers.get("Host", "")).hostname
        return host in LOCAL_HOSTS and (not origin or urlsplit(origin).hostname in LOCAL_HOSTS)

    def head(self, status, ctype, length=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        if self.headers.get("Origin") and self.allowed():
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Access-Control-Allow-Headers", "*, Authorization")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.head(status, "application/json; charset=utf-8", len(data))
        self.wfile.write(data)

    def write(self, data):
        """Writes to the response body; sends the 200 headers with the first data."""
        try:
            if not self.committed:
                self.committed = True
                self.head(200, "text/event-stream; charset=utf-8" if self.streaming
                          else "application/json; charset=utf-8")
            self.wfile.write(data)
            self.wfile.flush()
        except OSError:
            raise ClientGone from None
        self.last_write = time.monotonic()

    def send_event(self, obj):
        self.write(self.form.pack(obj))

    def tick(self):
        """Called during any wait."""
        if self.stopped.is_set():
            raise ProxyStopped
        try:
            if select.select([self.connection], [], [], 0)[0] \
                    and not self.connection.recv(1, socket.MSG_PEEK):
                raise ClientGone
        except (OSError, ValueError):
            raise ClientGone from None
        if time.monotonic() - self.last_write > PING_EVERY:
            # An empty event or a space before JSON: clients ignore it but don't time out
            self.write(self.form.ping if self.streaming else b" ")

    def sleep_until(self, moment, up=None):
        while (left := moment - time.monotonic()) > 0:
            if up and up.error and not up.accepted:
                raise up.error
            if left > 0.05:
                self.tick()
            time.sleep(min(left, 0.2))

    # ── routes ──

    def do_OPTIONS(self):
        self.head(204 if self.allowed() else 403, "text/plain", 0)

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {"error": {"message": "Only local clients are allowed", "code": 403}})
        if urlsplit(self.path).path.rstrip("/").endswith("/models"):
            return self.reply(200, {"object": "list", "data": [
                {"id": self.engine.cfg["model"], "object": "model", "created": 0, "owned_by": "openrouter"}]})
        self.reply(200, {"status": self.engine.state, "queue": sum(self.engine.queued())})

    def do_POST(self):
        self.committed, self.streaming, self.last_write = False, False, time.monotonic()
        try:
            self.chat()
        except ApiError as e:
            self.engine.log(f"Error {e.status}: {e.body['error']}")
            try:
                if not self.committed:
                    self.reply(e.status, self.form.error(e, False))
                elif self.streaming:
                    self.send_event(self.form.error(e, True))
                else:
                    self.write(json.dumps(self.form.error(e, False)).encode())
            except (ClientGone, OSError):
                pass
        except ClientGone:
            self.engine.log("The client disconnected")
        except ProxyStopped:
            self.close_connection = True

    def chat(self):
        if not self.allowed():
            raise ApiError(403, "Only local clients are allowed")
        path = urlsplit(self.path).path.rstrip("/")
        counting = path.endswith("/messages/count_tokens")
        form = Messages if counting else next((f for f in FORMATS if path.endswith(f.path)), None)
        if not form:
            raise ApiError(404, "Only POST /v1/chat/completions, /v1/messages and /v1/responses are supported")
        self.form = form
        try:
            length = int(self.headers["Content-Length"])
        except (TypeError, ValueError):
            raise ApiError(411, "A Content-Length header is required") from None
        if not 0 <= length <= MAX_BODY:
            raise ApiError(413, "The request is too large")
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(
                body.get(form.needs), (list, str) if form is Responses else list):
            raise ApiError(400, f"Expected a JSON object with {form.needs}")
        if counting:
            return self.reply(200, {"input_tokens": round(est_prompt(body))})
        self.streaming = bool(body.get("stream"))

        engine, me, cfg = self.engine, object(), self.config_for(body)
        with engine.cond:
            lane = engine.lanes[profile_key(cfg)]
            lane.line.append(me)
        try:
            while True:
                with engine.cond:
                    first = lane.line[0] is me
                    pause = lane.free_at - time.monotonic()
                    if first and pause <= 0:
                        break
                    engine.cond.wait(0.2 if not first else min(0.2, pause))
                if first:
                    engine.state = "keeping to the budget"
                self.tick()
            self.serve(body, cfg, lane)
        finally:
            with engine.cond:
                lane.line.remove(me)
                if not any(other.line for other in engine.lanes.values()):
                    engine.state = "waiting for requests" if engine.server else "stopped"
                engine.cond.notify_all()

    def config_for(self, body):
        """Which model, budget and speeds the request gets."""
        return dict(self.engine.cfg)

    def serve(self, body, cfg, lane):
        """Serves one request and sets when the next one may start."""
        engine = self.engine
        engine.check_limits(cfg)
        # The model always comes from the config: the speeds were set for its price
        for name in ("models", "route"):
            body.pop(name, None)
        body.update(self.form.extra, model=cfg["model"])

        started = time.monotonic()
        prompt_est = est_prompt(body)
        read_done = started + (prompt_est / cfg["read_tps"] if cfg["read_tps"] else 0)
        up = None
        try:
            engine.state = f"reading the prompt (~{prompt_est:.0f} tokens)"
            engine.log(f"Request: ~{prompt_est:.0f} tokens, reading for {read_done - started:.0f} s")
            if not cfg["parallel_read"]:
                self.sleep_until(read_done)
            up = Upstream(body, cfg["api_key"], self.form, {
                k: self.headers[k] for k in ("anthropic-version", "anthropic-beta") if self.headers.get(k)})
            up.start()
            self.sleep_until(read_done, up)
            engine.state = "answering"
            self.deliver(up, cfg, prompt_est, started, read_done)
        except (ClientGone, ProxyStopped):
            if up:
                # Streaming can be cancelled; OpenRouter finishes and bills a regular request
                if up.streaming:
                    up.cancel.set()
                engine.state = "finishing a cancelled request"
                up.join(30 if up.streaming else None)
                up.accepted = up.accepted or up.is_alive()  # unknown, so treat it as billable
            raise
        finally:
            # Usage must be recorded even when the request ended with an exception
            free_at = engine.settle(cfg, up, prompt_est, started)
            with engine.cond:
                lane.free_at = max(lane.free_at, free_at)

    def deliver(self, up, cfg, prompt_est, started, due):
        tps, sent, end = cfg["write_tps"], 0.0, None
        while True:
            try:
                obj = up.events.get(timeout=0.2)
            except queue.Empty:
                self.tick()
                continue
            if obj is None:
                break
            if self.streaming:
                whole = self.form.text(obj)
                per_char = est_tokens(whole) / max(len(whole), 1)
                for piece in self.form.split(obj) if tps else [obj]:
                    self.sleep_until(due)
                    tokens = per_char * len(self.form.text(piece))
                    self.send_event({**piece, "shown_tokens": tokens * up.visible_ratio()} if self.show_tokens else piece)
                    if tps:
                        now = time.monotonic()
                        wait = tokens / tps
                        if up.usage:  # the model has finished: aim to end exactly on budget
                            if end is None:
                                _, real, _, hold = self.engine.bill(cfg, up, prompt_est)
                                end = started + hold
                            wait *= real / max(up.answer_est, 1)
                            left = max(up.answer_est - sent, tokens, 1)
                            wait = max(wait, min(2 * wait, tokens / left * (end - now)))
                        sent += tokens
                        due = max(due, now - 0.1) + wait  # sleeps overshoot a little: catch up
            else:
                tokens = (up.usage or {}).get("completion_tokens") or up.answer_est
                due += tokens / tps if tps else 0
                if tps and up.usage:
                    due = max(due, started + self.engine.bill(cfg, up, prompt_est)[3])
                self.sleep_until(due)
                self.write(json.dumps(obj).encode())
        if up.error:
            raise up.error
        if self.streaming:
            self.sleep_until(due)
            self.write(self.form.done)


# ───────────────────────────── files and terminal ─────────────────────────────

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".idea", ".vscode"}
MAX_FILES, MAX_READ, MAX_OUTPUT = 500, 200_000, 200_000
RUNNERS = {".py": None, ".js": ["node"], ".sh": ["bash"], ".ps1": ["powershell", "-NoProfile", "-File"],
           ".bat": ["cmd", "/c"], ".cmd": ["cmd", "/c"]}


def inside(folder, path):
    """The full path of a file in the folder; refuses anything that leads outside it."""
    root = Path(folder).resolve()
    if not isinstance(path, str) or not path.strip() or ":" in path or "\0" in path:
        raise ApiError(400, "This file name can't be used.")
    full = (root / path).resolve()
    if root not in full.parents:
        raise ApiError(400, "The file must be inside the attached folder.")
    return full


def list_files(folder):
    """Folders first, then files; paths use forward slashes. Returns (items, whether some were left out)."""
    root, items = Path(folder), []
    if not root.is_dir():
        raise ApiError(404, "The folder no longer exists. Attach another one.")
    for base, dirs, files in os.walk(root):
        dirs[:] = sorted((d for d in dirs if d not in SKIP_DIRS), key=str.lower)
        rel = Path(base).relative_to(root)
        for names, is_dir in ((dirs, True), (sorted(files, key=str.lower), False)):
            items += [{"path": (rel / n).as_posix(), "dir": is_dir} for n in names]
        if len(items) > MAX_FILES:
            return items[:MAX_FILES], True
    return items, False


def read_file(folder, path):
    path = inside(folder, path)
    if path.is_file() and path.stat().st_size > MAX_READ:
        raise ApiError(413, "The file is too large to add to a message.")
    try:
        return path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError(415, "This isn't a text file.") from None


def save_file(folder, path, content, overwrite=False):
    """Returns the path inside the folder. An existing file is replaced only with overwrite."""
    path = inside(folder, path)
    if path.is_dir():
        raise ApiError(400, "A folder with this name already exists.")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "w" if overwrite else "x", encoding="utf-8", newline="") as f:
            f.write(content)
    except FileExistsError:
        raise ApiError(409, "This file already exists.") from None
    return path.relative_to(Path(folder).resolve()).as_posix()


class Terminal:
    """Runs one program at a time and keeps its output."""

    def __init__(self):
        self.lock, self.proc = threading.Lock(), None
        self.text, self.dropped = "", 0   # the kept end of the output and the length of what was cut

    def write(self, text):
        with self.lock:
            self.text += text
            extra = len(self.text) - MAX_OUTPUT
            if extra > 0:
                self.text, self.dropped = self.text[extra:], self.dropped + extra

    def read(self, since):
        running = self.running()  # checked first, so the last output is never missed
        with self.lock:
            return {"text": self.text[max(0, since - self.dropped):], "next": self.dropped + len(self.text),
                    "running": running}

    def running(self):
        return self.proc is not None

    def start(self, command, folder, title):
        with self.lock:
            if self.proc:
                raise ApiError(409, "Another program is still running. Stop it first.")
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
            windows = os.name == "nt"
            shell = isinstance(command, str)
            if shell and windows:
                command = "chcp 65001>nul & " + command
            try:
                self.proc = subprocess.Popen(
                    command, cwd=folder, shell=shell, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, start_new_session=not windows,
                    creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)
            except OSError as e:
                raise ApiError(400, f"Couldn't start it: {e}") from None
            proc = self.proc
        self.write(f"> {title}\n")
        threading.Thread(target=self._pump, args=(proc,), daemon=True).start()

    def _pump(self, proc):
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while chunk := proc.stdout.read1(8192):
            self.write(decoder.decode(chunk).replace("\r\n", "\n"))
        code = proc.wait()
        self.write(f"\n[finished with code {code}]\n")
        self.proc = None

    def send(self, line):
        proc = self.proc
        if proc:
            try:
                proc.stdin.write((line + "\n").encode())
                proc.stdin.flush()
                self.write(line + "\n")
            except OSError:
                pass  # it has just finished

    def stop(self):
        proc = self.proc
        if not proc:
            return
        try:  # the whole tree: a shell command may have started other programs
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass


# ───────────────────────────── interface ─────────────────────────────

def pick_folder(answer):
    """Shows the system folder dialog and writes the choice to a file. Runs in a process of its own."""
    import tkinter
    import tkinter.filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    folder = tkinter.filedialog.askdirectory(parent=root, title="Folder for this chat", mustexist=True)
    Path(answer).write_text(folder or "", encoding="utf-8")


def leave_bundle():
    """Lets programs started from the compiled one use their own libraries, not the packed ones."""
    for name in [n for n in os.environ if n in ("TCL_LIBRARY", "TK_LIBRARY") or n.startswith(("_PYI", "_MEI"))]:
        del os.environ[name]
    if os.name == "nt":
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
        return
    for name in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        before = os.environ.pop(name + "_ORIG", None)
        os.environ.pop(name, None)
        if before:
            os.environ[name] = before
    if not Path(ssl.get_default_verify_paths().openssl_cafile).exists():   # the path is from the build machine
        for file in ("/etc/ssl/cert.pem", "/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
            if Path(file).exists():
                os.environ["SSL_CERT_FILE"] = file
                break


def console_python():
    """python.exe even when the program itself was started with pythonw.exe."""
    if FROZEN:   # the Python installed on this computer, if there is one
        return next(filter(None, map(shutil.which, ("py", "python3", "python") if os.name == "nt" else ("python3", "python"))), "python")
    exe = Path(sys.executable)
    plain = exe.with_name(exe.name.lower().replace("pythonw", "python"))
    return str(plain if plain.exists() else exe)


def open_window(url):
    """Opens the interface in its own Edge or Chrome window, or else in the default browser."""
    places = [Path(os.environ[v]) / p for v in ("ProgramFiles(x86)", "ProgramFiles", "LocalAppData") if v in os.environ
              for p in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe")]
    places += [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
               Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
    found = [str(p) for p in places if p.exists()] or [
        p for p in map(shutil.which, ("google-chrome", "chromium", "microsoft-edge")) if p]
    for exe in found:
        try:
            subprocess.Popen([exe, "--app=" + url, "--window-size=1320,880"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            continue
    webbrowser.open(url)


def running_copy():
    """The address of the copy that is already open, if there is one."""
    try:
        url = read_json(SESSION_FILE)["url"]
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=2) as r:
            return url if r.headers.get("X-AI-Extender") else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class App:
    """The program behind the page: settings, saved chats, attached folders and the terminal."""

    def __init__(self, window=True):
        self.window = window
        self.lines = collections.deque(maxlen=300)
        self.quit, self.last_seen = threading.Event(), time.monotonic()
        self.token = secrets.token_urlsafe(32)
        self.terminal, self.lock = Terminal(), threading.RLock()
        try:
            cfg = clean_config(read_json(CONFIG_FILE))
        except FileNotFoundError:
            cfg = dict(DEFAULTS)
        except (OSError, ValueError) as e:
            cfg = dict(DEFAULTS)
            self.log(f"Couldn't read {CONFIG_FILE.name}, default settings are in use: {e}")
        self.engine = Engine(cfg, Usage(USAGE_FILE), self.log)
        self.prices_version = 0   # tells the page when to load the models again
        self.saved = {"chat": {}, "profile": {}, "ui": {}, "folders": []}
        try:
            saved = read_json(CHATS_FILE)
            self.saved.update({k: saved[k] for k in self.saved if type(saved.get(k)) is type(self.saved[k])})
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            # Never overwrite chats that couldn't be read
            backup = CHATS_FILE.with_name(f"{CHATS_FILE.stem}_damaged_{int(time.time())}.json")
            try:
                os.replace(CHATS_FILE, backup)
            except OSError:
                pass
            self.log(f"Couldn't read the saved chats, they were moved to {backup.name}: {e}")

    def log(self, text):
        self.lines.append(time.strftime("%H:%M:%S  ") + text)

    def run(self):
        url = running_copy()
        if url:  # show that window instead of starting a second copy
            return open_window(url) if self.window else print(url)
        url = self.open()
        if sys.stdout:
            print((f"AI Extender is open in its own window. If you don't see it, go to:\n{url}\n" if self.window else url + "\n") +
                  "Press Ctrl+C here to quit.", flush=True)
        if self.window:
            open_window(url)
        try:
            while not self.quit.wait(1):
                # The window is closed and nothing is going on. A hidden window still reports once a minute
                if (self.window and time.monotonic() - self.last_seen > 150 and not self.engine.server
                        and not self.engine.queued()[0] and not self.terminal.running()):
                    break
        except KeyboardInterrupt:
            pass
        self.close()

    def open(self):
        """Starts serving the page and its calls. Returns the address."""
        server, self.stopped = self.engine.listen(0, AppHandler, app=self)
        url = f"http://127.0.0.1:{server.server_port}/?app={self.token}"
        write_json(SESSION_FILE, {"url": url})
        threading.Thread(target=self.watch_prices, daemon=True).start()
        return url

    def close(self):
        self.terminal.stop()
        self.engine.stop()
        self.stopped.set()
        SESSION_FILE.unlink(missing_ok=True)

    def load_models(self):
        with urllib.request.urlopen(API + "/models", timeout=30) as r:
            data = json.load(r)["data"]
        with self.lock:
            prices = {m["id"]: m for m in data}
            if prices != self.engine.prices:
                self.engine.prices = prices
                self.prices_version += 1
            cfg = self.with_speeds(self.engine.cfg)
            if cfg != self.engine.cfg:
                self.log(f"New speeds for the current price: reading {cfg['read_tps']:g} t/s, answer {cfg['write_tps']:g} t/s")
                self.engine.cfg = cfg
                try:
                    write_json(CONFIG_FILE, cfg)
                except OSError as e:
                    self.log(f"Couldn't save the config: {e}")
        return data

    def watch_prices(self):
        while True:
            try:
                self.load_models()
                wait = PRICES_EVERY
            except (OSError, ValueError, KeyError, TypeError) as e:
                self.log(f"Couldn't check the prices: {e}")
                wait = 60
            if self.quit.wait(wait):
                return

    def with_speeds(self, cfg):
        """The config with speeds for the current price, unless the user has set them by hand."""
        speeds = cfg["auto_speed"] and budget_speeds(self.engine.prices.get(cfg["model"]), cfg["budget_month"], cfg["hours_per_day"])
        return {**cfg, "read_tps": speeds[0], "write_tps": speeds[1]} if speeds else cfg

    def chat_config(self, model, profile):
        """A chat works on its own model and budget, whatever the proxy is set to."""
        cfg = self.engine.cfg
        try:
            own = clean_config({**cfg, "model": model, "budget_month": profile["budget"], "hours_per_day": profile["hours"]})
        except (ValueError, KeyError, TypeError) as e:
            raise ApiError(400, f"Bad profile: {e}") from None
        if own == cfg:
            return dict(cfg)   # may have speeds set by hand
        own.update(auto_speed=True, read_tps=0.0, write_tps=0.0)
        if own["budget_month"] and own["model"] not in self.engine.prices:
            raise ApiError(503, "The price of this model isn't known yet, try again in a moment.")
        return self.with_speeds(own)

    def folder(self, data):
        """Only folders the user has picked in the system dialog can be used."""
        folder = data.get("folder")
        if folder not in self.saved["folders"]:
            raise ApiError(403, "Attach this folder again to use it.")
        return folder

    # ── calls from the page: do_<name> answers POST /app/<name> ──

    def do_state(self, data):
        cfg, engine, used = self.engine.cfg, self.engine, self.engine.usage.get()
        return {"id": cfg["model"], "read": cfg["read_tps"], "write": cfg["write_tps"],
                "budget": cfg["budget_month"], "hours": cfg["hours_per_day"], "port": cfg["port"],
                "parallel": cfg["parallel_read"], "auto": cfg["auto_speed"], "prices": self.prices_version,
                "has_key": key_ok(cfg["api_key"]), "running": bool(engine.server),
                "state": engine.state, "queue": engine.queued()[1], "spent": used["cost"], "profiles": used["profiles"],
                "log": "\n".join(self.lines)}

    def do_config(self, data):
        with self.lock:
            try:
                cfg = clean_config({**self.engine.cfg, **{k: v for k, v in data.items() if k in DEFAULTS}})
            except ValueError as e:
                raise ApiError(400, str(e)) from None
            if cfg["api_key"] and not key_ok(cfg["api_key"]):
                raise ApiError(400, "The key contains invalid characters.")
            if self.engine.server and cfg["port"] != self.engine.cfg["port"]:
                raise ApiError(400, "Stop the proxy before changing the port.")
            cfg = self.with_speeds(cfg)
            write_json(CONFIG_FILE, cfg)
            self.engine.cfg = cfg
        return self.do_state(data)

    def do_models(self, data):
        try:
            return {"data": list(self.engine.prices.values()) or self.load_models()}
        except (OSError, ValueError, KeyError) as e:
            raise ApiError(502, f"Couldn't load the models: {e}") from None

    def do_proxy_start(self, data):
        cfg = self.engine.cfg
        if not cfg["model"] or not key_ok(cfg["api_key"]):
            raise ApiError(400, "Choose a model and enter a key first.")
        with self.lock:
            if not self.engine.server:
                try:
                    self.engine.start()
                except OSError as e:
                    raise ApiError(409, f"Port {cfg['port']} is unavailable, change it in Settings: {e}") from None
        return self.do_state(data)

    def do_proxy_stop(self, data):
        with self.lock:
            self.engine.stop()
        return self.do_state(data)

    def do_quit(self, data):
        threading.Timer(0.3, self.quit.set).start()
        return {}

    def do_load(self, data):
        return {k: self.saved[k] for k in ("chat", "profile", "ui")}

    def do_put(self, data):
        kind, item = data.get("kind"), data.get("item")
        if kind not in ("chat", "profile", "ui") or not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise ApiError(400, "Bad record")
        with self.lock:
            self.saved[kind][item["id"]] = item
            write_json(CHATS_FILE, self.saved)
        return {}

    def do_drop(self, data):
        if data.get("kind") not in ("chat", "profile"):
            raise ApiError(400, "Bad record")
        with self.lock:
            self.saved[data["kind"]].pop(data.get("id"), None)
            write_json(CHATS_FILE, self.saved)
        return {}

    def do_pick_folder(self, data):
        # tkinter is used only for the system dialog and in a process of its own
        command = [sys.executable] if FROZEN else [console_python(), __file__]
        with tempfile.TemporaryDirectory() as tmp:
            answer = Path(tmp) / "folder"
            subprocess.run([*command, "--pick-folder", str(answer)], creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            if not answer.exists():
                raise ApiError(500, "The folder dialog couldn't be opened.")
            folder = answer.read_text(encoding="utf-8")
        if folder:
            folder = str(Path(folder))
            with self.lock:
                if folder not in self.saved["folders"]:
                    self.saved["folders"].append(folder)
                    write_json(CHATS_FILE, self.saved)
        return {"folder": folder}

    def do_files(self, data):
        files, more = list_files(self.folder(data))
        return {"files": files, "more": more}

    def do_read(self, data):
        return {"content": read_file(self.folder(data), data.get("path"))}

    def do_save(self, data):
        folder, content = self.folder(data), data.get("content")
        if not isinstance(content, str):
            raise ApiError(400, "There is nothing to save.")
        return {"path": save_file(folder, data.get("path"), content, data.get("overwrite") is True)}

    def do_run(self, data):
        """Starts a file or a command. Only ever called by a click or a typed command."""
        folder = self.folder(data)
        if isinstance(data.get("command"), str):
            title = command = data["command"]
        else:
            path = inside(folder, data.get("path"))
            if not path.is_file():
                raise ApiError(404, "The file no longer exists.")
            kind, name = path.suffix.lower(), path.relative_to(Path(folder).resolve()).as_posix()
            if kind in (".html", ".htm"):
                webbrowser.open(path.as_uri())
                self.terminal.write(f"> {name}\nOpened in the browser.\n")
                return {"command": name}
            if kind not in RUNNERS:
                raise ApiError(400, "This type of file can't be run.")
            runner = RUNNERS[kind] or [console_python()]
            if not shutil.which(runner[0]):
                raise ApiError(400, f"{runner[0]} isn't installed on this computer.")
            command, title = [*runner, str(path)], f"{Path(runner[0]).stem} {name}"
        self.terminal.start(command, folder, title)
        return {"command": title}

    def do_term(self, data):
        since = data.get("since")
        return self.terminal.read(since if isinstance(since, int) else 0)

    def do_input(self, data):
        self.terminal.send(str(data.get("text", "")))
        return {}

    def do_stop(self, data):
        self.terminal.stop()
        return {}


class AppHandler(Handler):
    """Serves the page and its calls. Every call needs the token that only our window knows."""
    app = None
    show_tokens = True

    def trusted(self, token):
        return self.allowed() and hmac.compare_digest((token or "").encode(), self.app.token.encode())

    def config_for(self, body):
        profile = body.pop("profile", None)
        return self.app.chat_config(body.get("model"), profile) if profile else super().config_for(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/" or not self.trusted(parse_qs(url.query).get("app", [""])[0]):
            return self.reply(403, {"error": {"message": "Open this page from the AI Extender program", "code": 403}})
        try:
            page = HTML_FILE.read_text(encoding="utf-8")
        except OSError as e:
            return self.reply(500, {"error": {"message": f"Put {HTML_FILE.name} next to the program: {e}", "code": 500}})
        # Inside the program the page may talk only to the program itself
        page = page.replace("connect-src https://openrouter.ai", "connect-src 'self'", 1)
        if self.app.saved["ui"].get("theme", {}).get("value") == "light":
            page = page.replace("<html ", '<html data-theme="light" ', 1)
        page = page.encode()
        self.send_response(200)
        for name, value in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(page))),
                            ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
                            ("Referrer-Policy", "no-referrer"), ("X-AI-Extender", "1"), ("Connection", "close")):
            self.send_header(name, value)
        self.end_headers()
        self.close_connection = True
        self.wfile.write(page)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.trusted(self.headers.get("X-App-Token")):
            return self.reply(403, {"error": {"message": "Open the chat from the AI Extender program", "code": 403}})
        self.app.last_seen = time.monotonic()
        if not path.startswith("/app/"):
            return super().do_POST()  # a chat request: goes through the same queues and limits as the proxy
        try:
            call = getattr(self.app, "do_" + path[5:], None)
            if not call:
                raise ApiError(404, "Unknown call")
            data = json.loads(self.rfile.read(min(MAX_BODY, int(self.headers.get("Content-Length") or 0))) or "{}")
            if not isinstance(data, dict):
                raise ApiError(400, "Expected a JSON object")
            self.reply(200, call(data))
        except ApiError as e:
            self.reply(e.status, e.body)
        except (OSError, ValueError) as e:
            self.reply(400, {"error": {"message": str(e), "code": 400}})


if __name__ == "__main__":
    if sys.argv[1:2] == ["--pick-folder"]:
        pick_folder(sys.argv[2])
        sys.exit()
    if sys.argv[1:] == ["--version"]:
        sys.exit(print(VERSION))
    if FROZEN:
        leave_bundle()
    if not HTML_FILE.exists():
        sys.exit(f"Put {HTML_FILE.name} next to this program and start it again.")
    App(window="--no-window" not in sys.argv).run()
