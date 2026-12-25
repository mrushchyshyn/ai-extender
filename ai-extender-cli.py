#!/usr/bin/env python3
"""AI Extender in the terminal: the same proxy and a chat, without a window.

Run:     python ai-extender-cli.py               the chat, with the proxy working beside it
         python ai-extender-cli.py C:\\project   the same, with the files of this folder
         python ai-extender-cli.py --proxy       only the proxy, prints what it is doing
         python ai-extender-cli.py -p "Hello"    prints one answer and exits; text can also be piped in
Files:   keep ai_extender.py and index.html next to this file. The key, settings, chats and
         monthly spending are shared with the program. If it is already open, this chat works through it.
"""
import argparse
import getpass
import http.client
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import ai_extender as ax
except ImportError:
    sys.exit("Put ai_extender.py next to this file and start it again.")

# The same models as on the page: text only, with a known price
NOT_TEXT = re.compile(r"^(morph|relace|scaledown|openrouter)/|guard|moderation|embed|rerank|classif|reward|\bocr\b", re.I)
# The same names for saved code as on the page
EXT = {"python": "py", "py": "py", "javascript": "js", "js": "js", "typescript": "ts", "html": "html", "css": "css", "json": "json",
       "bash": "sh", "sh": "sh", "shell": "sh", "powershell": "ps1", "bat": "bat", "batch": "bat", "cmd": "bat", "java": "java",
       "c": "c", "cpp": "cpp", "c++": "cpp", "csharp": "cs", "cs": "cs", "go": "go", "rust": "rs", "ruby": "rb", "php": "php",
       "sql": "sql", "yaml": "yaml", "yml": "yaml", "xml": "xml", "markdown": "md", "md": "md", "toml": "toml", "jsx": "jsx",
       "tsx": "tsx"}
BAR = 20   # characters in a bar
HELP = """\
/profiles        switch to another budget or add one
/model [name]    choose a model, for example /model deepseek
/budget 10       dollars per month
/hours 8         working hours per day
/new             start a new chat
/chats           open a saved chat
/save [name]     save code from the last answer to files
/folder [path]   work in another folder
/file [name]     add a file to the next message; or write @name in the message
/usage           spending and working time of every budget
/proxy           turn the proxy for other apps on or off
/thinking        show or hide the model's reasoning
/key             replace the OpenRouter key
/setup           go through all the settings again
/quit            exit

Ctrl+C stops an answer. End a line with \\ to continue the message on the next one."""


class Failure(Exception):
    """A problem to show to the user as it is."""


# ───────────────────────────── screen ─────────────────────────────

def prepare_screen():
    """UTF-8 output everywhere; colours only on a real terminal."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream and not (stream is sys.stdin and stream.isatty()):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return False
    if os.name == "nt":  # asks the Windows console to understand colour codes
        import ctypes
        kernel, mode = ctypes.windll.kernel32, ctypes.c_ulong()
        handle = kernel.GetStdHandle(-11)
        return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode)) and kernel.SetConsoleMode(handle, mode.value | 4))
    return True


COLOR = False


def paint(code, text):
    return f"\x1b[{code}m{text}\x1b[0m" if COLOR else text


def dim(text):
    return paint("2", text)


def clean(text):
    """The model's text without control characters, which could rewrite the screen."""
    return "".join(c for c in text if c in "\n\t" or (c >= " " and not "\x7f" <= c <= "\x9f"))


def money(x):
    return f"${x:.2f}" if x >= 0.1 or not x else f"${x:.5f}"


def hms(seconds):
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def profile_name(p):
    return f"${p['budget']:g} a month, {p['hours']:g} h a day" if p["budget"] else f"no budget, {p['hours']:g} h a day"


def p_hours(p):
    return f"{p['hours']:g} h"


def bar(used, most, width=BAR):
    """A little is still visible, and an almost used up limit is red."""
    full = min(width, max(1, int(used / most * width))) if used and most else 0
    return paint("31" if most and used >= most * 0.9 else "36", "█" * full) + dim("░" * (width - full))


def usage_lines(p):
    """The same bars as in the window."""
    rows = [("Spent this month", p["spent"], p["budget"], f"{money(p['spent'])} of ${p['budget']:g}"),
            ("Worked today", p["today"], p["hours"] * 3600, f"{hms(p['today'])} of {p['hours']:g} h"),
            ("Worked this month", p["worked"], ax.month_seconds(p["hours"]), f"{hms(p['worked'])} of {ax.DAYS * p['hours']:g} h")]
    return [f"{dim(f'{title:19}')}" + (f"{bar(used, most)}  {dim(text)}" if most else dim(money(used)))
            for title, used, most, text in rows]


