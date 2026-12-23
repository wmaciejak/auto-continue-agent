# Auto-Continue Daemon

<p align="center">
  <img src="assets/logo.svg" alt="Auto-Continue Logo" width="800"/>
</p>

<p align="center">
  <strong>Never let rate limits stop your AI coding flow</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.9+-blue.svg" alt="Python 3.9+"/>
  <img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License: MIT"/>
  <img src="https://img.shields.io/badge/status-active-success.svg" alt="Status: Active"/>
  <img src="https://img.shields.io/badge/dependencies-zero-brightgreen.svg" alt="Zero Dependencies"/>
</p>

---

## 🚀 Overview

**Auto-Continue** is a background daemon that automatically continues your AI coding sessions when you hit rate limits. It monitors [Codex CLI](https://github.com/openai/codex), [OpenCode](https://github.com/opencode-ai/opencode), and [Claude Code](https://github.com/anthropics/claude-code), detects rate limit errors, waits for the reset time, and seamlessly resumes your sessions.

**No more manual intervention. No more lost context. Just continuous productivity.**

## ✨ Features

<table>
<tr>
<td width="50%">

### 🤖 Multi-Tool Support
- **Codex CLI** (OpenAI) — monitors SQLite database
- **OpenCode** — monitors log files
- **Claude Code** (Anthropic) — scans session JSONL files

</td>
<td width="50%">

### ⚡ Smart Detection
- Polls every 30 seconds
- Detects usage/rate limit errors
- Extracts reset times from error messages
- One-minute buffer after reset and five-minute retries

</td>
</tr>
<tr>
<td width="50%">

### 🔄 Automatic Resume
- Codex: local app-server WebSocket (`thread/resume`, then `turn/start`)
- OpenCode: `opencode --continue`
- Claude: `claude --resume <session>`

</td>
<td width="50%">

### 🛡️ Production Ready
- Systemd service integration
- State tracking (no duplicate actions)
- Configurable polling intervals
- Comprehensive logging

</td>
</tr>
</table>

## 📊 How It Works

<p align="center">
  <img src="assets/architecture.svg" alt="Architecture Diagram" width="800"/>
</p>

1. **Monitor** — Scan local data every 30 seconds for limit errors from the past hour.
2. **Schedule** — Persist a separate deadline per session, one minute after the reported reset. Keep scanning other sessions while waiting.
3. **Resume** — On the first poll at or after the deadline, submit a Codex turn or run the relevant CLI. A newer Codex turn cancels the old request.
4. **Retry** — Retry a failed launch, missing Codex turn or renewed Codex usage limit after five minutes, up to ten attempts per incident. A reset reported within the preceding five minutes also triggers a five-minute delay from the error.

Codex verification uses the local thread history. Claude and OpenCode rely on CLI exit status. A timeout or nonzero exit schedules another attempt.

## 📦 Installation

### Prerequisites
- Python 3.9+ (stdlib only, **zero dependencies**)
- Codex CLI and/or OpenCode and/or Claude Code installed
- systemd (for service mode)

### Quick Start

```bash
# Clone the repository
git clone https://github.com/wmaciejak/auto-continue-agent.git
cd auto-continue-agent

# Make daemon executable
chmod +x daemon.py

# Install systemd service
cp auto-continue-daemon.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable auto-continue-daemon.service
systemctl --user start auto-continue-daemon.service

# Check status
systemctl --user status auto-continue-daemon.service
```

## 🎯 Usage

### Run in Foreground

```bash
# Default settings (poll every 30s, INFO logging)
./daemon.py

# Custom poll interval
./daemon.py --poll-interval 60

# Debug mode
./daemon.py --log-level DEBUG
```

### Run as Background Service

```bash
# Start the daemon
systemctl --user start auto-continue-daemon.service

# View logs in real-time
journalctl --user -u auto-continue-daemon.service -f

# Check service status
systemctl --user status auto-continue-daemon.service

# Stop the daemon
systemctl --user stop auto-continue-daemon.service

# Disable autostart
systemctl --user disable auto-continue-daemon.service
```

## ⚙️ Configuration

Edit constants at the top of `daemon.py`:

```python
# Polling interval (seconds)
DEFAULT_POLL_INTERVAL = 30

# Default wait time when reset time not in error (minutes)
DEFAULT_WAIT_MINUTES = 60

RESET_BUFFER = 60
RETRY_INTERVAL = 5 * 60
MAX_ATTEMPTS = 10

# Use the default wait if the calculated reset exceeds 26 hours
MAX_WAIT_SECONDS = 26 * 60 * 60
```

### State File

The daemon saves pending jobs and attempt counts in `~/.local/state/auto-continue-daemon.json` under `pending`. The `continued_sessions` entries record the last handled event and its outcome per session. Restarting the daemon preserves deadlines and retry counts.

## 🔧 Supported Tools

<div align="center">
<table>
<tr>
<td align="center">
  <img src="assets/codex-icon.svg" width="80" alt="Codex"/>
  <br/>
  <strong>Codex CLI</strong>
  <br/>
  <small>OpenAI's coding agent</small>
  <br/>
  <code>thread_history_1.sqlite</code>
  <br/>
  <code>usageLimitExceeded</code>
</td>
<td align="center">
  <img src="assets/opencode-icon.svg" width="80" alt="OpenCode"/>
  <br/>
  <strong>OpenCode</strong>
  <br/>
  <small>AI coding assistant</small>
  <br/>
  <code>opencode.log</code>
  <br/>
  <code>usage limit exceeded</code>
</td>
<td align="center">
  <img src="assets/claude-icon.svg" width="80" alt="Claude"/>
  <br/>
  <strong>Claude Code</strong>
  <br/>
  <small>Anthropic's coding agent</small>
  <br/>
  <code>~/.claude/projects/*/*.jsonl</code>
  <br/>
  <code>usage limit reached</code>
</td>
</tr>
</table>
</div>

## 🐛 Troubleshooting

### Daemon not detecting errors

```bash
# Check data sources exist
ls -lh ~/.codex/thread_history_1.sqlite
ls -lh ~/.local/share/opencode/log/opencode.log
ls -lh ~/.claude/projects/

# Run with debug logging
./daemon.py --log-level DEBUG
```

### Codex resume failing

Check that the local Codex app-server is running and its control socket is accessible. Check the user journal for errors from `thread/resume` or `turn/start`.

### OpenCode resume failing

```bash
# Verify opencode is in PATH
which opencode

# Check session exists
sqlite3 ~/.local/share/opencode/opencode.db "SELECT id, title FROM session_v2 WHERE id='<session-id>';"
```

### Claude resume failing

```bash
# Verify claude is in PATH
which claude

# Check session files exist
ls ~/.claude/projects/*/

# Test manual resume
claude --resume <session-id>
```

### Reset to clean state

```bash
# Clear state file
rm ~/.local/state/auto-continue-daemon.json

# Restart daemon
systemctl --user restart auto-continue-daemon.service
```

## 📄 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## 🙏 Acknowledgments

- [Codex CLI](https://github.com/openai/codex) — OpenAI's coding agent
- [OpenCode](https://github.com/opencode-ai/opencode) — AI coding assistant
- [Claude Code](https://github.com/anthropics/claude-code) — Anthropic's coding agent
- Python standard library — zero dependencies FTW!

## 📮 Contact

- **Author**: Wojciech Maciejak
- **GitHub**: [@wmaciejak](https://github.com/wmaciejak)
- **Repository**: [auto-continue-agent](https://github.com/wmaciejak/auto-continue-agent)

---

<p align="center">
  <strong>Made with ❤️ for uninterrupted AI coding sessions</strong>
</p>

<p align="center">
  <sub>If this project helps you stay productive, consider giving it a ⭐ on GitHub!</sub>
</p>
