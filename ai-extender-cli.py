#!/usr/bin/env python3
"""AI Extender CLI agent: works in your folder from the terminal and keeps to your monthly budget.

Run:     python ai-extender-cli.py               the agent, with the proxy for other apps working beside it
         python ai-extender-cli.py C:\\project   the same, in this folder
         python ai-extender-cli.py --proxy       only the proxy, shows its budget and last events;
                                                 all the events are in ai_extender_proxy.log
         python ai-extender-cli.py -p "Task"     does one task, prints the answer and exits; text can also be piped in.
                                                 It only reads files then; --yes lets it change them and run commands
Files:   keep ai_extender.py and index.html next to this file. The key, settings, chats and monthly spending are
         shared with the program. If it is already open, the agent works through it.
"""
import argparse
import contextlib
import getpass
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    import ai_extender as ax
except ImportError:
    sys.exit("Put ai_extender.py next to this file and start it again.")

# The same models as on the page: text only, with a known price
NOT_TEXT = re.compile(r"^(morph|relace|scaledown|openrouter)/|guard|moderation|embed|rerank|classif|reward|\bocr\b", re.I)
BAR = 20   # characters in a bar
EVENTS, LEAST = 10, 3   # of the proxy on the screen; the least in a very low window
HELP = """\
/new                 start a new chat
/chats               open a saved chat
/folder [path]       work in another folder
/undo                put back the files changed by the last answer
/compact             shorten the conversation now; it also happens by itself when the context is full
/web [on|off]        let the agent look things up on the web with curl, for free
/allow [all|ask]     run commands without asking, or ask again
/model [name]        choose a model, for example /model deepseek
/effort [level]      how much the model thinks: none, low, high…
/context [tokens]    how much of the conversation the model holds; max is all it can
/steps [number|max]  how many steps one task may take; max is no limit
/caching [on|off]    experimental: reread the conversation faster, at the lower price of the provider's cache
/smart [on|off]      experimental: smart summarizing, the agent reads its own notes instead of its older steps
/profiles            switch to another budget or add one
/budget 10           dollars per month
/hours 8             working hours per day
/usage               spending, working time and tokens of every budget
/tokens              all the tokens used so far: input, cached and output
/thinking            show or hide the model's reasoning
/instructions        show everything the agent is told
/proxy               turn the proxy for other apps on or off
/proxy caching       experimental: turn on or off the same caching for the other apps
/key                 replace the OpenRouter key
/setup               go through all the settings again
/quit                exit

Ctrl+C stops the agent. End a line with \\ to continue the message on the next one."""


ABOUT_CACHING = "Providers charge less for what they have just read, so {} faster.\nIt may choose another provider, with a slower answer."
EXPERIMENTAL = "\nThis feature is experimental: it may work differently from model to model."


class Failure(Exception):
    """A problem to show to the user as it is."""


class Lost(Failure):
    """The program didn't answer. It may still be working."""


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
INSIDE = False   # one of the still screens is shown
try:   # arrows, history and long lines in the message; Windows has its own
    import readline
except ImportError:
    readline = None


def paint(code, text):
    return f"\x1b[{code}m{text}\x1b[0m" if COLOR else text


def prompt(code, text):
    """A coloured prompt for input(). readline must know which characters take no place on the screen."""
    if not readline or not COLOR:
        return paint(code, text)
    if "libedit" in (readline.__doc__ or ""):   # of macOS: not every version understands the marks
        return text
    return re.sub(r"(\x1b\[[\d;]*m)", "\x01\\1\x02", paint(code, text))


def dim(text):
    return paint("2", text)


def clean(text):
    """The model's text without control characters, which could rewrite the screen."""
    return "".join(c for c in text if c in "\n\t" or (c >= " " and not "\x7f" <= c <= "\x9f"))


def cut(text, width):
    """As much of a line as fits into this width. Colours take no place."""
    out = ""
    for part in re.split(r"(\x1b\[[\d;]*m)", text):
        if part.startswith("\x1b"):
            out += part
            continue
        for c in part:
            width -= 2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1
            if width < 0:
                break
            out += c
    return out


def on_screen():
    """True if this terminal can show a still screen: not a file, and not a job in the background."""
    try:
        return COLOR and (os.name == "nt" or os.getpgrp() == os.tcgetpgrp(sys.stdout.fileno()))
    except OSError:
        return False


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
    used = (tokens(sum(tokens_of(p))) if "output" in p
            else "not counted by the open program, it is an older version. Restart it.")
    return [f"{dim(f'{title:19}')}" + (f"{bar(used, most)}  {dim(text)}" if most else dim(money(used)))
            for title, used, most, text in rows] + [
        dim(f"{'Tokens used':19}{used}")]


def tokens_of(p):
    """New input, input from the cache and output of all models since the budget's first request."""
    return [p.get(kind, 0) for kind in ("input", "cached", "output")]


def tokens(x):
    return f"{x / 1e9:.4g}B" if x >= 999_500_000 else f"{x / 1e6:.3g}M" if x >= 999_500 else f"{x / 1000:.3g}k" if x >= 1000 else f"{x:.0f}"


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
    lines = [input(prompt("1;34", "> "))]
    while sys.stdin.isatty() and (lines[-1].endswith("\\") or more_typed()):
        if lines[-1].endswith("\\"):
            lines[-1] = lines[-1][:-1]
        lines.append(input(prompt("2", "… ")))
    return "\n".join(lines).strip()


class Keys:
    """Reads single keys: a character, or the name of a special key."""
    WINDOWS = {"H": "up", "P": "down", "I": "pgup", "Q": "pgdn", "G": "home", "O": "end"}
    POSIX = {"[A": "up", "[B": "down", "OA": "up", "OB": "down", "[5~": "pgup", "[6~": "pgdn", "[H": "home", "[F": "end",
             "OH": "home", "OF": "end", "[1~": "home", "[4~": "end"}
    PLAIN = {"\r": "enter", "\n": "enter", "\x1b": "esc", "\x08": "back", "\x7f": "back"}

    @staticmethod
    def forget():
        """Drops what was typed before a question appeared, so that it can't become the answer."""
        if os.name == "nt":
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios
            termios.tcflush(sys.stdin, termios.TCIFLUSH)

    @staticmethod
    def ready(seconds):
        """Waits this long for a key."""
        if os.name != "nt":
            import select
            return bool(select.select([sys.stdin], [], [], seconds)[0])
        import msvcrt
        until = time.monotonic() + seconds
        while not msvcrt.kbhit():
            if time.monotonic() > until:
                return False
            time.sleep(0.02)
        return True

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


@contextlib.contextmanager
def own_screen():
    """A screen of its own without the cursor, which leaves no traces. Inside another one it leaves an empty screen."""
    global INSIDE
    inside, INSIDE = INSIDE, True
    print("\x1b[?25l" if inside else "\x1b[?1049h\x1b[?25l", end="", flush=True)
    try:
        yield
    finally:
        INSIDE = inside
        print("\x1b[H\x1b[J\x1b[?25h" if inside else "\x1b[?25h\x1b[?1049l", end="", flush=True)


def pick(title, header, find, words="", current=None):
    """A list over the whole screen with search as you type. find(words) returns [(value, text)].
    Returns the chosen value, or None after Esc."""
    items, top = find(words), 0
    at = next((i for i, (value, _) in enumerate(items) if value == current), 0)
    with own_screen(), Keys() as keys:
        keys.forget()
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
            while not keys.ready(0.5):   # read() alone would leave the Windows console without echo if the program is quit now
                pass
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