def code_blocks(text):
    """(language, code, suggested file name) of every finished code block of an answer."""
    lines, out, i = text.split("\n"), [], 0
    while i < len(lines):
        fence = re.match(r"^(\s*)(`{3,}|~{3,})\s*([^\s`]*)", lines[i])
        i += 1
        if not fence:
            continue
        pad, body, before = len(fence[1]), [], " ".join(lines[max(0, i - 3):i - 1])
        while i < len(lines) and not (lines[i].strip().startswith(fence[2]) and not lines[i].strip().strip("`~")):
            body.append(lines[i][min(pad, len(lines[i]) - len(lines[i].lstrip())):])
            i += 1
        if i < len(lines) and body:
            out.append((fence[3], "\n".join(body), guess_name(fence[3], body[0], before)))
        i += 1
    return out


def guess_name(lang, first, before):
    """A name the model gave in the text before the block or in its first line, otherwise main.ext"""
    ext = EXT.get(lang.lower(), "txt")
    quoted = re.findall(r"`[^`]+`", before)
    for text in (first if re.match(r"\s*(#|//|--|<!--|/\*)", first) else "", quoted[-1] if quoted else ""):
        name = re.search(r"\w[\w./-]*\.[a-zA-Z]\w{0,5}\b", text)
        if name and name[0].endswith("." + ext):
            return name[0]
    return "index.html" if ext == "html" else "main." + ext


def speed(x):
    return f"{x:,.3g}" if 0 < x < 1000 else f"{x:,.0f}" if x else "unlimited"


def more_typed():
    """True if a pasted text still has lines waiting."""
    time.sleep(0.03)
    if os.name == "nt":
        import msvcrt
        return msvcrt.kbhit()
    import select
    return bool(select.select([sys.stdin], [], [], 0)[0])


def ask_message():
    lines = [input(paint("1;34", "> "))]
    while sys.stdin.isatty() and (lines[-1].endswith("\\") or more_typed()):
        if lines[-1].endswith("\\"):
            lines[-1] = lines[-1][:-1]
        lines.append(input(dim("… ")))
    return "\n".join(lines).strip()


class Keys:
    """Reads single keys: a character, or the name of a special key."""
    WINDOWS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end"}
    POSIX = {"[A": "up", "[B": "down", "OA": "up", "OB": "down", "[5~": "pgup", "[6~": "pgdn", "[H": "home", "[F": "end",
             "OH": "home", "OF": "end", "[1~": "home", "[4~": "end"}
    PLAIN = {"\r": "enter", "\n": "enter", "\x1b": "esc", "\x08": "back", "\x7f": "back"}

    def __enter__(self):
        if os.name != "nt":
            import termios
            import tty
            self.old = termios.tcgetattr(sys.stdin)
            tty.setcbreak(sys.stdin)
        return self

    def __exit__(self, *_):
        if os.name != "nt":
            import termios
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, self.old)

    def read(self):
        if os.name == "nt":
            import msvcrt
            key = msvcrt.getwch()
            if key in "\0\xe0":   # the first half of a special key
                return self.WINDOWS.get(msvcrt.getwch(), "")
        else:
            import select
            fd = sys.stdin.fileno()
            data = os.read(fd, 1)
            if not data:
                raise EOFError
            while select.select([fd], [], [], 0.03 if data == b"\x1b" else 0)[0] and len(data) < (8 if data[0] == 27 else 4):
                if data[0] < 128 and data[0] != 27:
                    break
                data += os.read(fd, 1)
                if data[0] == 27 and len(data) > 2 and (data[-1:].isalpha() or data.endswith(b"~")):
                    break
                if data[0] >= 0xC0 and len(data) == (2 if data[0] < 0xE0 else 3 if data[0] < 0xF0 else 4):
                    break
            key = data.decode("utf-8", "ignore")
            if len(key) > 1 and key[0] == "\x1b":
                return self.POSIX.get(key[1:], "")
        if key == "\x03":
            raise KeyboardInterrupt
        return self.PLAIN.get(key, key if key.isprintable() else "")


