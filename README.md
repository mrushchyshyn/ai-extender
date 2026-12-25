<div align="center">

<img src="docs/icon.svg" width="88" alt="">

# AI Extender

**AI that never stops, on a budget you set.**

[Web page](https://mrushchyshyn.github.io/ai-extender/) · [Download](https://github.com/mrushchyshyn/ai-extender/releases/latest) · [Get an API key](https://openrouter.ai/settings/keys)

</div>

![The model list with the speeds a budget allows](docs/models.png)

Give an AI agent $10 and it may burn through it overnight, then stop halfway through the job.
AI Extender turns a monthly budget into a **speed**. The model reads and answers just slowly enough
for the money to last the whole month, however long it works.

It doesn't make AI cheaper: the same money buys the same tokens. It spreads them evenly.

## Who it's for

- Agents that run for hours or around the clock
- Background jobs: translation, summaries, processing documents
- Anyone with a few dollars a month who wants to know what they can really get for it

If you want instant replies, or only send a few messages a day, a plain spending limit on your key will suit you better.

## Quick start

**In the browser.** Open the [web page](https://mrushchyshyn.github.io/ai-extender/), set your budget and hours, pick a model and open the chat.

**As a program.** It adds the proxy for other apps, a files panel and a terminal.

| System | Download |
| --- | --- |
| Windows | [AI-Extender-Windows.exe](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Windows.exe) |
| macOS (Apple silicon) | [AI-Extender-macOS.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-macOS.zip) |
| Linux (x64) | [AI-Extender-Linux.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Linux.zip) |
| Any, with Python 3.9+ | [AI-Extender-Python.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Python.zip), then `python ai_extender.py` |
| Terminal, with Python 3.9+ | [AI-Extender-Python.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Python.zip), then `python ai-extender-cli.py` |

The programs aren't signed, so Windows SmartScreen or macOS Gatekeeper will warn you the first time.
Put the program in a folder of its own: it keeps its data next to itself.

## In the terminal

`ai-extender-cli.py` is the same proxy and chat without a window. It comes in AI-Extender-Python.zip and
shares the key, settings, chats and spending with the program in the same folder.

```
python ai-extender-cli.py                 # chat, with the proxy working beside it
python ai-extender-cli.py C:\project     # the same, with the files of this folder
python ai-extender-cli.py --proxy         # only the proxy, for a server for example
python ai-extender-cli.py -p "Question"   # one answer, for scripts; text can also be piped in
```

The first start goes through all the settings: key, budget, hours, port and model. The model is chosen from the full list
with speeds; type a part of the name to search. `/setup` and `/model` open them again, `/help` lists the commands.
`--model`, `--budget`, `--hours` and `--port` change the saved settings.

Every answer ends with the same bars as in the window: spent this month, worked today and worked this month.

- `/profiles` switches to another budget or adds one. Each has its own chats, limits and bars
- `/folder path` changes the folder, which is the current one at the start
- `/file` adds a file from the folder to the next message, or write `@name` in the message
- `/save` writes the code of the last answer to files. It suggests names and asks before replacing a file

## Use it in Claude Code, Codex and OpenCode

Press **Start proxy** in the program, then click the button of your app next to **Use it in** and copy the commands.
Each app gets a settings file of its own, so its usual settings and sign-in stay as they are:

| App | Settings file | Start it with |
| --- | --- | --- |
| Claude Code | `~/.ai-extender/claude.json` | `claude --settings ~/.ai-extender/claude.json` |
| Codex | `~/.codex/ai-extender.config.toml` | `codex --profile ai-extender` |
| OpenCode | `~/.ai-extender/opencode.json` | `opencode` with `OPENCODE_CONFIG` set to that file |

Choose a model that can use tools. These apps send 10,000 to 22,000 tokens with the very first message and
repeat them at every step, so on a small budget each step takes a while.
Claude Code is made for Claude models; other models may work worse in it.

## Connect another app

Point any OpenAI-compatible app at the proxy:

```
Base URL: http://127.0.0.1:8787/v1
API key:  anything
```

The model always comes from the program, whatever the app asks for. Requests wait in a queue instead of failing.

| Request | Format |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions |
| `POST /v1/responses` | OpenAI Responses |
| `POST /v1/messages` | Anthropic Messages (its base URL has no `/v1`) |
| `GET /v1/models` | The chosen model |

## How it works

Every second of work may cost at most

```
r = budget / (31 days × hours per day × 3600)
```

so the reading speed is `r / input price` and the answer speed is `r / output price`.

For example, $10 a month at 8 hours a day is about $0.0000112 a second. For a model that costs
$0.03 per million output tokens, that is an answer speed of 373 tokens per second.

1. The prompt goes to the model at once, while the program waits as long as reading should take.
2. The answer is shown no faster than the allowed speed.
3. Once the real cost is known, the rest of the answer is paced by it. Anything left over delays the next request.

When a profile's budget for the month is used up, its requests are refused until the next month.
Each budget has its own limit, so two $10 profiles can spend $20 together. The last request before the limit may go slightly over it.
For a hard cap, also set a limit on the key at OpenRouter.

## Your key and your data

- Messages and the key go only to OpenRouter, which passes messages on to the model's provider. The project has no servers.
- No hidden instructions are added to your messages.
- On the web page, the key and chats are kept in your browser's localStorage. In the program, they are in `ai_extender_*.json` files next to it. **Both are unencrypted**, so don't share those files.
- The web page also loads its font from Google Fonts.
- The terminal runs code on your computer with your permissions. Read code written by a model before you run it.

## Development

There are three source files and no dependencies: `ai_extender.py` (proxy and program), `index.html` (web page and interface) and `ai-extender-cli.py` (terminal chat).

```
python ai_extender.py               # run
python -m unittest discover tests   # test
```

To build the program yourself:

```
pip install pyinstaller
pyinstaller --onefile --windowed --name AI-Extender --icon docs/icon.ico --add-data "index.html:." ai_extender.py
```

Pushing a tag such as `v1.0.0` builds all versions and prepares a draft release.

## License

[MIT](LICENSE). Model logos belong to their owners. The project isn't affiliated with OpenRouter.
Quality scores come from [Artificial Analysis](https://artificialanalysis.ai/).