def patiently(work):
    """Does this in a thread: on Windows Ctrl+C can't interrupt a request."""
    failed = []

    def run():
        try:
            work()
        except Failure as e:
            failed.append(e)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    while thread.is_alive():
        thread.join(0.2)
    if failed:
        raise failed[0]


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
    """One changing line at the bottom that says what is going on."""

    def __init__(self):
        self.step, self.shown = 0, False

    def turn(self, text):
        if COLOR:
            self.step += 1
            self.shown = True
            width = max(10, shutil.get_terminal_size()[0] - 4)
            print("\r\x1b[K" + dim("|/-\\"[self.step % 4] + " " + clean(text).replace("\n", " ")[:width]), end="", flush=True)

    def clear(self):
        if self.shown:
            print("\r\x1b[K", end="", flush=True)
            self.shown = False


# ───────────────────────────── connection to the program ─────────────────────────────

class Program:
    """Calls to the running program: this one or the copy that was already open."""

    def __init__(self, url, reopen=None):
        self.reopen = reopen   # finds or starts another copy after this one was closed, and returns its address
        self.connect(url)

    def connect(self, url):
        parts = urlsplit(url)
        self.address, self.token = parts.netloc, parse_qs(parts.query)["app"][0]

    def post(self, path, data, timeout=None):
        conn = http.client.HTTPConnection(self.address, timeout=timeout)
        try:
            try:
                conn.connect()
            except OSError:
                if not self.reopen:
                    raise
                self.connect(self.reopen())
                conn = http.client.HTTPConnection(self.address, timeout=timeout)
            conn.request("POST", path, json.dumps(data), {
                "X-App-Token": self.token, "X-App-Client": str(os.getpid()), "Content-Type": "application/json"})
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException):
            conn.close()
            raise Lost("AI Extender was closed. Start it again.") from None

    def stay(self):
        """Takes the place of the program as soon as it closes, so that the proxy for other apps goes on."""
        while True:
            time.sleep(2)
            try:
                socket.create_connection(self.address.split(":"), 5).close()
            except ConnectionRefusedError:
                with contextlib.suppress(Exception):   # it will be tried again
                    self.connect(self.reopen())
            except OSError:
                pass

    def call(self, name, **data):
        conn, resp = self.post("/app/" + name, data, 60)
        try:
            out = json.loads(resp.read())
        except (OSError, ValueError) as e:
            raise Lost(f"AI Extender didn't answer: {e}") from None
        finally:
            conn.close()
        if resp.status != 200:
            raise Failure(out["error"]["message"])
        return out

    def insist(self, name, **data):
        """One lost request must not part the terminal from the agent, which goes on in the program."""
        token = self.token
        for wait in [0.5] * 10 + [0]:
            try:
                return self.call(name, **data)
            except Lost:
                if not wait:
                    raise
                time.sleep(wait)
            except Failure:
                if name == "agent_start" or self.token == token:
                    raise
                raise Lost("AI Extender was closed. Start it again.") from None   # a new copy has taken its place, without that work


# ───────────────────────────── other apps ─────────────────────────────

# key on the proxy's screen -> name, command, how to install it. The page has the same commands and settings: AGENTS in index.html
APPS = {
    "1": ("Claude Code", "claude", "npm install -g @anthropic-ai/claude-code"),
    "2": ("Codex", "codex", "npm install -g @openai/codex"),
    "3": ("OpenCode", "opencode", "npm install -g opencode-ai"),
    "4": ("AI Extender agent", None, None),
}
CHANGES = {"5": "Model", "6": "Profile", "7": "Caching"}   # more keys there: digits are the same in every keyboard layout
TERMINALS = (("x-terminal-emulator", "-e"), ("gnome-terminal", "--"), ("konsole", "-e"), ("xfce4-terminal", "-x"),
             ("kitty",), ("alacritty", "-e"), ("xterm", "-e"))


def merged(old, new):
    """The old settings with ours in place of the same ones."""
    return {**old, **{k: merged(old[k], v) if isinstance(v, dict) and isinstance(old.get(k), dict) else v for k, v in new.items()}}