def pick(title, header, find, words="", current=None):
    """A list over the whole screen with search as you type. find(words) returns [(value, text)].
    Returns the chosen value, or None after Esc."""
    items, top = find(words), 0
    at = next((i for i, (value, _) in enumerate(items) if value == current), 0)
    print("\x1b[?1049h\x1b[?25l", end="")
    try:
        with Keys() as keys:
            while True:
                width, height = shutil.get_terminal_size()
                page = max(1, height - 6)
                at = max(0, min(at, len(items) - 1))
                top = max(0, min(max(top, at - page + 1), at, max(0, len(items) - page)))
                cut = lambda text: text[:max(1, width - 1)]
                rows = [paint("1", cut(title)), cut(f"Search: {words}_"), dim(cut("  " + header))]
                for i, (value, text) in enumerate(items[top:top + page], top):
                    line = cut(("> " if i == at else "  ") + text)
                    rows.append(paint("7", line) if i == at else line)
                if not items:
                    rows.append("  Nothing found")
                rows += [""] * (page + 3 - len(rows))
                place = f"{at + 1} of {len(items)}" if items else "0"
                rows += ["", dim(cut(f"{place} · type to search, arrows and PgUp/PgDn to move, Enter to choose, Esc to cancel"))]
                print("\x1b[H" + "\x1b[K\n".join(rows) + "\x1b[K\x1b[J", end="", flush=True)
                key = keys.read()
                if key == "enter" and items:
                    return items[at][0]
                if key == "esc":
                    return None
                if key in ("up", "down", "pgup", "pgdn", "home", "end"):
                    at += {"up": -1, "down": 1, "pgup": -page, "pgdn": page, "home": -len(items), "end": len(items)}[key]
                elif key == "back" or len(key) == 1:
                    words = words[:-1] if key == "back" else words + key
                    items, at, top = find(words), 0, 0
    finally:
        print("\x1b[?25h\x1b[?1049l", end="", flush=True)


def choose(title, header, find, words="", current=None):
    """pick(), or a numbered list in a terminal that can't redraw the screen."""
    if COLOR:
        return pick(title, header, find, words, current)
    print(title)
    while True:
        found = find(words)
        print(f"{'':5}{header}" if found else "Nothing found.")
        for i, (_, line) in enumerate(found, 1):
            print(f"{i:4} {line}")
        text = input("Number, or a part of the name to search (Enter to cancel): ").strip()
        if not text:
            return None
        if text.isdigit() and 1 <= int(text) <= len(found):
            return found[int(text) - 1][0]
        words = text


def searchable(rows):
    """find() for a ready list of (value, text)."""
    return lambda words: [r for r in rows if all(w in r[1].lower() for w in words.lower().split())]


class Spinner:
    """"Thinking" in the place of the future answer."""

    def __init__(self):
        self.step, self.shown = 0, False

    def turn(self):
        if COLOR:
            self.step += 1
            self.shown = True
            print("\r" + dim("|/-\\"[self.step % 4] + " Thinking"), end="", flush=True)

    def clear(self):
        if self.shown:
            print("\r\x1b[K", end="", flush=True)
            self.shown = False


# ───────────────────────────── connection to the program ─────────────────────────────

class Program:
    """Calls to the running program: this one or the copy that was already open."""

    def __init__(self, url):
        parts = urlsplit(url)
        self.address, self.token = parts.netloc, parse_qs(parts.query)["app"][0]

    def post(self, path, data, timeout=None):
        conn = http.client.HTTPConnection(self.address, timeout=timeout)
        try:
            conn.request("POST", path, json.dumps(data), {"X-App-Token": self.token, "Content-Type": "application/json"})
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise Failure("AI Extender was closed. Start it again.") from None

    def call(self, name, **data):
        conn, resp = self.post("/app/" + name, data, 60)
        try:
            out = json.loads(resp.read())
        except (OSError, ValueError) as e:
            raise Failure(f"AI Extender didn't answer: {e}") from None
        finally:
            conn.close()
        if resp.status != 200:
            raise Failure(out["error"]["message"])
        return out

    def stream(self, body):
        """Yields the pieces of an answer, and None while there is nothing new, so Ctrl+C always works."""
        pieces, box, stopped = queue.Queue(), [], threading.Event()

        def read():
            try:
                conn, resp = self.post("/v1/chat/completions", body)
                box.append(conn)
                if stopped.is_set():
                    return
                if resp.status != 200:
                    raise Failure(json.loads(resp.read())["error"]["message"])
                for line in resp:
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        return pieces.put(StopIteration())
                    obj = json.loads(data)
                    if "error" in obj:
                        raise Failure((obj["error"] or {}).get("message") or "The model returned an error")
                    pieces.put(obj)
                raise Failure("The answer was cut off.")
            except Failure as e:
                pieces.put(e)
            except Exception as e:  # network, broken JSON or an unexpected reply
                pieces.put(Failure(f"The answer was cut off: {e}"))
            finally:
                if box:
                    box[0].close()

        threading.Thread(target=read, daemon=True).start()
        try:
            while True:
                try:
                    piece = pieces.get(timeout=0.1)
                except queue.Empty:
                    yield None
                    continue
                if isinstance(piece, StopIteration):
                    return
                if isinstance(piece, Exception):
                    raise piece
                yield piece
        finally:  # the program notices the closed connection and stops the model
            stopped.set()
            sock = box[0].sock if box else None
            if sock:
                try:
                    sock.shutdown(2)
                except OSError:
                    pass


