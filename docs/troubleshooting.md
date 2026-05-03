# Troubleshooting

## Bot starts but doesn't reply

### Check 1: Is your user ID in the whitelist?

```bash
grep whitelist_user_ids config.json
```

If your ID isn't there, the bot silently rejects your messages. Get your ID from [@userinfobot](https://t.me/userinfobot).

### Check 2: Did `claude auth status` work?

```bash
claude auth status
```

If it shows `loggedIn: false`, run `claude auth login` and complete the OAuth flow.

### Check 3: Is the bot actually polling?

```bash
journalctl --user -u tg_claude_bot.service --since "5 min ago"
# or, if running in foreground:
tail -f logs/bot.log
```

Look for `starting polling…`. If you see crashes, read the traceback.

---

## "command claude not found" in systemd

The systemd service has its own minimal `PATH` that may not include npm globals. Fix:

```ini
# Add to tg_claude_bot.service [Service] section:
Environment=PATH=/usr/local/bin:/usr/bin:/bin:/home/YOUR_USER/.npm-global/bin
```

Verify the actual `claude` location:
```bash
which claude
# e.g. /home/me/.npm-global/bin/claude
```

---

## Long-idle session: "auth expired" / OAuth refresh

The Claude CLI OAuth token expires periodically (typically a few hours). The CLI auto-refreshes on the next call, but if your bot has had no activity for a long time, you may see one failed turn before recovery.

**Fix**: send `/refresh` in the bot — it disconnects and reconnects the SDK client, forcing a fresh auth handshake.

If that fails:
```bash
claude auth status     # check if OAuth still valid
claude auth login      # re-auth if needed
```

Then `/refresh` in the bot.

---

## Forum topic not detected

The bot relies on `message.message_thread_id` to detect topics. Causes of failure:

1. **Group is not a forum supergroup.** Convert your group: Group settings → "Topics".
2. **Bot privacy mode is enabled.** Send `/setprivacy` to BotFather → choose your bot → `Disable`.
3. **Bot was added before topics were enabled.** Remove and re-add the bot.

Test:
```bash
# In bot logs, look for:
on_forum_topic_created: chat_id=... thread_id=...
```

---

## Sessions don't resume after restart

### Check 1: `sessions.json` exists and is valid JSON

```bash
cat sessions.json | python3 -m json.tool
```

If it's malformed, the bot logs `sessions.json corrupt — starting empty` and starts fresh. Recover from a backup if you have one.

### Check 2: The conversation UUID is still valid

Claude CLI sessions are stored in `~/.claude/projects/<workdir-encoded>/`. If you delete that folder, `--resume` will fail. The bot will then log:

```
session resume failed: <error> — starting fresh
```

This is recoverable: a new conversation just starts; you lose only the prior context.

---

## Telegram replies are truncated or split weirdly

Telegram has a hard 4096-char limit per message. The bot splits at paragraph → line → hard-cut boundaries.

Tunables in `config.json`:
- `telegram_msg_max_chars` (default 4000) — leaves margin for Telegram metadata
- `telegram_split_max_messages` (default 5) — beyond this, content is sent as a `.txt` file
- `telegram_file_threshold_chars` (default 20000) — direct-to-file threshold

If you want **no file output, ever**:
```json
"telegram_file_threshold_chars": 999999999
```

(But Telegram will reject very long replies.)

---

## High memory usage

The bot keeps one `ClaudeSDKClient` per active session in memory. Each is a subprocess with its own context window cached. With many simultaneous topics, this adds up.

Mitigation:
1. `/stop <session>` to disconnect inactive sessions
2. Reduce `session_timeout_seconds` to hide stale sessions from `/list` faster
3. Restart the bot occasionally (`systemctl --user restart tg_claude_bot.service`); resume will recover state from disk

---

## Bot replies in slow-motion / no streaming

The streaming UX requires `include_partial_messages=True` (already set in code). If you see replies arrive in a single block after a long pause, check:

1. Telegram may rate-limit edits — the bot has built-in throttling but check logs for `RetryAfter` warnings
2. The Claude CLI may not be emitting partial events on certain very short prompts
3. Network jitter between the bot host and `api.anthropic.com`

---

## Multiple replies for the same prompt

Race condition — should not happen because of the per-session `asyncio.Lock`. If you see this:
1. Check logs for the same `chat_id` / `session_name` being processed twice in close succession
2. Possible cause: bot was restarted mid-turn; a queued update was re-delivered. Telegram offsets are committed incrementally — usually self-heals.

---

## "Got too many sessions in chat X"

Cleanup with `/list` and `/stop <name>` for each unused one. There's no hard limit in code, but every active session is a subprocess.

For programmatic cleanup, edit `sessions.json` directly (with the bot stopped):
```bash
systemctl --user stop tg_claude_bot.service
nano sessions.json
# Delete unwanted sessions from the JSON
systemctl --user start tg_claude_bot.service
```

---

## Anthropic ToS / account safety

This bot uses the **official** [Claude Agent SDK](https://docs.claude.com/en/api/agent-sdk) which Anthropic permits for personal local tools.

It does **not**:
- Route OAuth tokens to a third-party service
- Resell access to others (whitelist enforces single-user)
- Run automated 24/7 polling loops at high frequency

It **does**:
- Spawn the official `claude` binary as a subprocess (the way Claude Code itself runs)
- Make API calls only when you actively send a Telegram message

If Anthropic's policy ever changes, you can switch to API key authentication by setting `ANTHROPIC_API_KEY` in the environment (the SDK respects it). You'd then pay per-token instead of using your subscription.

---

## Still stuck?

Open an issue with:
- The exact error message / traceback
- `python3 --version`, `node --version`, `claude --version`
- `claude auth status` output (redact `accessToken` if shown)
- Last ~30 lines from `journalctl --user -u tg_claude_bot.service` or `logs/bot.log`
