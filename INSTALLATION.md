# Install and use

Choose a plugin in the [README](README.md#choose-a-plugin). You can install entries from this repository's custom marketplace; these steps do not require the plugins to be published in the universal public directory.

## ChatGPT desktop app / Codex

Open **Plugins** in the ChatGPT desktop app. If `coryking-plugins` is already available in the marketplace source picker, select it, open **project-mining** or **engineering-loop**, and install. Start a new chat after installation.

If the marketplace source is missing, register this GitHub repository once from a terminal with Codex installed:

```sh
codex plugin marketplace add coryking/coryking-plugins
```

Restart the ChatGPT desktop app, open **Plugins**, and choose the new source. This adds a custom catalog; installation still happens through the plugin directory. [OpenAI's marketplace guide](https://developers.openai.com/plugins/build/plugins) describes local and Git-backed sources and their availability by surface.

For a terminal alternative, start `codex` and enter `/plugins`. Select the marketplace, inspect the plugin, and install it there. The [official plugin usage guide](https://learn.chatgpt.com/docs/plugins) covers the desktop directory and CLI browser.

This repository includes native Codex manifests for project-mining and engineering-loop. The other entries currently ship Claude Code packages.

## Claude Code

Inside Claude Code, add the marketplace:

```text
/plugin marketplace add coryking/coryking-plugins
```

Open `/plugin` to browse and install the entries you want. To install the history plugin directly:

```text
/plugin install project-mining@coryking-plugins
```

Start a new Claude Code session after installation.

## Requirements and first use

The history tools in project-mining use `uv` to run a Python 3.11+ MCP server. `uv` must be available in the execution environment. Searching Codex history also needs the `zstd` program (`brew install zstd` or `apt install zstd`), because Codex compresses chats it has not used for about a week; without it, a search that reaches one fails and says so. The other plugins primarily provide skills and agent workflows; their required tools depend on the task.

By default, cc-explorer reads the Claude Code and Codex records on the machine running its server. To also read another store of Codex-format rollouts, such as an app that keeps its agent transcripts that way, set `CC_EXPLORER_CODEX_HOMES` to its folder (a path list) in the server's environment.

To search history on your other computers as well, install the plugin on each one and set `CC_EXPLORER_HOSTS` in the server's environment to a comma-separated list of SSH hosts. Each computer reads its own files over your existing SSH setup; nothing is copied, and results from all of them come back as one answer. When a computer cannot be searched, the result says what is missing. Keep the plugin on the same version everywhere: computers on versions that do not match report each other as not searched.

```text
CC_EXPLORER_HOSTS=laptop=my-ssh-alias,workstation
```

Name each entry after the computer's hostname, adding `=ssh-alias` when SSH knows it by another name. A computer skips its own entry, so the same list works everywhere. SSH must connect without a prompt. If one harness's history already syncs between your computers, set `CC_EXPLORER_HOST_HARNESSES` to the other (for example `codex`) to avoid duplicate hits. `CC_EXPLORER_REMOTE_COMMAND` overrides how cc-explorer is started on the other end, and `CC_EXPLORER_HOST_TIMEOUT` (default 600 seconds) limits how long a call waits for other computers. If you configure the server yourself in Codex, set its `tool_timeout_sec` higher than that; Codex gives up after 300 seconds by default.

cc-explorer logs warnings, failures and how long each call took to `cc-explorer.log`, in `~/.local/state/cc-explorer/log/` on Linux and `~/Library/Logs/cc-explorer/` on macOS. The log leaves out search terms and conversation text. When another computer could not be searched, this is where SSH's own error is. cc-explorer never trims the file, so it keeps growing unless the system rotates it. Replace `YOU` in one of these and install it as root:

```text
# Linux: /etc/logrotate.d/cc-explorer
/home/YOU/.local/state/cc-explorer/log/cc-explorer.log {
    su YOU YOU
    weekly
    maxsize 10M
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    create 0600 YOU YOU
}
```

```text
# macOS: /etc/newsyslog.d/cc-explorer.conf
/Users/YOU/Library/Logs/cc-explorer/cc-explorer.log  YOU:staff  600  8  10240  168  BJN
```

Start with a concrete history question from the [README examples](README.md#read-your-agent-history).

After installation, skills become available in a new chat or session. If tools are unavailable, check that the plugin is installed and enabled, that any required runtime is available, and that you started a new session. Optional session interviews additionally require a compatible resume operation; ordinary history search does not. See the bundled [conversation-copy guide](project-mining/skills/cc-explorer/references/conversation-copies.md).

## Updates

Use your host's plugin manager to manage the installed plugin. In Claude Code, the terminal equivalent is:

```sh
claude plugin marketplace update coryking-plugins
claude plugin update project-mining@coryking-plugins
```

For a Codex Git marketplace added with the command above, refresh its catalog with `codex plugin marketplace upgrade coryking-plugins`, then use **Plugins** or `/plugins` to manage the installed entry. Start a new chat/session after an update. Developer checkouts and stale local CLI caches have a separate procedure in [CONTRIBUTING.md](CONTRIBUTING.md#local-plugin-loading).
