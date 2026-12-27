# Changelog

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
