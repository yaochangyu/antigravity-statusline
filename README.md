# Antigravity Statusline

[English](README.md) | [繁體中文](README.zh-TW.md)

A customizable Python statusline script for `antigravity-cli` (and Claude Code environments) that displays the current directory and Git branch, API rate limits, today's and this month's token usage, the current session's token usage, session duration, agent state, and active agent skills.

![Antigravity Statusline Demo](demo.png)

## Features

- **Directory, Git Status & Title**: Displays the full directory path, current branch, dirty status (`*`), ahead/behind commits (with a 3s `git status` timeout, 1s `git rev-parse` fallback, and 5s result cache), and `conversation_title`.
- **Model-Aware Rate Limits**: Shows the active model (with `plan_tier` when available), used quota percentages (`%`), and reset countdowns for 5-hour and Weekly limits with custom progress bars (consistent with Orca/Claude statusline, turning red when quota is exhausted).
  - Automatically adapts quotas based on the active model: Argon models (such as `Orchestrator (Argon)` or `Gemini 4 Argon`) do not have a 5-hour quota limit, so the 5h indicator is omitted and only `argon-wk` is displayed; standard `5h` and `wk` limits are shown for Gemini and 3P models.
- **Usage Monitoring**: Shows today's and this month's token usage (`↑` input including cache, `↓` output) from `ccusage`, cached in the background. Hidden when `ccusage` is unavailable.
- **Context, Session Tokens & Cache**: Shows context usage percentage and window size (e.g. `17%/1.0M`), an `⚠>200k` warning when exceeding 200k tokens, current session input (`↑`) and output (`↓`) tokens, plus offline cache hit rate (`cache:%`) computed from the session transcript.
- **Activity**: Shows tool call count, artifact count, step count, and (when non-zero) compaction count (`Compact:`) and error count (`Err:`) from the session transcript.
- **Session, Agent State & Environment**: Shows session duration in minutes, agent state (`idle`, `working`, `tool_use`, `reviewing`, `authenticating`, `initializing`, or `error`, colored by state), execution mode (`mode:`), `[sandbox]` indicator when enabled, subagent counts (`sub:`), and background `tasks:` count.
- **Responsive Truncation**: Automatically truncates overly long lines based on `terminal_width` (ANSI- and CJK-aware) to prevent wrapping in narrow terminals.
- **Active Skills**: Dynamically parses the session transcript to show the currently running skill (e.g. `write-yaochangyu-style`).
- **Requirements for usage**: `today` / `month` need `ccusage` to be runnable with `npx --no-install ccusage`; without it they are hidden.
- **ANSI Colors**: Consistent visual color schemes matching premium dark/gray themes.

## Prerequisites

- **Python 3**: The statusline renderer requires Python 3. You can verify if it's installed by running `python3 --version`.
  - On Ubuntu/Debian: `sudo apt update && sudo apt install -y python3`
  - On macOS: `brew install python`
  - On Windows (WSL): `sudo apt install python3`

## Installation

### AI Agent Installation Prompt

If you are using an AI coding assistant (like Antigravity or Claude Code), you can copy and paste the following prompt to let the agent do the installation for you:

> Please install the antigravity-statusline repository for me by running this remote Python installer:
> `python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/install.py').read())"`
> After running, verify the statusLine settings in my `~/.gemini/antigravity-cli/settings.json` file.

### 1. Remote Installation (Recommended)

You can run the installer directly using Python without cloning the repository:

```bash
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/install.py').read())"
```

### 2. Local Installation (For Developers)

If you plan to customize the statusline, clone the repository and run the local installer:

```bash
git clone https://github.com/yaochangyu/antigravity-statusline.git
cd antigravity-statusline
python install.py
```

## How It Works & Configuration

By default, `antigravity-cli` reads its settings from `~/.gemini/antigravity-cli/settings.json`. To execute a custom statusline script, the `"statusLine"` block must be configured to point to `statusline.py`.

The installation script automatically configures this for you. If you wish to configure it manually, add the following to your `settings.json` (automatic updates are built into `statusline.py` itself, so no extra `autoUpdate` flag is required):

```json
{
  "statusLine": {
    "type": "command",
    "command": "python ~/.gemini/antigravity-cli/scratch/statusline.py",
    "enabled": true
  }
}
```

> [!NOTE]
> - On Unix/Linux/macOS systems, the installation script configures the command to use `python3` instead of `python` to match the default platform command.
> - On Windows, `~` is not expanded in `settings.json`. The installation script automatically configures the absolute path wrapped in quotes (e.g., `python "C:/Users/<Username>/.gemini/antigravity-cli/scratch/statusline.py"`).

## Update

The script features a background, non-blocking auto-update check that runs every **6 hours** against GitHub `main` using **HTTP `ETag` (`If-None-Match`) + `SHA-256`**:

- If the remote file is unchanged, GitHub returns `304 Not Modified` without re-downloading `statusline.py`.
- If a new version is detected and your installed `statusline.py` is a regular file, it atomically replaces itself in the background; if it is a symlink (developer workspace), it skips overwriting and displays `(🌟Update Available)` next to the session duration.

### 1. Upgrade from Older Versions / Remote Update (No git clone needed, Recommended)

If you have an older version installed (before built-in ETag/SHA-256 auto-update was introduced), or do not wish to clone the repository, run the following one-line Python command directly. It downloads the latest `statusline.py` from GitHub and overwrites your local installation while keeping your existing `settings.json` intact:

```bash
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/update.py').read())"
```

> [!TIP]
> - On Linux / macOS / WSL systems where the default command is `python3`, replace the beginning with `python3 -c ...`.

### 2. AI Agent Update Prompt

If you are using an AI coding assistant (like Antigravity or Claude Code), you can copy and paste the following prompt to let the agent update the statusline for you:

> Please update antigravity-statusline to the latest version by running this remote Python update script:
> `python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/update.py').read())"`

### 3. Local Update (For Developers with a cloned repository)
If you previously cloned the repository, simply pull the latest changes and run the updater:

```bash
git pull origin main
python update.py
```

## Uninstallation

### 1. Remote Uninstallation
You can run the uninstaller directly from GitHub:

```bash
python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/yaochangyu/antigravity-statusline/main/uninstall.py').read())"
```

### 2. Local Uninstallation
Run the uninstaller script in the cloned repository directory:

```bash
python uninstall.py
```