# ───────────────────────────── chat ─────────────────────────────

def suitable(m):
    a = m.get("architecture") or {}
    points = m.get("endpoints") or []
    pay = [ax.price(m, name) for name in ("prompt", "completion")]
    return ("text" in (a.get("input_modalities") or []) and a.get("output_modalities") == ["text"]
            and not NOT_TEXT.search(m["id"]) and min(pay) >= 0 and (pay[1] > 0 or pay[0] == 0)
            and ax.price(m, "request") == 0 and not m.get("alias_target") and not m["id"].endswith(":batch")
            and (not points or "/api/v1/chat/completions" in points))


def pick_models(models, budget, hours, words=""):
    """(model, read_tps, write_tps) of every model that fits the search: the fastest first, free ones at the end."""
    out = []
    for m in models:
        speeds = ax.budget_speeds(m, budget, hours) or (0.0, 0.0)
        text = f"{m['id']} {m.get('name', '')}".lower()
        if suitable(m) and all(w in text for w in words.lower().split()):
            out.append((m, *speeds))
    return sorted(out, key=lambda x: (is_free(x[0]), -(x[2] or 1e18), -(x[1] or 1e18), x[0]["id"]))


def is_free(m):
    return not any(ax.price(m, name) for name in ("prompt", "completion"))


MODEL_HEADER = f"{'Model':50}{'Reading t/s':>13}{'Answer t/s':>12}"


def model_line(m, read, write):
    return f"{clean(m.get('name') or m['id'])[:49]:50}{speed(read):>13}{speed(write):>12}"


