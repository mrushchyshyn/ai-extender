# Changelog

## 1.3.4

- The key `1` on the screen of `--proxy` opens Claude Code in its manual mode, where it asks you before it changes files or runs commands. In its auto mode, now the usual one, it sends an extra request to the model before a command and gives up when the answer is slow, so on a small budget commands were not run
- Fixed: when the CLI was started from Git Bash on Windows, OpenCode opened with the key `3` worked in the folder of Git Bash instead of the chosen one

## 1.3.3

- `ai-extender-cli.py --proxy` shows one still screen instead of a growing list: the model, the profile with its bars and tokens, what the proxy is doing now and its last 10 events. All the events are kept in `ai_extender_proxy.log`
- On this screen the keys `1` to `4` open Claude Code, Codex, OpenCode or the AI Extender agent in a new window: choose a folder, and the rest is already set up
- The keys `5` and `6` there change the model and the profile of the proxy, or add a new profile, and `7` turns caching for other apps on or off. The apps go on with the changes from the next request
- Fixed: a budget of 0, which means no limit, kept the slow speeds of the budget before it when chosen in the terminal
- A profile added in the terminal stays in the list even before it is used
- In **Use it in** the first button is now called **AI Extender chat/agent**, and OpenCode has its logo

## 1.3.2

- Experimental, off by default: caching for other apps. Claude Code, Codex and OpenCode reread their conversations faster, because providers charge less for what they have just read. Turn it on in the settings, with `/proxy caching on` in the terminal, or with `--proxy-caching on`

## 1.3.1

- The settings no longer show made-up speeds before a model is chosen. In a new installation they are unlimited until there is a budget
- Config files can't be downloaded or imported any more: the program keeps its settings by itself. On the web page the key is asked for only when a chat needs it
- An old config file without a key no longer stops the program from saving its settings

## 1.3.0

- Two experimental settings of the agent, both off by default. **Enable caching**: the agent rereads the conversation faster, because providers charge less for what they have just read. **Smart summarizing**: in long tasks the agent writes short notes and reads them instead of its older steps.
- The speeds in the list of models and in the chat are now those of the cheapest provider, the one that gets the requests. Before, they followed the only price that OpenRouter's list has for a model, often that of a dearer provider. The time of reading also follows the price of the cheapest provider from the start, so a high price in that list no longer slows it down.
- A click on a file shows it below the list, in place of the terminal, with line numbers and coloured code; Markdown is shown formatted. It follows the agent's changes. **Send to chat** adds the file to the message, as the click did before.
- Below the limits of a profile there is now the number of all tokens it has used, input, cached and output together. It adds up over all models and months. In the CLI it is below the bars, and `/tokens` shows each kind for every budget. The count starts with this version.
- Fixed: when choosing a model for the agent, the window always said that the current model can't use tools.
- Fixed: a request cut off by closing the program or reloading the web page is now counted too.

## 1.2.1

- The hours of a day are counted by the clock, exactly as the bar shows them, and the budget by the money spent
- A simpler side panel: one profile with its two limits and its chats. The other profiles open in their own window
- The agent works until the task is done: there is no limit of 60 steps by default
- If the connection to the agent is lost for a moment, the chat finds it again instead of showing an error
- If a provider ends an answer while the model is still thinking, the request goes to another provider
- The length of a prompt is estimated more exactly, so the speeds keep closer to the budget
- Long changes and outputs show the right number of hidden lines

## 1.2.0

- **Agent.** The program and the terminal can now do whole tasks: read, write, move and delete files in your folder, run commands and tests, and fix what fails. Changes to files can be undone; commands and deletions ask first.
- The window has two modes, Chat and Agent. The files panel, the terminal and saving code to files are now only in Agent; Chat is only a conversation. In the terminal, the AI Extender CLI agent replaces the old chat, and the setup asks whether you want to try it.
- Everything the agent is told can be read in the settings or with `/instructions`.
- Optional web search for the agent. It uses `curl` on your computer and costs nothing extra.
- A long conversation is shortened by itself when the context is full. The context is the maximum of the model unless you set a smaller one.
- **No more pauses.** The budget is now kept only by the reading and answer speeds. If a request costs more than planned, the next answers come a little slower instead of waiting.
- Requests go to the cheapest provider of the model and, if it can't take them, to the next cheapest one. Both speeds follow the real prices of the provider.
- A large piece of code or reasoning appears gradually instead of all at once.

## 1.1.0

- The chat draws LaTeX formulas, ~~struck-out text~~ and checkboxes, and follows column alignment in tables.

## 1.0.0

First public release.

- Local OpenAI-compatible proxy for OpenRouter that paces reading and answering to a monthly budget
- Chat and proxy in the terminal: ai-extender-cli.py
- Ready commands for using it in Claude Code, Codex and OpenCode
- Model list sorted by the speed your budget allows, with prices updated automatically
- Chat on the web page and in the program, with saved chats and profiles
- Separate limits, usage bars and queue for every profile
- Files panel and terminal in the program
- Dark and light themes
