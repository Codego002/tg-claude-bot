# Setup guide

## 1. Prerequisites

### Claude Pro or Max subscription

The Free tier doesn't include CLI access. You need [Pro](https://claude.com/upgrade) ($20/mo) or Max for unlimited use of this bot.

### Claude CLI installed and logged in

```bash
# Install (npm)
npm install -g @anthropic-ai/claude-code

# Login (opens browser for OAuth)
claude auth login

# Verify
claude auth status
# Should show: "subscriptionType": "pro"  or "max"
```

### Python 3.10+

```bash
python3 --version
# Should be 3.10 or higher
```

### A Linux/macOS host

Tested on Ubuntu 24.04, Debian 12, macOS Sonoma. Windows users: use WSL2.

---

## 2. Create a Telegram bot

1. Open [@BotFather](https://t.me/botfather) on Telegram
2. Send `/newbot`
3. Pick a name (e.g. "My Claude") and a username ending in `bot` (e.g. `my_claude_personal_bot`)
4. **Copy the token** — looks like `1234567890:ABCdefGHIjklMNOpqrsTUVwxyz`
5. **Important security**: in the same chat, send:
   ```
   /setprivacy
   <choose your bot>
   Disable
   ```
   This lets the bot see all messages in groups it's added to (needed for forum topics).

---

## 3. Find your Telegram user ID

Open [@userinfobot](https://t.me/userinfobot), send `/start`. It tells you your numeric ID (e.g. `123456789`).

You'll add this to the whitelist so only YOU can DM the bot.

---

## 4. Install the bot

```bash
git clone https://github.com/YOUR_USERNAME/tg-claude-bot.git
cd tg-claude-bot

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## 5. Configure

```bash
cp config.json.example config.json
nano config.json   # or your editor
```

Fill in:

```json
{
  "bot_token": "1234567890:ABCdefGHIjklMNOpqrsTUVwxyz",
  "whitelist_user_ids": [123456789],
  "session_timeout_seconds": 1800,
  "claude_model": "claude-sonnet-4-6",
  "claude_cwd": null,
  "telegram_msg_max_chars": 4000,
  "telegram_split_max_messages": 5,
  "telegram_file_threshold_chars": 20000,
  "logs_dir": "./logs"
}
```

| Field | Notes |
|---|---|
| `bot_token` | From BotFather (step 2) |
| `whitelist_user_ids` | Array of integers — your IDs from step 3 |
| `session_timeout_seconds` | Idle session is hidden from `/list` after this duration (kept on disk) |
| `claude_model` | Default model: `claude-opus-4-7`, `claude-sonnet-4-6`, or `claude-haiku-4-5` |
| `claude_cwd` | Working directory for Claude (null = bot folder; useful for project-aware sessions) |
| `telegram_msg_max_chars` | Telegram hard limit is 4096; keep margin |
| `telegram_split_max_messages` | If reply needs more than N splits, send as a `.txt` file instead |
| `telegram_file_threshold_chars` | Replies above this go directly to file |
| `logs_dir` | Path for rotating log files |

---

## 6. First run

```bash
python3 tg_claude_bot.py
```

You should see:

```
2026-05-02 14:30:00 INFO config loaded — whitelist=[123456789] chats=0 sessions=0
2026-05-02 14:30:00 INFO starting polling…
```

Open Telegram, find your bot, send `/start`. Should reply within a couple of seconds.

---

## 7. Optional: run as a systemd service

For auto-restart and persistence across reboots.

```bash
# Edit the service template — replace YOUR_USER and absolute paths
sed -i "s|YOUR_USER|$USER|g" tg_claude_bot.service
sed -i "s|/ABSOLUTE/PATH/TO/tg-claude-bot|$(pwd)|g" tg_claude_bot.service

# Install as user service
mkdir -p ~/.config/systemd/user/
cp tg_claude_bot.service ~/.config/systemd/user/

systemctl --user daemon-reload
systemctl --user enable --now tg_claude_bot.service

# Verify
systemctl --user status tg_claude_bot.service
journalctl --user -u tg_claude_bot.service -f
```

To survive logout (run even when not logged in):

```bash
sudo loginctl enable-linger $USER
```

---

## 8. Next steps

- **Try forum topics**: create a Telegram supergroup, enable "Topics" in settings, add your bot, and create a topic. The bot will auto-spin a fresh Claude session for that topic.
- **Multiple sessions in one chat**: send `/new myproject` then `/switch default` to flip between them.
- **Bind to a project folder**: set `claude_cwd` in `config.json` to your repo path; Claude will then have access to your code.

---

## Updating

```bash
cd tg-claude-bot
git pull
source .venv/bin/activate
pip install -r requirements.txt --upgrade
systemctl --user restart tg_claude_bot.service
```
