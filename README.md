# tg-claude-bot

> Bridge Telegram → Claude Code via the official Agent SDK. Use your existing **Claude Pro/Max subscription** instead of paying for the API. Supports persistent sessions, forum topics, model switching, and conversation resume after restarts.

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Powered by Claude](https://img.shields.io/badge/powered%20by-Claude-d97757)](https://claude.com)

---

## Why this exists

Anthropic released the [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk) which lets you spawn programmatic Claude Code sessions from any program — and this remains permitted under their ToS as a personal local tool, even after the April 2026 third-party harness restriction.

This bot wraps the SDK with a Telegram interface so you can:
- Talk to Claude from your phone, anywhere
- Keep multiple parallel conversations (one per Telegram forum topic)
- Resume conversations after bot restart (sessions persisted to disk)
- Switch models on the fly (Opus / Sonnet / Haiku)
- All this **without paying API fees** — uses your existing Claude subscription via the local `claude` CLI

---

## Features

| Feature | Description |
|---|---|
| 🔐 **Whitelist auth** | Only allowlisted Telegram user IDs can DM the bot |
| 🧵 **Forum topics** | Each topic in a Telegram supergroup = isolated Claude session |
| 💾 **Persistent sessions** | Conversation UUIDs saved to `sessions.json`; survives restarts via `resume=` |
| 🔁 **Token-level streaming** | Telegram message edits in real-time as Claude generates |
| 🎛️ **Model switching** | `/model opus`, `/model sonnet`, `/model haiku` per session |
| 📦 **Smart message splitting** | Long replies auto-split on paragraph/line boundaries; >20k chars → file |
| 🔄 **Multi-session per chat** | `/new`, `/switch`, `/list`, `/stop` to manage parallel conversations |
| 🚀 **systemd-ready** | Auto-restart on failure, journald logging |

---

## Architecture

```
┌──────────────┐     polling      ┌──────────────────┐
│  Telegram    │ ←──────────────→ │  tg_claude_bot   │
│  user (you)  │                  │  (Python, async) │
└──────────────┘                  └────────┬─────────┘
                                           │ Agent SDK
                                           │ (subprocess)
                                           ▼
                                  ┌──────────────────┐
                                  │  claude (CLI)    │
                                  │  uses your local │
                                  │  Pro/Max OAuth   │
                                  └──────────────────┘
```

- **No API key needed.** The bot launches the local `claude` binary via the Agent SDK; the CLI uses credentials from `~/.claude/.credentials.json` (set up via `claude auth login`).
- **No external services.** Everything runs on your machine. Only network calls: Telegram API + Claude API (through the CLI).

---

## Quick start

### Prerequisites
- Python 3.10+
- A Claude Pro or Max subscription (Free tier won't work for the CLI)
- The Claude CLI installed and logged in: see [installing Claude Code](https://docs.claude.com/en/docs/claude-code/setup)
  ```bash
  claude auth login    # follow the OAuth flow
  claude auth status   # should show subscriptionType: pro or max
  ```
- A Telegram bot token from [@BotFather](https://t.me/botfather)

### Install

```bash
git clone https://github.com/YOUR_USERNAME/tg-claude-bot.git
cd tg-claude-bot

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Configure

```bash
cp config.json.example config.json
```

Edit `config.json` and fill in:
- `bot_token` — from BotFather
- `whitelist_user_ids` — your Telegram user ID (find it via [@userinfobot](https://t.me/userinfobot))
- `claude_model` — default model (`claude-sonnet-4-6` is a good balance)

### Run

```bash
python3 tg_claude_bot.py
```

Open your bot in Telegram, send `/start`, and you're talking to Claude.

### Optional: run as a systemd service

```bash
# Edit tg_claude_bot.service — replace YOUR_USER and absolute paths
cp tg_claude_bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tg_claude_bot.service
journalctl --user -u tg_claude_bot.service -f
```

---

## Telegram commands

| Command | Effect |
|---|---|
| `/start` | Greeting + auth check |
| `/help` | Command reference |
| `/status` | Active session, model, last activity |
| `/new [name]` | Start a fresh conversation (named, optional) |
| `/list` | List all sessions in this chat |
| `/switch <name>` | Switch active session |
| `/stop [name]` | End a session (current if no name) |
| `/refresh` | Reconnect SDK client (useful after Claude CLI auth refresh) |
| `/model <opus\|sonnet\|haiku\|claude-...>` | Change model for current session |

In a Telegram **forum supergroup**, every topic gets an isolated session automatically (`topic_<id>`).

---

## How it works (deep dive)

### Session model

```
chat_id (Telegram)
  └── session_name (e.g. "default", "youtube", "topic_42")
       ├── conversation_uuid (Claude Agent SDK session_id)
       ├── started_at
       ├── last_activity
       └── model (optional override)
```

- `sessions.json` persists this state to disk
- On bot restart, conversations are resumed via SDK `resume=<uuid>` — Claude remembers everything
- In-memory: one `ClaudeSDKClient` per `(chat_id, session_name)`, lazily reconstructed

### Concurrency

- Per-session `asyncio.Lock` prevents two parallel turns clobbering each other in the same session
- Sessions across different chats / topics run truly in parallel

### Streaming UX

The SDK is configured with `include_partial_messages=True`, so as Claude generates, the bot **edits** the placeholder Telegram message every few hundred milliseconds. No more "typing..." for 30 seconds — you see the answer materialise in real time.

### Model switching

`MODEL_ALIASES` shortcuts:
```python
"opus"   → "claude-opus-4-7"
"sonnet" → "claude-sonnet-4-6"
"haiku"  → "claude-haiku-4-5"
```

Per-session model wins over the global config default. The selection persists in `sessions.json` and is applied on resume.

---

## Security notes

- **Whitelist is mandatory.** The bot rejects DMs from any user ID not in `whitelist_user_ids`. There is no "open mode."
- **No secrets in code.** Bot token, user IDs, paths — all via `config.json`. The repo's `.gitignore` excludes `config.json`, `sessions.json`, `logs/`, and `.env`.
- **Local-only.** No cloud relay, no telemetry sent anywhere except Telegram and Anthropic.
- **Anthropic ToS compliance.** This bot uses the [official Agent SDK](https://docs.claude.com/en/api/agent-sdk) which Anthropic permits for personal local tools. It is *not* a third-party harness like OpenClaw — it spawns the official `claude` binary directly.

---

## Troubleshooting

See [docs/troubleshooting.md](docs/troubleshooting.md) for common issues:
- Auth refresh after long idle
- "command claude not found" in systemd
- Forum topic detection failing
- Sessions not resuming

---

## Documentation

- [docs/architecture.md](docs/architecture.md) — Detailed component walkthrough
- [docs/setup.md](docs/setup.md) — Step-by-step setup with screenshots placeholders
- [docs/troubleshooting.md](docs/troubleshooting.md) — Known issues and fixes

---

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements

- [Anthropic Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk)
- [python-telegram-bot](https://python-telegram-bot.org/)
- Inspired by the YouTube setups of Eric Tech, Mark Kashef, and 코난쌤 conanssam — full credit to them for the architecture patterns.
