<div align="center">

<img src="docs/icon.svg" width="88" alt="">

# AI Extender

**AI that never stops, on a budget you set.**

[Web page](https://mrushchyshyn.github.io/ai-extender/) · [Download](https://github.com/mrushchyshyn/ai-extender/releases/latest) · [Get an API key](https://openrouter.ai/settings/keys)

</div>

<table>
<tr>
<td width="50%"><img src="docs/program.png" alt="The program with the Start proxy button and the speeds a budget allows"></td>
<td width="50%"><img src="docs/proxy.png" alt="The proxy for other apps in the terminal"></td>
</tr>
</table>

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

**As a program.** It adds the [agent](#the-agent) with a files panel and a terminal, and the proxy for other apps.

| System | Download |
| --- | --- |
| Windows | [AI-Extender-Windows.exe](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Windows.exe) |
| macOS (Apple silicon) | [AI-Extender-macOS.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-macOS.zip) |
| Linux (x64) | [AI-Extender-Linux.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Linux.zip) |
| Any, with Python 3.9+ | [AI-Extender-Python.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Python.zip), then `python ai_extender.py` |
| Terminal, with Python 3.9+ | [AI-Extender-Python.zip](https://github.com/mrushchyshyn/ai-extender/releases/latest/download/AI-Extender-Python.zip), then `python ai-extender-cli.py` |

The programs aren't signed, so Windows SmartScreen or macOS Gatekeeper will warn you the first time.
Put the program in a folder of its own: it keeps its data next to itself.

## The agent

In the program, switch from **Chat** to **Agent** and attach a folder. The agent does the task itself: it looks through
the files, writes and changes them, runs commands and tests, and fixes what fails. It works with any model that can use tools.

![The agent in the program](docs/agent.png)

- **It works in the folder you attach.** Its file tools can't leave it. Commands can, so each one asks first, unless you allow them all in the chat.
- **Changes to files can be undone.** Undo puts back what the agent changed, moved or deleted itself, but not what a command did. Deleting asks first.
- **Web search is optional** and off at first. The agent opens pages with `curl` on your computer, so it costs nothing extra. Some search sites block it, so results are weaker than Google's.
- **Long conversations are shortened by themselves** when the context is full. The context is the maximum of the model unless you set a smaller one.

Every step rereads the whole conversation, so long tasks are slow on a small budget. A smaller context makes them faster.

### Experimental settings

Two settings of the agent can make long tasks much faster. Both are off at first: turn them on in the chat's settings, or with
`/caching on` and `/smart on` in the terminal. They change nothing for ordinary chats and other apps. Caching for
other apps has [its own setting](#faster-steps-in-long-tasks).

- **Enable caching.** Providers charge less for the part of a prompt they have just read. The reading speed then follows this real price,
  and the request goes to the provider where the next steps together should cost the least, so the answer itself may come more slowly.
  If a provider has forgotten the prompt, the request costs the full price and the next answers make up for it. The budget is still kept only by the two speeds.
- **Smart summarizing.** When rereading the older steps has cost more than notes would, the agent is asked to write short notes in its next answer.
  From then on it reads your messages, its notes and its last steps. Small details may get lost, and then it reads the files again.
  The saved chat stays whole: turn the setting off, and the agent sees all of it again.

## In the terminal

`ai-extender-cli.py` is the same agent and proxy without a window. It comes in AI-Extender-Python.zip and
shares the key, settings, chats and spending with the program in the same folder.

```
python ai-extender-cli.py                # the agent in the current folder, with the proxy working beside it
python ai-extender-cli.py C:\project     # the same, in this folder
python ai-extender-cli.py --proxy        # only the proxy, for a server for example
python ai-extender-cli.py -p "Task"      # one task, for scripts; text can also be piped in
```

With `-p` the agent only reads files. `--yes` lets it change them and run commands without asking, `--web` lets it search the web.

The first start goes through all the settings: key, budget, hours, port and model, then asks whether you want to try the agent
or only need the proxy. The model is chosen from the full list with speeds; type a part of the name to search.

With `--proxy` the terminal shows one still screen: the model, the profile with its bars, what the proxy is doing now and its last 10 events.
Press `1`, `2`, `3` or `4` on this screen to open Claude Code, Codex, OpenCode or the AI Extender agent in a new window, already set up for the proxy.
Press `5` to choose another model, `6` to choose or add a profile and `7` to turn [caching](#faster-steps-in-long-tasks) on or off. The proxy works with them from the next request on.
The apps don't need a restart, unless the new model holds fewer tokens: they learn its context size when they start.
The same from another terminal: `python ai-extender-cli.py --proxy --model qwen/qwen3.7-flash --budget 20 --hours 8`, with any of the three options.
All the events are kept in `ai_extender_proxy.log` next to the program. The proxy doesn't write prompts and answers there, but an error from a provider
may quote a part of a prompt. The file can be deleted at any time.
If the output goes to a file or another program, or `NO_COLOR` is set, the events are printed line by line.

Every answer of the agent ends with three bars: spent this month, worked today and worked this month. The tokens used so far are below them.

| Command | |
| --- | --- |
| `/undo` | put back the files changed by the last answer |
| `/web on` | let the agent look things up on the web |
| `/allow all` | run commands without asking |
| `/context 32000` | use a smaller context |
| `/caching on`, `/smart on` | [experimental settings](#experimental-settings) for faster long tasks |
| `/tokens` | show all the tokens used so far: input, cached and output |
| `/model`, `/profiles` | switch to another model or budget |
| `/instructions` | show everything the agent is told |
| `/help` | list all the commands |

## Use it in Claude Code, Codex and OpenCode

Press **Start proxy** in the program, then click the button of your app next to **Use it in** and copy the commands.
Each app gets a settings file of its own, so its usual settings and sign-in stay as they are:

| App | Settings file | Start it with |
| --- | --- | --- |
| Claude Code | `~/.ai-extender/claude.json` | `claude --settings ~/.ai-extender/claude.json` |
| Codex | `~/.codex/ai-extender.config.toml` | `codex --profile ai-extender` |
| OpenCode | `~/.ai-extender/opencode.json` | `opencode` with `OPENCODE_CONFIG` set to that file |

In the terminal it takes one key: start `python ai-extender-cli.py --proxy`, press the number of the app and choose a folder.
The settings are then written by themselves; Codex gets them in its command, without a file.

Claude Code opened this way asks you before it changes files or runs commands. Its auto mode doesn't fit a small budget: before a command
it sends the model an extra request with the whole conversation, and when the answer is slow, the command isn't run.
Press Shift+Tab in Claude Code to let it change files without asking, or set another `defaultMode` in `~/.ai-extender/claude.json`; your choice there stays.

Choose a model that can use tools. These apps send 10,000 to 22,000 tokens with the very first message and
repeat them at every step, so on a small budget each step takes a while.
Claude Code is made for Claude models; other models may work worse in it.

### Faster steps in long tasks

An experimental setting, off at first: **Enable caching for other apps** in the program's settings, key `7` on the screen of `--proxy`, `/proxy caching on` in the terminal,
or `python ai-extender-cli.py --proxy --proxy-caching on`. It works as [the agent's caching](#experimental-settings): the reading speed follows
the lower price that providers charge for the part of a prompt they have just read. The app needs no changes, and nothing is added to what the model reads.
Without this setting a cache still saves money, but the steps don't get faster.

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
3. Once the real cost is known, the rest of the answer is paced by it. If something is left over, the next answers come a little slower.
4. The length of a prompt is estimated first. The real number of tokens corrects the estimates for the next prompts.

The budget is kept only by these two speeds: the program never pauses to save money.
Requests of one budget are served one after another.

Requests go to the cheapest provider of the model. If it can't take a request, the next cheapest one gets it. The order depends on
the size of the prompt, because some providers are cheap to write and dear to read. A dearer provider makes both speeds lower and a cheaper one
makes them higher. The list of models shows the speeds of the provider that is the cheapest for a prompt of 10,000 tokens. The cheapest provider may run a compressed version of the model, or an open model in a slower half-price tier.

When a profile's budget for the month is used up, its requests are refused until the next month.
The hours of a day are counted by the clock, from sending a message to the end of its answer; the time when the agent runs commands isn't counted.
When they are used up, the requests are refused until the next day.
Each budget has its own limit, so two $10 profiles can spend $20 together. The last request before the limit may go slightly over it.
For a hard cap, also set a limit on the key at OpenRouter.

## Your key and your data

- Messages and the key go only to OpenRouter, which passes messages on to the model's provider. The project has no servers.
- No hidden instructions are added to your messages. The agent does need instructions, about 1,500 tokens with its tools; you can read them all in the settings or with `/instructions`.
- On the web page, the key and chats are kept in your browser's localStorage. In the program, they are in `ai_extender_*.json` files next to it. **Both are unencrypted**, so don't share those files.
- The web page also loads its font from Google Fonts.
- The agent keeps copies of the files it replaces in the `ai_extender_copies` folder next to the program for 30 days, so that they can be put back.
- The agent and the terminal run commands on your computer with your permissions. Read a command before you allow it.

## Development

There are three source files and no dependencies: `ai_extender.py` (proxy and program), `index.html` (web page and interface) and `ai-extender-cli.py` (terminal agent).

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