class Cli:
    def __init__(self, program, app=None):
        self.program, self.app, self.models, self.thinking = program, app, [], False
        self.state = program.call("state")
        self.chat = None
        self.folder, self.chosen = Path.cwd(), False   # chosen: named by the user, so the chat remembers it
        self.files = []                                # for the next message: (path, content)

    # ── settings ──

    def config(self, **changes):
        self.state = self.program.call("config", **changes)

    def load_models(self):
        self.models = self.program.call("models")["data"]

    def ask_key(self):
        saved = self.state["has_key"]
        print("Create a key at https://openrouter.ai/settings/keys")
        print(dim(f"It goes only to OpenRouter and is saved unencrypted in {ax.CONFIG_FILE.name}."))
        while True:
            key = getpass.getpass("OpenRouter key (it stays invisible while you paste it)" +
                                  (" [saved, Enter to keep it]: " if saved else ": ")).strip()
            if not key and saved:
                return
            if ax.key_ok(key):
                return self.config(api_key=key)
            print("This doesn't look like a key.")

    def ask_number(self, title, now, low, high):
        while True:
            text = input(f"{title} [{now:g}]: ").strip()
            try:
                return self.number(text or str(now), low, high)
            except Failure as e:
                print(e)

    @staticmethod
    def number(text, low, high):
        try:
            value = float(text.strip().lstrip("$").replace(",", "."))
        except ValueError:
            raise Failure("Enter a number.") from None
        if not low <= value <= high:
            raise Failure(f"Enter a number from {low:g} to {high:g}.")
        return value

    def set_profile(self, budget, hours):
        model = {"model": self.chat["model"]} if self.chat else {}
        self.config(budget_month=budget, hours_per_day=hours, auto_speed=True, **model)
        if self.chat:
            self.chat["profile"] = self.profile_id(self.state)

    @staticmethod
    def id_of(p):
        """Named as on the page, so that both know the same budgets."""
        return "-".join(str(int(x)) if x == int(x) else repr(x) for x in (p["budget"], p["hours"]))

    def profile_id(self, p):
        """The id of a budget, which is saved if it is new."""
        name = self.id_of(p)
        if name not in self.program.call("load")["profile"]:
            self.program.call("put", kind="profile", item={"id": name, "budget": p["budget"], "hours": p["hours"], "freeAt": 0,
                                                           "month": "", "spent": 0, "day": "", "busy": 0})
        return name

    def used(self, p):
        """What the budget has really used, by every program."""
        return next((u for u in self.state["profiles"] if (u["budget"], u["hours"]) == (p["budget"], p["hours"])),
                    {"budget": p["budget"], "hours": p["hours"], "spent": 0, "today": 0, "worked": 0, "total": 0})

    def budget(self):
        return self.budget_of(self.chat) if self.chat else self.state

    def choose_profile(self):
        """As in the side panel of the window: another budget means another chat."""
        self.state, saved = self.program.call("state"), self.program.call("load")
        now, rows = self.id_of(self.budget()), []
        chats = sorted(saved["chat"].values(), key=lambda c: -c.get("updated", 0))
        known = {self.id_of(p): p for p in [self.budget(), self.state, *self.state["profiles"]]}
        known.update({c["profile"]: saved["profile"][c["profile"]] for c in chats if c["profile"] in saved["profile"]})
        for name, p in known.items():
            u, count = self.used(p), sum(c["profile"] == name for c in chats)
            spent = f"{money(u['spent'])} of ${p['budget']:g}" if p["budget"] else money(u["spent"])
            rows.append((name, f"{profile_name(p):28}{spent:>19}{hms(u['today']) + ' of ' + p_hours(p):>18}{count:>7}"))
        rows.append(("new", "+ New profile"))
        name = choose("Choose a profile", f"{'Profile':28}{'Spent this month':>19}{'Worked today':>18}{'Chats':>7}",
                      searchable(rows), current=now)
        if not name or name == now:
            return
        if name == "new":
            p = {"budget": self.ask_number("Dollars per month", 20, 0.01, 1e6), "hours": self.ask_number("Working hours per day", 8, 0.1, 24)}
            name = self.profile_id(p)
        else:
            self.profile_id(known[name])
        last = next((c for c in chats if c["profile"] == name), self.chat)
        self.new_chat(name, last["model"])
        if self.state["running"] and name != self.id_of(self.state):
            print(dim(f"The proxy for other apps stays on {profile_name(self.state)}. Choosing a /model switches it to this profile."))

    def set_model(self, model):
        p = self.budget()   # the proxy for other apps switches to this model and budget too, as in the window
        self.config(model=model, budget_month=p["budget"], hours_per_day=p["hours"], auto_speed=True)
        if self.chat:
            self.chat["model"] = model

    def choose_model(self, words=""):
        if not self.models:
            self.load_models()
        p = self.budget()
        model = words if any(m["id"] == words for m in self.models) else choose(
            f"Choose a model. Speeds are the maximum for {profile_name(p)}", MODEL_HEADER,
            lambda text: [(m["id"], model_line(m, read, write)) for m, read, write in
                          pick_models(self.models, p["budget"], p["hours"], text)],
            words, self.chat["model"] if self.chat else self.state["id"])
        if model:
            self.set_model(model)

    def setup(self, again=False):
        """All the settings, one by one: on the first start of this chat, or when something is missing."""
        done = self.program.call("load")["ui"].get("cli")
        if done and self.state["has_key"] and self.state["id"] and not again:
            return
        print("Let's set everything up. Press Enter to keep the value in brackets.\n" if self.state["id"]
              else "Let's set everything up.\n")
        self.ask_key()
        budget = self.ask_number("Dollars per month", self.state["budget"] or 20, 0.01, 1e6)
        self.set_profile(budget, self.ask_number("Working hours per day", self.state["hours"], 0.1, 24))
        if not self.state["running"]:
            self.config(port=int(self.ask_number("Port of the proxy for other apps", self.state["port"], 1, 65535)))
        self.choose_model()
        if not self.state["id"]:
            raise Failure("A model is needed to start. Run this again and choose one.")
        self.program.call("put", kind="ui", item={"id": "cli", "ready": True})
        print()

    # ── chats ──

    def new_chat(self, profile=None, model=None):
        self.chat = {"id": str(uuid.uuid4()), "profile": profile or self.profile_id(self.state), "model": model or self.state["id"],
                     "title": "New chat", "updated": 0, "messages": [], "settings": {}, "cost": 0,
                     "folder": str(self.folder) if self.chosen else ""}

    def budget_of(self, chat):
        saved = self.program.call("load")["profile"].get(chat["profile"])
        return {k: saved[k] for k in ("budget", "hours")} if saved else {
            "budget": self.state["budget"], "hours": self.state["hours"]}

    def save_chat(self):
        self.chat["updated"] = int(time.time() * 1000)
        self.program.call("put", kind="chat", item=self.chat)

    def open_chat(self):
        saved = self.program.call("load")
        chats = sorted(saved["chat"].values(), key=lambda c: -c.get("updated", 0))
        if not chats:
            return print("There are no saved chats yet.")
        rows = []
        for c in chats:
            p = saved["profile"].get(c["profile"])
            rows.append((c["id"], f"{clean(c['title'])[:35]:37}{profile_name(p) if p else '':28}{c['model']}"))
        chosen = choose("Open a chat", f"{'Chat':37}{'Profile':28}Model", searchable(rows), current=self.chat["id"])
        if not chosen:
            return None
        self.chat = saved["chat"][chosen]
        if self.chat.get("folder") and Path(self.chat["folder"]).is_dir():
            self.folder, self.chosen = Path(self.chat["folder"]), True
        for m in self.chat["messages"][-6:]:
            print("\n" + (paint("1;34", "> ") if m["role"] == "user" else "") + clean(m["content"]))
        print()
        self.show_model()

    def show_model(self):
        p, chat = self.budget(), self.chat
        if (chat["model"], p["budget"], p["hours"]) == (self.state["id"], self.state["budget"], self.state["hours"]):
            speeds = self.state["read"], self.state["write"]   # may be set by hand
        else:
            if not self.models:
                self.load_models()
            speeds = ax.budget_speeds(next((m for m in self.models if m["id"] == chat["model"]), None),
                                      p["budget"], p["hours"]) or (0, 0)
        print(f"{paint('1', chat['model'])}  {dim(f'{profile_name(p)}, reading up to {speed(speeds[0])} t/s, answer up to {speed(speeds[1])} t/s')}")
        print(dim(f"Folder: {self.folder}"))
        self.show_bars()

    def show_bars(self, facts=()):
        self.state = self.program.call("state")
        used = self.used(self.budget())
        print(dim(" · ".join([*facts, f"worked in total {hms(used['total'])}"])))
        print("\n".join(usage_lines(used)))

    # ── files ──

    def open_folder(self, path):
        path = (self.folder / Path(path.strip().strip('"')).expanduser()).resolve()
        if not path.is_dir():
            raise Failure(f"There is no folder {path}")
        self.folder, self.chosen = path, True
        if self.chat:
            self.chat["folder"] = str(path)
            if self.chat["messages"]:
                self.save_chat()
        if self.app and str(path) not in self.app.saved["folders"]:   # the window may show it too: the user has just named it
            self.app.saved["folders"].append(str(path))

    def add_file(self, path):
        full = (self.folder / path).resolve()
        if full == ax.CONFIG_FILE.resolve():
            raise Failure("This file holds your key, so it can't be sent.")
        try:
            content = ax.read_file(self.folder, path)
        except (ax.ApiError, OSError) as e:
            raise Failure(f"{path}: {e if isinstance(e, ax.ApiError) else 'the file could not be read.'}") from None
        path = full.relative_to(self.folder.resolve()).as_posix()
        self.files = [f for f in self.files if f[0] != path] + [(path, content)]
        print(dim(f"Added {path}"))

    def choose_file(self):
        try:
            files, more = ax.list_files(self.folder)
        except ax.ApiError as e:
            raise Failure(str(e)) from None
        rows = [(f["path"], f["path"]) for f in files if not f["dir"]]
        path = choose(f"Add a file to the next message{' (only the first files are shown)' if more else ''}", str(self.folder), searchable(rows))
        if path:
            self.add_file(path)

    def with_files(self, text):
        """The message with the files that were added or named in it as @file."""
        for name in re.findall(r'(?<!\S)@("[^"]+"|\S+)', text):
            asked = name.strip('"')
            name = next((n for n in (asked, asked.rstrip(".,;:!?)")) if n and (self.folder / n).is_file()), None)
            if name:
                self.add_file(name)
            elif "." in asked:
                print(dim(f"There is no file {asked} in the folder, so nothing was added for it."))
        parts = []
        for path, content in self.files:
            fence = "`" * max(3, 1 + max(map(len, re.findall("`+", content)), default=0))
            parts.append(f"File `{path}`:\n{fence}{path.rsplit('.')[-1]}\n{content.rstrip()}\n{fence}")
        self.files = []
        return "\n\n".join([*parts, text])

    def save_code(self, name=""):
        """Asks for a file name for every code block of the last answer that has code."""
        blocks = next(filter(None, (code_blocks(m["content"]) for m in reversed(self.chat["messages"]) if m["role"] == "assistant")), None)
        if not blocks:
            raise Failure("There is no code in this chat yet.")
        if name and len(blocks) == 1:
            return self.write(name, blocks[0][1])
        print(dim(f"Folder: {self.folder}. Enter saves under the name in brackets, - skips."))
        for i, (lang, code, guess) in enumerate(blocks, 1):
            count = code.count("\n") + 1
            first = next((line.strip() for line in code.split("\n") if line.strip()), "")
            print(f"{i} of {len(blocks)}: {clean(lang) or 'text'}, {count} line{'s' if count > 1 else ''}  {dim(clean(first)[:50])}")
            while True:
                name = input(f"File name [{guess}]: ").strip() or guess
                if name == "-":
                    break
                try:
                    self.write(name, code)
                    break
                except Failure as e:
                    print(e)

    def write(self, name, code):
        for overwrite in (False, True):
            try:
                path = ax.save_file(self.folder, name, code + "\n", overwrite)
                return print(f"Saved {self.folder / path}")
            except ax.ApiError as e:
                if e.status != 409:
                    raise Failure(str(e)) from None
                if input(f"{name} already exists. Replace it? [y/N]: ").strip().lower() not in ("y", "yes"):
                    return print("Not saved.")
            except OSError as e:
                raise Failure(f"The file wasn't saved: {e.strerror or e}") from None

    def send(self, text, out=None):
        """Sends a message and prints the answer as it comes. out: print only the answer there."""
        title = re.sub(r"\s+", " ", text)[:60]
        files = self.files
        if not out:
            text = self.with_files(text)
        chat, budget = self.chat, self.budget_of(self.chat)
        question, msg = {"role": "user", "content": text}, {"role": "assistant", "content": "", "reasoning": ""}
        if not chat["messages"]:
            chat["title"] = title
        body = {"model": chat["model"], "stream": True, "profile": budget,
                "messages": [{"role": m["role"], "content": m["content"]} for m in chat["messages"] + [question]]}
        body.update({k: chat["settings"][k] for k in ("temperature", "max_tokens") if chat["settings"].get(k) is not None})
        started, spinner = time.monotonic(), Spinner()
        first = last = None
        tokens, usage, error, stopped = 0.0, {}, None, False
        stream = self.program.stream(body)
        try:
            for obj in stream:
                if obj is None:
                    if not msg["content"] and not out and not (self.thinking and msg["reasoning"]):
                        spinner.turn()
                    continue
                usage = obj.get("usage") or usage
                delta = ((obj.get("choices") or [{}])[0].get("delta")) or {}
                thought, piece = delta.get("reasoning") or "", delta.get("content") or ""
                if thought or piece:
                    last = time.monotonic()
                    first = first or last
                    tokens += obj.get("shown_tokens") or 0
                if thought:
                    msg["reasoning"] += thought
                    if self.thinking and not out:
                        spinner.clear()
                        print(dim(clean(thought)), end="", flush=True)
                if piece:
                    if not msg["content"]:
                        spinner.clear()
                        if msg["reasoning"]:
                            msg["thought"] = max(1, round(time.monotonic() - started))
                            if not out:
                                print(("\n" if self.thinking else "") + dim(f"Thought for {msg['thought']} s"))
                    msg["content"] += piece
                    print(clean(piece), end="", flush=True, file=out)
        except KeyboardInterrupt:
            stopped = True
        except Failure as e:
            error = e
        finally:
            stream.close()
            spinner.clear()
        if msg["content"] or (msg["reasoning"] and self.thinking):
            print(file=out)
        if msg["content"] or msg["reasoning"]:
            if first and last > first:
                msg["tps"] = tokens / (last - first)
            chat["messages"] += [question, msg]
            chat["cost"] += usage.get("cost") or 0
            self.save_chat()
        else:
            self.files = files   # nothing was answered, so they are still for the next message
        if not out and not error:
            facts = ["Stopped"] if stopped else [f"{msg['tps']:.3g} t/s"] if msg.get("tps") else []
            if usage.get("cost") is not None:
                facts.append(money(usage["cost"]))
            self.show_bars(facts)
            names = [name for _, _, name in code_blocks(msg["content"])]
            if names:
                print(dim(f"Code: {', '.join(names)}. /save writes it to files."))
            print()
        if error:
            raise error
        return not stopped

    # ── commands ──

    def show_usage(self):
        self.state = self.program.call("state")
        if not self.state["profiles"]:
            print("Nothing has been used yet.")
        for p in self.state["profiles"]:
            print(paint("1", profile_name(p)) + dim(f"  worked in total {hms(p['total'])}"))
            print("\n".join(usage_lines(p)))

    def proxy(self, on):
        self.state = self.program.call("proxy_start" if on else "proxy_stop")
        print(f"Proxy for other apps: http://127.0.0.1:{self.state['port']}/v1" + dim(" (any text works as the key)")
              if on else "The proxy is off.")

    def command(self, line):
        """Runs a /command. Returns False to exit."""
        name, _, rest = line[1:].partition(" ")
        rest = rest.strip()
        if name in ("quit", "exit", "q"):
            return False
        if name == "model":
            self.choose_model(rest)
            self.show_model()
        elif name in ("budget", "hours"):
            limits = (0.01, 1e6) if name == "budget" else (0.1, 24)
            value = self.number(rest, *limits)
            p = self.budget()
            self.set_profile(*((value, p["hours"]) if name == "budget" else (p["budget"], value)))
            self.show_model()
        elif name in ("profiles", "profile"):
            self.choose_profile()
            self.show_model()
        elif name == "folder":
            path = rest or input(f"Folder [{self.folder}]: ").strip()
            if path:
                self.open_folder(path)
            print(f"Folder: {self.folder}")
        elif name == "file":
            self.add_file(rest.strip('"')) if rest else self.choose_file()
        elif name == "save":
            self.save_code(rest.strip('"'))
        elif name == "new":
            self.new_chat(self.chat["profile"], self.chat["model"])
            self.show_model()
        elif name == "chats":
            self.open_chat()
        elif name == "usage":
            self.show_usage()
        elif name == "proxy":
            self.proxy(not self.state["running"])
        elif name == "thinking":
            self.thinking = not self.thinking
            print("The model's reasoning will be shown." if self.thinking else "The model's reasoning is hidden.")
        elif name == "key":
            self.ask_key()
            print("Saved.")
        elif name == "setup":
            self.setup(again=True)
            self.show_model()
        else:
            print(HELP)
        return True

    def talk(self):
        self.new_chat()
        self.show_model()
        print(dim("Write a message, or /help for the commands.") + "\n")
        while True:
            try:
                line = ask_message()
            except (EOFError, KeyboardInterrupt):
                return print()
            if not line:
                continue
            try:
                if line.startswith("/") and "\n" not in line:
                    if not self.command(line):
                        return None
                else:
                    self.send(line)
            except Failure as e:
                print(paint("31", str(e)) + "\n")
            except (EOFError, KeyboardInterrupt):  # leaves a question of a command
                print()