def app_command(command, model, port):
    """Settings only for the work through the proxy, so that the app's usual ones stay as they are: in the command itself or in
    a file of their own. Returns the arguments that start the app with them, and the variables it needs."""
    if not re.fullmatch(r"[\w.:~/-]+", model["id"], re.A):   # it goes into files and commands
        raise Failure(f"The model {model['id']} has an unusual name, choose another one.")
    size, url = max(8000, ax.context_length(model)), f"http://127.0.0.1:{port}"
    home, usual = Path.home() / ".ai-extender", {}   # usual: only for the first time, the user may change it in the file
    if command == "codex":
        provider = {"name": "AI Extender", "base_url": url + "/v1", "wire_api": "responses", "stream_idle_timeout_ms": 3600000}
        ours = {"model": model["id"], "model_provider": "ai-extender", "model_context_window": size, "web_search": "disabled",
                **{"model_providers.ai-extender." + k: v for k, v in provider.items()}}
        return [x for k, v in ours.items() for x in ("-c", f"{k}={v}")], {}
    if command == "claude":
        path, args, env = home / "claude.json", ["--settings", str(home / "claude.json")], {}
        ours = {"env": {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": "ai-extender", "ANTHROPIC_API_KEY": "",
                        "ANTHROPIC_MODEL": model["id"], "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(size),
                        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1", "API_TIMEOUT_MS": "86400000"}}
        # Claude Code starts in auto mode by itself. There it asks the model about every command, with the whole conversation, and
        # doesn't wait long enough for the speeds of a small budget: the command isn't run, but the request is paid for.
        usual = {"permissions": {"defaultMode": "default"}}   # it asks the user
    else:
        path, args, env = home / "opencode.json", [], {"OPENCODE_CONFIG": str(home / "opencode.json")}
        ours = {"$schema": "https://opencode.ai/config.json", "model": "ai-extender/" + model["id"], "small_model": "ai-extender/" + model["id"],
                "provider": {"ai-extender": {
                    "npm": "@ai-sdk/openai-compatible", "name": "AI Extender",
                    "options": {"baseURL": url + "/v1", "apiKey": "ai-extender", "timeout": False},
                    "models": {model["id"]: {"name": clean(model.get("name") or model["id"]),
                                             "limit": {"context": size, "output": min(16384, size // 4)}}}}}}
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(old, dict):
            raise ValueError("it isn't a list of settings")
    except ValueError as e:
        raise Failure(f"Couldn't read {path}: {e}. Correct or delete this file and try again.") from None
    ax.write_json(path, merged(merged(usual, old), ours))
    return args, env


def new_window(args, folder, env):
    """Runs a command in a new terminal window. The window stays open after it, so that an error can be read."""
    if os.name == "nt":
        line = " ".join(f'"{a}"' for a in args)
        if str(folder).startswith("\\\\"):   # cmd can work in a network folder only through a drive letter, which pushd gives it
            line, folder = f'pushd "{folder}" && {line}', None
        env = {**os.environ, **env}
        env.pop("PWD", None)   # Git Bash leaves its own folder there, and OpenCode would work in that one
        subprocess.Popen(f'"{os.environ.get("COMSPEC", "cmd.exe")}" /k "{line}"', cwd=folder, env=env,
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
        return
    line = f"cd {shlex.quote(str(folder))} && " + " ".join(
        [f"{k}={shlex.quote(v)}" for k, v in env.items()] + [shlex.quote(a) for a in args])
    stay = ["sh", "-c", "trap : INT; " + line + '; exec "${SHELL:-sh}"']   # Ctrl+C is for the app, not for the window
    terminal = next((t for t in TERMINALS if shutil.which(t[0])), None)
    if sys.platform == "darwin":
        script = line.replace("\\", "\\\\").replace('"', '\\"')
        start = ["osascript", "-e", f'tell application "Terminal" to do script "{script}"', "-e", 'tell application "Terminal" to activate']
    elif os.environ.get("TMUX") and shutil.which("tmux"):
        start = ["tmux", "new-window", *stay]
    elif terminal and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        start = [*terminal, *stay]
    else:
        start = ["false"]
    process = subprocess.Popen(start, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    with contextlib.suppress(subprocess.TimeoutExpired):   # it goes on as long as the window
        if process.wait(1):
            raise Failure(f"A new window can't be opened here. Run this in another terminal:\n\n{line}")


# ───────────────────────────── agent ─────────────────────────────

def suitable(m):
    a = m.get("architecture") or {}
    points = m.get("endpoints") or []
    pay = [ax.price(m, name) for name in ("prompt", "completion")]
    return ("text" in (a.get("input_modalities") or []) and a.get("output_modalities") == ["text"]
            and not NOT_TEXT.search(m["id"]) and min(pay) >= 0 and (pay[1] > 0 or pay[0] == 0)
            and ax.price(m, "request") == 0 and not m.get("alias_target") and not m["id"].endswith(":batch")
            and (not points or "/api/v1/chat/completions" in points))


def can_work(m):
    """An agent needs a model that can use tools."""
    return "tools" in (m.get("supported_parameters") or [])


def pick_models(models, budget, hours, words="", agent=False, best=None):
    """(model, read_tps, write_tps) of every model that fits the search: the fastest first, free ones at the end.
    best: what the cheapest provider charges, from the program."""
    out = []
    for m in models:
        speeds = ax.budget_speeds(m, budget, hours, best_price(best, m, agent)) or (0.0, 0.0)
        text = f"{m['id']} {m.get('name', '')}".lower()
        if suitable(m) and (can_work(m) or not agent) and all(w in text for w in words.lower().split()):
            out.append((m, *speeds))
    return sorted(out, key=lambda x: (is_free(x[0]), -(x[2] or 1e18), -(x[1] or 1e18), x[0]["id"]))


def best_price(best, m, agent):
    pay = (best or {}).get(m["id"])
    return pay and (pay[2:] if agent else pay[:2])


def is_free(m):
    return not any(ax.price(m, name) for name in ("prompt", "completion"))


MODEL_HEADER = f"{'Model':50}{'Reading t/s':>13}{'Answer t/s':>12}{'Agent':>8}"


def model_line(m, read, write):
    return f"{clean(m.get('name') or m['id'])[:49]:50}{speed(read):>13}{speed(write):>12}{'yes' if can_work(m) else 'no':>8}"


class Cli:
    def __init__(self, program, app=None):
        self.program, self.app, self.models, self.thinking = program, app, [], False
        self.best = {}                                 # model id -> what its cheapest provider charges
        self.wanted = None                             # whether the user has chosen to use the agent
        self.state = program.call("state")
        self.chat = None
        self.folder, self.chosen = Path.cwd(), False   # chosen: named by the user
        self.settings = {}                             # from the command line, for every new chat

    # ── settings ──

    def config(self, **changes):
        self.state = self.program.call("config", **changes)

    def load_models(self):
        self.models = self.program.call("models")["data"]

    def load_best(self, models):
        """The prices of the cheapest providers. The program remembers them, so asking again is quick."""
        try:
            self.best.update(self.program.call("offers", ids=[m["id"] for m in models if suitable(m) and not is_free(m)])["prices"])
        except (Failure, Lost):
            pass   # the prices from the list remain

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
        self.state = self.program.call("state")   # the window may have changed it
        now = self.budget()
        if (budget, hours) == (now["budget"], now["hours"]) == (self.state["budget"], self.state["hours"]):
            return   # nothing changes, and speeds set by hand stay
        model = {"model": self.chat["model"]} if self.chat else {}
        self.config(budget_month=budget, hours_per_day=hours, **self.speeds_for(budget), **model)
        if self.chat:
            self.chat["profile"] = self.profile_id(self.state)

    @staticmethod
    def speeds_for(budget):
        """The program calculates the speeds from the budget. Without one nothing limits them."""
        return {"auto_speed": True, **({} if budget else {"read_tps": 0, "write_tps": 0})}

    @staticmethod
    def id_of(p):
        """Named as on the page, so that both know the same budgets."""
        return "-".join(str(int(x)) if x == int(x) else repr(x) for x in (p["budget"], p["hours"]))

    def profile_id(self, p, added=False):
        """The id of a budget, which is saved if it is new. added: it stays in the lists even without chats and spending."""
        name = self.id_of(p)
        saved = self.program.call("load")["profile"].get(name)
        if not saved or added and not saved.get("added"):
            saved = saved or {"id": name, "budget": p["budget"], "hours": p["hours"], "month": "", "spent": 0, "day": ""}
            self.program.call("put", kind="profile", item={**saved, "added": True} if added else saved)
        return name

    def used(self, p):
        """What the budget has really used, by every program."""
        return next((u for u in self.state["profiles"] if (u["budget"], u["hours"]) == (p["budget"], p["hours"])),
                    {"budget": p["budget"], "hours": p["hours"], "spent": 0, "today": 0, "worked": 0, "total": 0, "input": 0, "cached": 0, "output": 0})

    def budget(self):
        return self.budget_of(self.chat) if self.chat else self.state

    def ask_profile(self):
        """Another budget from the list, or a new one. None if nothing changes."""
        self.state, saved = self.program.call("state"), self.program.call("load")
        now, rows = self.id_of(self.budget()), []
        chats = sorted(saved["chat"].values(), key=lambda c: -c.get("updated", 0))
        known = {self.id_of(p): p for p in [self.budget(), self.state, *self.state["profiles"]]}
        known.update({c["profile"]: saved["profile"][c["profile"]] for c in chats if c["profile"] in saved["profile"]})
        known.update({name: p for name, p in saved["profile"].items() if p.get("added")})
        for name, p in known.items():
            u, count = self.used(p), sum(c["profile"] == name for c in chats)
            spent = f"{money(u['spent'])} of ${p['budget']:g}" if p["budget"] else money(u["spent"])
            rows.append((name, f"{profile_name(p):28}{spent:>19}{hms(u['today']) + ' of ' + p_hours(p):>18}{count:>7}"))
        rows.append(("new", "+ New profile"))
        name = choose("Choose a profile", f"{'Profile':28}{'Spent this month':>19}{'Worked today':>18}{'Chats':>7}",
                      searchable(rows), current=now)
        if not name or name == now:
            return None
        if name == "new":
            p = {"budget": self.ask_number("Dollars per month, 0 for no limit", 20, 0, 1e6), "hours": self.ask_number("Working hours per day", 8, 0.1, 24)}
            self.profile_id(p, added=True)
            return p
        return known[name]

    def choose_profile(self):
        """As in the side panel of the window: another budget means another chat."""
        chosen = self.ask_profile()
        if not chosen:
            return
        name = self.profile_id(chosen)
        chats = sorted(self.program.call("load")["chat"].values(), key=lambda c: -c.get("updated", 0))
        last = next((c for c in chats if c["profile"] == name), self.chat)
        self.new_chat(name, last["model"])
        if self.state["running"] and name != self.id_of(self.state):
            print(dim(f"The proxy for other apps stays on {profile_name(self.state)}. Choosing a /model switches it to this profile."))

    def set_model(self, model):
        self.state = self.program.call("state")   # the window may have changed it
        p = self.budget()   # the proxy for other apps switches to this model and budget too, as in the window
        if (model, p["budget"], p["hours"]) != (self.state["id"], self.state["budget"], self.state["hours"]):
            self.config(model=model, budget_month=p["budget"], hours_per_day=p["hours"], **self.speeds_for(p["budget"]))
        if self.chat:
            self.chat["model"] = model
            if self.chat["updated"]:
                self.save_chat()

    def choose_model(self, words="", agent=True):
        if not self.models:
            patiently(self.load_models)
        p = self.budget()
        if not any(m["id"] == words for m in self.models):
            print(dim("Checking the prices…"))
            patiently(lambda: self.load_best(self.models))
        model = words if any(m["id"] == words and (can_work(m) or not agent) for m in self.models) else choose(
            f"Choose a model. Speeds are the maximum for {profile_name(p)}", MODEL_HEADER,
            lambda text: [(m["id"], model_line(m, read, write)) for m, read, write in
                          pick_models(self.models, p["budget"], p["hours"], text, agent, self.best)],
            words, self.chat["model"] if self.chat else self.state["id"])
        if model:
            self.set_model(model)

    def model(self):
        if not self.models:
            self.load_models()
        return next((m for m in self.models if m["id"] == (self.chat["model"] if self.chat else self.state["id"])), {})

    def setup(self, again=False):
        """All the settings, one by one: on the first start, or when something is missing."""
        saved = self.program.call("load")["ui"].get("cli") or {}
        self.wanted = saved.get("agent")
        if not self.state["has_key"] or not self.state["id"] or again:   # someone who uses the window has it all already
            print("Let's set everything up. Press Enter to keep the value in brackets.\n" if self.state["id"]
                  else "Let's set everything up.\n")
            self.ask_key()
            first = not self.state["id"] and not self.state["budget"]
            budget = self.ask_number("Dollars per month, 0 for no limit", 20 if first else self.state["budget"], 0, 1e6)
            self.set_profile(budget, self.ask_number("Working hours per day", self.state["hours"], 0.1, 24))
            if not self.state["running"]:
                self.config(port=int(self.ask_number("Port of the proxy for other apps", self.state["port"], 1, 65535)))
            self.choose_model(agent=bool(self.chat))
            if not self.state["id"]:
                raise Failure("A model is needed to start. Run this again and choose one.")
            print(f"Model: {self.state['id']}\n")
            if not self.chat:
                self.wanted = None
        elif self.wanted is not None:
            return
        if self.wanted is None:
            self.ask_agent()
        self.program.call("put", kind="ui", item={**saved, "id": "cli", "ready": True, "agent": self.wanted})
        print()

    def ask_agent(self):
        print(paint("1", "Do you want to try the AI Extender CLI agent?"))
        print(dim("It works in a folder you choose: reads and changes files, runs commands and checks the result, all on this\n"
                  "budget. It asks before every command and deletion, and its changes to files can be undone.\n"
                  "Without it, only the proxy for other apps will work here."))
        self.wanted = self.yes("Try the agent?", True)

    @staticmethod
    def yes(question, usual):
        while True:
            text = input(f"{question} [{'Y/n' if usual else 'y/N'}]: ").strip().lower()
            if text in ("", "y", "yes", "n", "no"):
                return text[0] == "y" if text else usual

    # ── chats ──

    def new_chat(self, profile=None, model=None):
        model = model or self.state["id"]
        # The settings of the last chat with this model, as in the window
        like = max((c for c in self.program.call("load")["chat"].values()
                    if c["model"] == model and not c.get("once")), key=lambda c: c.get("updated", 0), default={})
        self.chat = {"id": str(uuid.uuid4()), "profile": profile or self.profile_id(self.state), "model": model, "mode": "agent",
                     "title": "New chat", "updated": 0, "messages": [], "settings": {**(like.get("settings") or {}), **self.settings},
                     "cost": 0, "folder": str(self.folder)}

    def budget_of(self, chat):
        saved = self.program.call("load")["profile"].get(chat["profile"])
        return {k: saved[k] for k in ("budget", "hours")} if saved else {
            "budget": self.state["budget"], "hours": self.state["hours"]}

    def save_chat(self):
        """The settings only: the program itself keeps the conversation, and the window may have gone on with it."""
        self.chat["updated"] = self.chat["updated"] or int(time.time() * 1000)
        self.program.call("put", kind="chat", item={k: v for k, v in self.chat.items() if k != "messages"})

    def set(self, name, value):
        """A setting of this chat; None brings back the usual one."""
        if value is None:
            self.chat["settings"].pop(name, None)
        else:
            self.chat["settings"][name] = value
        if self.chat["updated"]:
            self.save_chat()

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
        self.chat = {**saved["chat"][chosen], "mode": "agent"}
        if self.chat.get("folder") and Path(self.chat["folder"]).is_dir():
            self.folder, self.chosen = Path(self.chat["folder"]), True
        else:
            self.chat["folder"] = str(self.folder)
        for m in self.chat["messages"][-12:]:
            if m["role"] == "user":
                print("\n" + paint("1;34", "> ") + clean(m["content"]))
            elif m["role"] == "tool":
                self.show_step(m, short=True)
            elif m.get("own"):
                print(dim("The agent has written notes in place of its earlier steps."))
            elif m.get("content"):
                print("\n" + (clean(m["content"]) if m["role"] == "assistant" else dim(clean(m["content"])[:500])))
        print()
        self.show_model()
        if self.chat["id"] in self.program.call("agent_live")["ids"]:
            print(dim("The agent is still working in this chat."))
            self.follow(self.program.call("agent_watch", id=self.chat["id"]))

    def speeds(self):
        """The most that the budget allows for the model of the chat, or of the proxy without a chat."""
        p, state, speeds, m = self.budget(), self.state, None, self.model()
        same = not self.chat or (self.chat["model"], p["budget"], p["hours"]) == (state["id"], state["budget"], state["hours"])
        if m and (state["auto"] or not same or not self.chat):   # otherwise they are set by hand
            self.load_best([m])
            # The proxy counts on the cheapest provider, whatever the app sends
            speeds = ax.budget_speeds(m, p["budget"], p["hours"], best_price(self.best, m, bool(self.chat) and can_work(m)))
        by_hand = (state["read"], state["write"]) if same else (0, 0)
        if speeds and not self.chat and not state["auto"]:   # the budget still slows down what is set by hand
            speeds = [min(x, y) if x and y else x or y for x, y in zip(speeds, by_hand)]
        read, write = speeds or by_hand
        return f"reading up to {speed(read)} t/s, answer up to {speed(write)} t/s"

    def show_model(self):
        chat = self.chat
        print(f"{paint('1', chat['model'])}  {dim(f'{profile_name(self.budget())}, {self.speeds()}')}")
        size, own = ax.context_length(self.model()), chat["settings"].get("context")
        print(dim(f"Folder: {self.folder}"))
        print(dim(f"Context: {tokens(min(own or size, size))} tokens · web search: {'on' if chat['settings'].get('web') else 'off, /web turns it on'}"))
        self.show_bars()

    def show_bars(self, facts=()):
        self.state = self.program.call("state")
        used = self.used(self.budget())
        print(dim(" · ".join([*facts, f"worked in total {hms(used['total'])}"])))
        print("\n".join(usage_lines(used)))

    # ── folder ──

    def attach(self):
        """Tells the program which folder the agent may use."""
        name = uuid.uuid4().hex   # several terminals may do this at once
        ax.write_json(ax.ATTACH_FILE.with_name(f"{ax.ATTACH_FILE.stem}_{name}.json"), {"folder": str(self.folder)})
        self.program.call("attach", file=name)

    def open_folder(self, path):
        try:
            path = (self.folder / Path(path.strip().strip('"')).expanduser()).resolve()
        except RuntimeError as e:   # ~name of an unknown user
            raise Failure(e) from None
        if not path.is_dir():
            raise Failure(f"There is no folder {path}")
        self.folder, self.chosen = path, True
        if self.chat:
            self.chat["folder"] = str(path)
            if self.chat["updated"]:
                self.save_chat()

    def check_folder(self):
        """The agent changes files, so it doesn't start in a place where that could do harm without asking."""
        why, usual = self.place()
        if not self.chosen and why:
            print(f"You are in {why}. The agent changes files, so it is better to give it a folder of a project.")
            self.ask_folder(usual)

    def place(self):
        """What is wrong with working in this folder, and a better one."""
        self.folder = self.folder.resolve()
        home = Path.home().resolve()
        why = ("your home folder" if self.folder == home else "a folder with everything on the disk" if self.folder in home.parents or self.folder.parent == self.folder
               else "the folder of AI Extender itself" if self.folder == ax.HERE else "")
        return why, self.folder / "agent-work" if self.folder in (home, ax.HERE) else home / "agent-work"

    def ask_folder(self, usual):
        while True:
            text = input(f"Folder to work in [{usual}]: ").strip()
            try:
                if not text:
                    usual.mkdir(exist_ok=True)
                return self.open_folder(text or str(usual))
            except (Failure, OSError) as e:
                print(e)

    # ── the agent's work ──

    def send(self, text, access="ask", out=None):
        """Gives the agent a task and shows its work. out: only the final answer goes there, the steps go to stderr."""
        self.attach()
        self.save_chat()
        try:
            state = self.program.insist("agent_start", id=self.chat["id"], text=text, access=access, key=uuid.uuid4().hex)
        except Failure as e:
            raise Failure("The program that is open is older than this file. Close it and start this again.") if str(e) == "Unknown call" else e
        return self.follow(state, out)

    def follow(self, state, out=None):
        """Shows what the agent does until it finishes. Returns False if it was stopped or failed."""
        name, chat, seq, run = self.chat["id"], state["chat"], state["seq"], state["run"]
        messages, spinner = chat["messages"], Spinner()
        cost, started, stopping = chat.get("cost") or 0, time.monotonic() - state.get("seconds", 0), False
        writing = ""            # what is being printed now: content, reasoning or nothing
        show = lambda *a, **k: print(*a, **k, flush=True, file=sys.stderr if out else None)

        def line():             # ends the text that is being printed
            nonlocal writing
            spinner.clear()
            if writing:
                show()
            writing = ""

        while True:
            try:
                if state["ask"] and not stopping:
                    line()
                    number = state["ask"]["id"]
                    answer = self.question(state["ask"], lambda: number == (self.program.insist(
                        "agent_watch", id=name, since=seq, run=run)["ask"] or {}).get("id"))
                    if answer:
                        self.program.insist("agent_answer", id=name, ask=number, answer=answer)
                state = self.program.insist("agent_watch", id=name, since=seq, run=run)
                if "chat" in state:   # too much has happened since the last look
                    chat, messages, seq, run = state["chat"], state["chat"]["messages"], state["seq"], state["run"]
                for event in state.get("events", ()):
                    seq += 1
                    kind = event["t"]
                    if kind == "add":
                        messages.append(event["msg"])
                        if event["msg"]["role"] == "tool":
                            line()
                            self.show_step(event["msg"], show=show)
                        elif event["msg"].get("own"):
                            line()
                            count = event["msg"]["messages"]
                            show(dim(f"The agent has written notes in place of {count} earlier step{'' if count == 1 else 's'}."))
                        elif event["msg"]["role"] in ("note", "compact"):
                            line()
                            if event["msg"]["content"]:
                                show(dim(clean(event["msg"]["content"])))
                    elif kind == "drop":
                        line()
                        del messages[event["i"]]
                    elif kind == "set":
                        messages[event["i"]].update(event["set"])
                        if messages[event["i"]]["role"] == "compact" and "messages" in event["set"]:
                            line()
                            show(dim(f"The conversation was compacted: {event['set']['messages']} earlier messages are now a summary."))
                    elif kind == "chat":
                        chat.update(event["set"])
                    elif kind == "text":
                        msg, key = messages[event["i"]], event["key"]
                        msg[key] = msg.get(key, "") + event["text"]
                        if msg["role"] != "assistant" or out or key == "reasoning" and not self.thinking:
                            continue
                        if writing != key:
                            line()
                            show()
                            event["text"] = event["text"].lstrip()
                        writing = key
                        show(dim(clean(event["text"])) if key == "reasoning" else clean(event["text"]), end="")
                if not state["live"]:
                    break
                if state["status"] and not writing or state["status"] not in ("Answering", "Thinking"):
                    if writing and state["status"]:
                        line()
                    pace = f" · {state['pace']}" if state.get("pace") else ""
                    spinner.turn(f"{state['status'] or 'Working'}{pace} · {hms(time.monotonic() - started)} · Ctrl+C stops")
            except KeyboardInterrupt:
                if stopping:
                    raise
                stopping = True
                line()
                show(dim("Stopping…"))
                self.program.insist("agent_stop", id=name)
        line()
        self.chat = self.program.insist("agent_watch", id=name)["chat"]
        last = next((m for m in reversed(self.chat["messages"]) if m["role"] == "assistant"), {})
        if out:
            if not state["error"] and not stopping:
                print(clean(last.get("content", "")).strip(), file=out, flush=True)
        else:
            facts = ["Stopped"] if stopping else [f"{last['tps']:.3g} t/s"] if last.get("tps") else []
            facts.append(f"this task {money((self.chat.get('cost') or 0) - cost)}")
            if self.chat.get("context"):
                facts.append(f"context {tokens(self.chat['context']['used'])} of {tokens(self.chat['context']['limit'])}")
            print()
            self.show_bars(facts)
            if self.chat.get("changed"):
                names = self.chat["changed"]
                print(dim(f"Changed: {', '.join(names[:6])}{f' and {len(names) - 6} more' if len(names) > 6 else ''}. /undo puts everything back."))
            print()
        if state["error"]:
            raise Failure(state["error"])
        return not stopping

    @staticmethod
    def show_step(msg, short=False, show=print):
        """One action of the agent: what was done, and the important part of the result."""
        show((paint("32", "+ ") if msg.get("ok") else paint("31", "x ")) + clean(msg.get("title") or msg["name"]).replace("\n", " "))
        lines = clean(msg.get("detail") or "").split("\n")
        if short or not any(lines) or msg["name"] not in ("write_file", "edit_file", "run_command"):
            return
        width = max(20, shutil.get_terminal_size()[0] - 5)
        if msg["name"] == "run_command":
            last = [i for i, x in enumerate(lines) if x.strip()][-6:]
            some = [lines[i] for i in last]
            more = last[0] if last else 0
        else:
            lines = [x for x in lines if not x.startswith("@@")]
            some = lines[:10]
            more = len(lines) - len(some)
        if more:
            more += msg.get("hidden", 0)   # the program sends only a part of a long text
        if more and msg["name"] == "run_command":
            show(dim(f"    … {ax.count_of(more, 'line')} above"))
        for x in some:
            show("    " + (paint("32", x[:width]) if x[:1] == "+" and msg["name"] != "run_command" else
                           paint("31", x[:width]) if x[:1] == "-" and msg["name"] != "run_command" else dim(x[:width])))
        if more and msg["name"] != "run_command":
            show(dim(f"    … {ax.count_of(more, 'line')} more"))

    def question(self, ask, still=lambda: True):
        """Asks before a command or a deletion. Returns yes, always or no; None if it was answered in the window."""
        kind = ask["kind"]
        print(paint("1;33", {"command": "Run this command?", "delete": "Delete this?", "web": "Open this address with curl?"}[kind]))
        print("    " + clean(ask["what"]).replace("\n", "\n    "))
        always = {"command": "every command", "delete": "every deletion", "web": "every web page"}[kind]
        choices = f"y - yes, a - allow {always} in this chat, n - no: "
        if not COLOR:
            answer = input(choices).strip().lower()[:1]
            return {"y": "yes", "a": "always"}.get(answer, "no")
        print(choices, end="", flush=True)
        Keys.forget()
        with Keys() as keys:
            while True:
                if not keys.ready(1):
                    if still():
                        continue
                    return print("answered in another window")
                answer = {"y": "yes", "a": "always", "n": "no", "esc": "no"}.get(keys.read().lower())
                if answer:
                    print(answer)
                    return answer

    # ── commands ──

    def show_usage(self):
        self.state = self.program.call("state")
        if not self.state["profiles"]:
            print("Nothing has been used yet.")
        for p in self.state["profiles"]:
            print(paint("1", profile_name(p)) + dim(f"  worked in total {hms(p['total'])}"))
            print("\n".join(usage_lines(p)))

    def show_tokens(self):
        self.state = self.program.call("state")
        if any("output" not in p for p in self.state["profiles"]):
            raise Failure("The program that is open is an older version and doesn't count tokens. Close it and start it again.")
        rows = [(profile_name(p), tokens_of(p)) for p in self.state["profiles"]] or [(profile_name(self.budget()), [0, 0, 0])]
        if len(rows) > 1:
            rows.append(("Together", [sum(column) for column in zip(*(counts for _, counts in rows))]))
        print(dim(f"{'Tokens used':25} {'Input':>12} {'Cached':>13} {'Output':>11} {'Total':>14}"))
        for name, (new, cached, out) in rows:
            print(f"{name:25} {new:>12,} {cached:>13,} {out:>11,} {new + cached + out:>14,}")

    def proxy(self, on):
        self.state = self.program.call("proxy_start" if on else "proxy_stop")
        print(f"Proxy for other apps: http://127.0.0.1:{self.state['port']}/v1" + dim(" (any text works as the key)")
              if on else "The proxy is off.")

    def proxy_lines(self, speeds=""):
        """What the proxy works with and what its budget has used."""
        rows = [("Model", self.state["id"]), ("Profile", profile_name(self.state)), ("Speeds", speeds),
                ("Caching", "on, experimental" if self.state.get("proxy_cache") else "off")]
        return [dim(f"{name:19}") + text for name, text in rows if text] + usage_lines(self.used(self.state))

    def start_app(self, key):
        """Asks for a folder and opens the app there in a new window."""
        name, command, install = APPS[key]
        print(paint("1", f"Open {name} in a new window") + dim("  Ctrl+C goes back") + "\n")
        path = command and shutil.which(command)
        if command and not path:
            raise Failure(f"{name} isn't installed yet. To install it, run this in another terminal (it needs Node.js):\n\n{install}")
        model = next((m for m in self.program.call("models")["data"] if m["id"] == self.state["id"]), None)
        if not model:
            raise Failure(f"There is no model {self.state['id']} at OpenRouter any more, choose another one.")
        if not can_work(model):
            print(paint("31", f"{model['id']} can't use tools, so {name} won't be able to read or change files with it.") + "\n")
        saved = self.program.call("load")["ui"].get("cli") or {}
        why, usual = self.place()
        last = saved.get("folder")
        self.ask_folder(self.folder if self.chosen or not why else Path(last) if last and Path(last).is_dir() else usual)
        self.program.call("put", kind="ui", item={**saved, "id": "cli", "folder": str(self.folder)})
        if command:
            args, env = app_command(command, model, self.state["port"])
            new_window([os.path.abspath(path), *args], self.folder, env)
        else:
            new_window([sys.executable, str(Path(__file__).resolve()), "--agent", "."], self.folder, {})

    def change(self, key):
        """Chooses another model or budget for the proxy, which works with them from the next request on."""
        print(paint("1", f"Change the {CHANGES[key].lower()}") + dim("  Ctrl+C goes back") + "\n")
        other = Cli(self.program)   # with lists of its own: this one may be loading them for the screen
        if CHANGES[key] == "Model":
            before = other.state["id"]
            other.choose_model(agent=False)
            now, old = other.model(), next((m for m in other.models if m["id"] == before), {})
            size, was = ax.context_length(now), ax.context_length(old)
            if old and size < was:   # the apps were told the size when they started
                print(f"{now['id']} holds {tokens(size)} tokens, {before} held {tokens(was)}.\n"
                      "Restart the apps that are open now, so that they shorten long conversations in time.\n")
                input(dim("Press Enter to go back."))
        elif chosen := other.ask_profile():
            other.profile_id(other.state, added=True)   # the one before stays in the list too
            other.set_profile(chosen["budget"], chosen["hours"])

    def press(self, key):
        """What a key on the proxy's screen does. The proxy goes on meanwhile."""
        switch = CHANGES.get(key) == "Caching"   # needs no questions, so the screen stays
        if not switch:
            print("\x1b[H\x1b[J\x1b[?25h", end="")
        try:
            if switch:
                self.config(proxy_cache=not self.state.get("proxy_cache"))
            else:
                self.start_app(key) if key in APPS else self.change(key)
        except (Failure, OSError, ValueError) as e:
            with contextlib.suppress(EOFError, KeyboardInterrupt):
                input(f"{e}\n\n" + dim("Press Enter to go back."))
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            print("\x1b[?25l", end="")

    def proxy_screen(self, speeds, notes, width, height, keys=False):
        """The whole picture, exactly as large as the terminal allows."""
        s = self.state
        events = re.split(r"\n(?=\d\d:\d\d:\d\d  )", s["log"])[-EVENTS:]   # an error may take several lines
        top = [paint("1", "AI Extender") + dim("  proxy for other apps"), "",
               dim(f"{'Address':19}") + f"http://127.0.0.1:{s['port']}/v1" + dim(" (any text works as the key)"),
               *self.proxy_lines(speeds),
               dim(f"{'Now':19}") + s["state"] + (f", {s['queue']} more waiting" if s["queue"] else ""),
               *[dim(f"{'Press to open':19}") + "  ".join(f"{paint('1', k)} {a[0]}" for k, a in APPS.items())] * keys,
               *[dim(f"{'Press to change':19}") + "  ".join(f"{paint('1', k)} {name}" for k, name in CHANGES.items())] * keys, "",
               paint("1", "Last events")]
        end = ["", *map(dim, notes)]
        if len(top) + EVENTS + len(end) > height:   # a low window: the events matter more than the empty lines
            top, end = [x for x in top if x], [x for x in end if x]
        top = top[:max(0, height - len(end) - min(LEAST, len(events)))] if height < len(top) + len(end) + LEAST else top
        room = max(1, height - len(top) - len(end))
        lines = [*top, *(clean(e).replace("\n", " ").replace("\t", " ") for e in events[-room:]), *end]
        return [cut(x, width - 1) for x in lines[:height]]

    def watch_proxy(self, notes, over, close):
        """Shows the proxy on one still screen, until over() says that it's enough. close() ends the work of the program."""
        keys = sys.stdin.isatty()
        shown = known = None
        speeds, killed, asking = "…", [], False

        def find_speeds(asked):   # asks for the providers' prices, which may take a while
            nonlocal speeds
            try:
                self.models = []
                found = self.speeds()
            except Failure:
                found = "" if speeds == "…" else speeds   # it will be tried again with the next prices
            if asked is known:   # the model may have changed meanwhile
                speeds = found

        def kill(*_):
            killed.append(True)
            if asking:   # doesn't wait for the answer
                raise KeyboardInterrupt

        def leave():
            """The program may be closed from its window while a question waits here for an answer."""
            while asking and not over():
                time.sleep(0.5)
            if asking and os.name == "nt":   # nothing can interrupt input() there
                close()
                print("\x1b[?25h\x1b[?1049l", end="", flush=True)
                os._exit(0)
            elif asking:
                os.kill(os.getpid(), signal.SIGINT)

        def watch():
            """Draws the screen until it's over or one of its keys is pressed. Returns the key."""
            nonlocal shown, known, speeds
            with Keys() if keys else contextlib.nullcontext() as pressed:   # what is typed must not appear on the screen
                while not over() and not killed:
                    with contextlib.suppress(Lost):              # it is closing
                        self.state = s = self.program.call("state")
                        now = [s[k] for k in ("id", "budget", "hours", "auto", "read", "write", "prices")] + [time.monotonic() // 600]
                        if now != known:
                            if known and now[:4] != known[:4]:
                                speeds = "…"
                            known = now
                            threading.Thread(target=find_speeds, args=(now,), daemon=True).start()
                    size = shutil.get_terminal_size()
                    picture = size, self.proxy_screen(speeds, notes, *size, keys)
                    if picture != shown:   # an unchanged screen stays, so that text on it can be selected
                        shown = picture
                        print("\x1b[H" + "\n".join(x + "\x1b[K" for x in picture[1]) + "\x1b[J", end="", flush=True)
                    if not keys:
                        time.sleep(0.5)
                    elif pressed.ready(0.5) and (key := pressed.read()) in (*APPS, *CHANGES):
                        return key

        if os.name != "nt":
            signal.signal(signal.SIGTSTP, signal.SIG_IGN)   # Ctrl+Z would leave the shell on this screen
            signal.signal(signal.SIGTERM, kill)
        try:
            with own_screen():
                while key := watch():
                    asking, shown = True, None
                    threading.Thread(target=leave, daemon=True).start()
                    self.press(key)
                    asking = False
        finally:
            if keys:
                Keys.forget()
        if killed:   # ends as it would without the screen
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)

    def proxy_caching(self, on):
        self.config(proxy_cache=on)
        if self.state.get("proxy_cache") != on:
            raise Failure("The program that is open is an older version. Close it and try again.")
        print(f"Caching for other apps is {'on' if on else 'off'}.")
        if on:
            print(dim(ABOUT_CACHING.format("other apps reread their conversations") + EXPERIMENTAL))

    def command(self, line):
        """Runs a /command. Returns False to exit."""
        name, _, rest = line[1:].partition(" ")
        rest = rest.strip()
        if name in ("quit", "exit", "q"):
            return False
        if name == "model":
            self.choose_model(rest)
            self.show_model()
        elif name == "web":
            on = {"on": True, "off": False}.get(rest.lower(), not self.chat["settings"].get("web"))
            self.set("web", on)
            print("Web search is on: the agent may look things up with curl. It costs nothing but the tokens of what it reads."
                  if on else "Web search is off.")
        elif name == "context":
            size = ax.context_length(self.model())
            if rest.lower() == "max":
                self.set("context", None)
            elif rest:
                value = float(rest.lower().replace("k", "")) * 1000 if re.fullmatch(r"[\d.]+k", rest.lower()) else self.number(rest, 8000, 1e9)
                self.set("context", int(min(size, max(8000, value))))
            now = min(self.chat["settings"].get("context") or size, size)
            print(f"Context: {tokens(now)} of {tokens(size)} tokens. When it is full, the older part becomes a summary.")
            print(dim("Every step rereads the conversation, so a smaller number makes long work faster. /context max brings all of it back."))
        elif name == "steps":
            if rest:
                self.set("steps", None if rest.lower() == "max" else int(self.number(rest, 1, 10000)))
            steps = self.chat["settings"].get("steps")
            print(f"The agent stops after {steps} steps of one task. /steps max removes the limit." if steps
                  else "No limit of steps: the agent works until the task is done or the budget or hours are used up.")
        elif name in ("caching", "smart"):
            key = {"caching": "cache", "smart": "notes"}[name]
            on = {"on": True, "off": False}.get(rest.lower(), not self.chat["settings"].get(key))
            self.set(key, on or None)
            title = {"cache": "Caching", "notes": "Smart summarizing"}[key]
            print(f"{title} is {'on' if on else 'off'}.")
            if on:
                print(dim({"cache": ABOUT_CACHING.format("the agent rereads the conversation"),
                           "notes": "In long tasks the agent writes short notes and reads them instead of its older steps."}[key]
                          + EXPERIMENTAL))
        elif name == "effort":
            levels = ((self.model().get("reasoning") or {}).get("supported_efforts")) or []
            if not levels:
                raise Failure("This model has no levels of thinking.")
            level = rest.lower() or choose("How much should the model think?", "Less thinking is faster and cheaper",
                                           searchable([(x, x) for x in ["default", *levels]]))
            if not level:
                return True
            if level not in ("default", *levels):
                raise Failure(f"Choose one of: default, {', '.join(levels)}.")
            self.set("think", None if level == "default" else level != "none")
            self.set("effort", None if level in ("default", "none") else level)
            print(f"Thinking: {level}.")
        elif name == "allow":
            every = {"all": True, "ask": False}.get(rest.lower())
            if every is None:
                raise Failure("Write /allow all to let the agent run commands and delete files in this chat without asking, or /allow ask.")
            self.program.call("agent_allow", id=self.chat["id"], all=every)
            print("The agent won't ask in this chat until AI Extender is closed." if every else "The agent will ask before commands and deletions.")
        elif name == "compact":
            if not self.chat["updated"]:
                raise Failure("The conversation is empty.")
            self.save_chat()
            self.follow(self.program.call("agent_start", id=self.chat["id"], compact=True))
        elif name == "undo":
            result = self.program.call("agent_undo", id=self.chat["id"])
            self.chat = result["chat"]
            if result["done"]:
                print(f"Put back: {', '.join(result['done'])}")
            if result["left"]:
                print(f"Changed by someone else since then, so left as they are: {', '.join(result['left'])}")
            if result["busy"]:
                print(f"Open in another program: {', '.join(result['busy'])}. Close it and use /undo again.")
        elif name == "instructions":
            info = self.program.call("agent_info", folder=str(self.folder), web=bool(self.chat["settings"].get("web")),
                                     notes=bool(self.chat["settings"].get("notes")))
            print(info["prompt"] + "\n\n" + paint("1", "Tools"))
            for t in info["tools"]:
                fn = t["function"]
                print(f"{fn['name']}({', '.join(fn['parameters']['properties'])})  {dim(fn['description'])}")
        elif name in ("budget", "hours"):
            limits = (0, 1e6) if name == "budget" else (0.1, 24)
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
        elif name == "new":
            self.new_chat(self.chat["profile"], self.chat["model"])
            self.show_model()
        elif name == "chats":
            self.open_chat()
        elif name == "usage":
            self.show_usage()
        elif name == "tokens":
            self.show_tokens()
        elif name == "proxy":
            word, _, on = rest.lower().partition(" ")
            if word == "caching":
                if on.strip() not in ("", "on", "off"):
                    raise Failure("Write /proxy caching on or /proxy caching off.")
                self.proxy_caching({"on": True, "off": False}.get(on.strip(), not self.program.call("state").get("proxy_cache")))
            else:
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
        self.check_folder()
        self.new_chat()
        if not can_work(self.model()):
            print("The agent needs a model that can use tools, and this one can't. Choose another.")
            self.choose_model()
            if not can_work(self.model()):
                raise Failure("The agent needs a model that can use tools. Start this again and choose one, or use --proxy.")
        self.show_model()
        print(dim("Write a task, or /help for the commands.") + "\n")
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

def piped_text(patient):
    """The text piped into the program. It may come late, or never if whoever has started this keeps the pipe open."""
    parts, begun, over = [], threading.Event(), threading.Event()

    def read():
        with contextlib.suppress(OSError):
            while piece := os.read(sys.stdin.fileno(), 65536):
                parts.append(piece)
                begun.set()
        begun.set()
        over.set()

    if not patient:
        print("Reading the task from the standard input…", file=sys.stderr, flush=True)
    threading.Thread(target=read, daemon=True).start()
    if patient and not begun.wait(3):
        print("Waiting for the standard input. If there is none, close it or add < /dev/null (< NUL in cmd).", file=sys.stderr, flush=True)
    while not over.wait(0.2):   # in steps, so that Ctrl+C works on Windows
        pass
    return b"".join(parts).decode("utf-8-sig", "replace").replace("\r\n", "\n").strip()


def close(app):
    """Another terminal or a window may work through this copy; closing it would cut their work off."""
    def used():
        if app.quit.is_set():
            return None
        if any(run.live and not run.stopped.is_set() for run in list(app.runs.values())):
            return "Another terminal or window is still working through this one."
        if time.monotonic() < app.page_until:
            return "The AI Extender window is open and works through this terminal. Close the window first."
        # Someone has just called: maybe about to start a task or to fetch the end of one
        return "" if app.others_seen and time.monotonic() - app.others_seen < 2 else None

    told = ""
    try:
        while True:
            while (why := used()) is not None:
                if why and why != told:
                    print(dim(f"{why} Ctrl+C closes everything now."), file=sys.stderr, flush=True)
                    told = why
                time.sleep(0.2)
            with ax.only_one():   # whoever starts now waits, finds nothing open and opens its own
                if used() is None:
                    return app.close()
    except KeyboardInterrupt:
        app.close()


def main():
    global COLOR
    parser = argparse.ArgumentParser(description="AI Extender CLI agent: works in your folder and keeps to your monthly budget.")
    parser.add_argument("folder", nargs="?", help="folder where the agent works; the current one if omitted")
    parser.add_argument("-p", "--prompt", metavar="TEXT", help="do one task, print the answer and exit")
    parser.add_argument("--proxy", action="store_true", help="only the proxy for other apps, without the agent")
    parser.add_argument("--proxy-caching", choices=("on", "off"), help="experimental: other apps reread their conversations faster")
    parser.add_argument("--no-proxy", action="store_true", help="only the agent, without the proxy for other apps")
    parser.add_argument("--agent", action="store_true", help="start the agent even if you chose only the proxy during the setup")
    parser.add_argument("--yes", action="store_true", help="with -p: change files, run commands and delete without asking")
    parser.add_argument("--web", action="store_true", help="let the agent look things up on the web with curl")
    parser.add_argument("--context", metavar="TOKENS", help="context size; the maximum of the model if omitted")
    parser.add_argument("--model", help="model id, for example deepseek/deepseek-chat")
    parser.add_argument("--budget", help="dollars per month")
    parser.add_argument("--hours", help="working hours per day")
    parser.add_argument("--port", type=int, help="port of the proxy")
    parser.add_argument("--version", action="version", version=ax.VERSION)
    args = parser.parse_args()
    COLOR = prepare_screen()
    piped = "" if sys.stdin.isatty() or args.proxy else piped_text(args.prompt is not None)
    once = "\n\n".join(filter(None, (args.prompt, piped)))
    if args.prompt is not None and not once:
        raise Failure("The prompt is empty.")
    ready = sys.stdin.isatty() and not once   # someone can answer questions

    app = cli = None
    only_proxy, live, writing = args.proxy, on_screen(), threading.Lock()

    def journal(line):
        """Every event of the proxy goes to the file, and to the output if there is no still screen."""
        line = clean(line)
        with writing:
            with contextlib.suppress(OSError), open(ax.LOG_FILE, "a", encoding="utf-8", errors="replace") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
            if not live:
                print(line, flush=True)

    def listen():
        if app:
            for line in list(app.lines):   # from before
                journal(line)
            app.heard = journal

    def connect():
        """The address of the program that is already open. If there is none, this process becomes it."""
        nonlocal app
        with ax.only_one():
            url = ax.running_copy()
            if not url:
                app = ax.App(window=False)
                app.once = bool(once)
                if only_proxy:
                    listen()
                url = app.open()
        return url

    def reopen():
        url = connect()
        if app and cli and cli.state["running"]:
            with contextlib.suppress(ax.ApiError):   # it kept the proxy running for other apps too
                app.do_proxy_start({})
        return url

    try:
        cli = Cli(Program(connect(), reopen), app)
        if args.web:
            cli.settings["web"] = True
        if args.context:
            cli.settings["context"] = int(cli.number(args.context, 8000, 1e9))
        if args.folder:
            cli.open_folder(args.folder)
        if args.port:
            cli.config(port=args.port)
        if args.proxy_caching:
            with contextlib.redirect_stdout(sys.stderr):   # the output of -p is only the answer
                cli.proxy_caching(args.proxy_caching == "on")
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
        elif not cli.state["has_key"] or not cli.state["id"]:
            raise Failure("Choose a model and enter a key first: run ai-extender-cli.py in a terminal without arguments.")

        if once:
            cli.folder = cli.folder.resolve()
            cli.new_chat()
            cli.chat["settings"]["web"] = args.web   # nobody watches, so it isn't taken from the last chat
            for name in ("cache", "notes"):          # nor are the experimental settings
                cli.chat["settings"].pop(name, None)
            cli.chat["once"] = True                  # and the next chats don't take it from this one
            return 0 if cli.send(once, "all" if args.yes else "read", sys.stdout) else 130
        if not app:
            threading.Thread(target=cli.program.stay, daemon=True).start()
        if args.proxy or cli.wanted is False and not args.agent:
            if not only_proxy:
                only_proxy = True
                listen()
            cli.proxy(True)
            notes = [] if args.proxy else ["The agent is off. To start it: python ai-extender-cli.py --agent"]
            foot = [] if sys.stdin.isatty() else notes   # the screen has a key for it
            over = lambda: app and app.quit.is_set()   # app appears later if this one has to take over
            screen = lambda: cli.watch_proxy(
                [*foot, f"All events: {ax.LOG_FILE.name}, next to the program", "Press Ctrl+C to stop."], over, lambda: app.close())
            if live and app:
                screen()
                return 0
            with contextlib.suppress(Failure):   # without the internet the rest still works
                speeds = ""
                speeds = cli.speeds()
            print("\n".join([*cli.proxy_lines(speeds), *map(dim, notes)]))
            if not app and not cli.state["once"]:
                print("It works in the program that is already open.")
                return 0
            if not app:
                print("It works in another terminal, which is doing one task. This one takes over after it.")
            print("Press Ctrl+C to stop.", flush=True)
            while not over():
                time.sleep(0.5)
                if live and app and app.engine.server:   # it has taken over
                    screen()
                    break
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
            close(app)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failure as e:
        sys.exit(str(e))
    except (KeyboardInterrupt, EOFError):
        sys.exit(130)