# ───────────────────────────── start ─────────────────────────────

def main():
    global COLOR
    parser = argparse.ArgumentParser(description="AI Extender in the terminal: a proxy and a chat that keep to your budget.")
    parser.add_argument("folder", nargs="?", help="folder to work in; the current one if omitted")
    parser.add_argument("-p", "--prompt", metavar="TEXT", help="print one answer and exit")
    parser.add_argument("--proxy", action="store_true", help="only the proxy, without a chat")
    parser.add_argument("--no-proxy", action="store_true", help="only the chat, without the proxy for other apps")
    parser.add_argument("--model", help="model id, for example deepseek/deepseek-chat")
    parser.add_argument("--budget", help="dollars per month")
    parser.add_argument("--hours", help="working hours per day")
    parser.add_argument("--port", type=int, help="port of the proxy")
    parser.add_argument("--version", action="version", version=ax.VERSION)
    args = parser.parse_args()
    COLOR = prepare_screen()
    piped = "" if sys.stdin.isatty() or args.proxy else sys.stdin.read().strip()
    once = "\n\n".join(filter(None, (args.prompt, piped)))
    if args.prompt is not None and not once:
        raise Failure("The prompt is empty.")
    ready = sys.stdin.isatty() and not once   # someone can answer questions

    app, url = None, ax.running_copy()
    if not url:
        app = ax.App(window=False)
        if args.proxy:
            keep = app.engine.log
            app.engine.log = lambda text: (keep(text), print(time.strftime("%H:%M:%S  ") + str(text), flush=True))
        url = app.open()
    try:
        cli = Cli(Program(url), app)
        if args.folder:
            cli.open_folder(args.folder)
        if args.port:
            cli.config(port=args.port)
        if args.budget or args.hours:
            cli.set_profile(cli.number(args.budget or str(cli.state["budget"]), 0, 1e6),
                            cli.number(args.hours or str(cli.state["hours"]), 0.1, 24))
        if args.model:
            cli.load_models()
            if args.model not in {m["id"] for m in cli.models}:
                raise Failure(f"There is no model {args.model} at OpenRouter.")
            cli.set_model(args.model)
        if ready:
            print(paint("1", "AI Extender") + dim("" if app else "  connected to the program that is already open"))
            cli.setup()
            if args.proxy:
                print(f"Model: {cli.state['id']}")
        elif not cli.state["has_key"] or not cli.state["id"]:
            raise Failure("Choose a model and enter a key first: run ai-extender-cli.py in a terminal without arguments.")

        if once:
            cli.new_chat()
            return 0 if cli.send(once, out=sys.stdout) else 130
        if args.proxy:
            cli.proxy(True)
            if not app:
                print("It works in the program that is already open.")
                return 0
            print("Press Ctrl+C to stop.", flush=True)
            while not app.quit.wait(1):
                pass
            return 0
        if not args.no_proxy and not cli.state["running"]:
            try:
                cli.proxy(True)
            except Failure as e:
                print(paint("31", f"The proxy for other apps didn't start. {e}"))
        cli.talk()
        return 0
    finally:
        if app:
            app.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failure as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
