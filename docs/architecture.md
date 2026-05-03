# Architecture

## High-level flow

```
┌────────────────┐      polling     ┌─────────────────────────┐
│   Telegram     │ ←──────────────→ │   tg_claude_bot.py      │
│   (you)        │   getUpdates     │   (asyncio + PTB)       │
└────────────────┘                  └────────────┬────────────┘
                                                 │
                                                 │  ClaudeSDKClient
                                                 │  (Agent SDK)
                                                 │
                                                 ▼
                                  ┌──────────────────────────────┐
                                  │   subprocess: `claude`       │
                                  │   --output-format stream-json│
                                  │   --resume <session-uuid>    │
                                  └──────────────┬───────────────┘
                                                 │
                                                 │ HTTPS (OAuth)
                                                 ▼
                                  ┌──────────────────────────────┐
                                  │   api.anthropic.com          │
                                  │   (counts against your sub)  │
                                  └──────────────────────────────┘
```

## Components

### 1. Telegram interface (PTB)

[python-telegram-bot v21](https://python-telegram-bot.org/) handles polling.

Handlers registered:
- `CommandHandler` for `/start`, `/help`, `/status`, `/new`, `/newtopic`, `/stop`, `/list`, `/switch`, `/refresh`, `/model`
- `MessageHandler` for plain text → routed to `message_handler`
- `MessageHandler` for `FORUM_TOPIC_CREATED` / `FORUM_TOPIC_EDITED` (auto-create sessions per topic)

### 2. Session router

For each incoming message:

```
get_thread_id(update)   ──► topic_id or None
       │
       ▼
session_name = "topic_<id>"  (forum supergroup)
                  OR
session_name = active session for this chat_id
                  OR
session_name = "default"
```

Each `(chat_id, session_name)` maps to:
- **Persisted state** (`sessions.json`): `conversation_uuid`, `started_at`, `last_activity`, `model`
- **In-memory state** (lost on restart): `ClaudeSDKClient` instance, `asyncio.Lock`, last response cache

### 3. Claude Agent SDK bridge

```python
ClaudeSDKClient(options=ClaudeAgentOptions(
    permission_mode="bypassPermissions",
    cwd=CONFIG.get("claude_cwd") or str(BASE_DIR),
    include_partial_messages=True,        # streaming
    model=chosen_model,                   # opus/sonnet/haiku
    resume=existing_uuid,                 # if any
))
```

When the SDK connects, it spawns the local `claude` binary as a subprocess and writes prompts via stdin (never argv → invisible in `ps`). Output is JSONL, streamed back into our async loop.

### 4. Streaming UX

`include_partial_messages=True` makes the SDK emit `StreamEvent` chunks as Claude generates. The bot:

1. Sends a placeholder Telegram message (e.g. "🤔 thinking...")
2. Accumulates partial content
3. Edits the placeholder every ~500ms with the latest text
4. On completion, finalises and (if needed) splits long replies across multiple messages

This means you see the answer materialise live, like in the Claude web UI.

### 5. Persistence

`sessions.json` schema:

```json
{
  "<chat_id>": {
    "active": "<session_name>",
    "sessions": {
      "<session_name>": {
        "conversation_uuid": "<uuid>",
        "started_at": <unix_ts>,
        "last_activity": <unix_ts>,
        "model": "<optional override>"
      }
    }
  }
}
```

Atomic writes via `tmp.replace(SESSIONS_PATH)` — survives crashes mid-write.

## Concurrency model

- One `asyncio.Lock` per session → prevents interleaved turns within a single conversation
- Different sessions (different chats / topics) run truly in parallel
- The Agent SDK manages its own subprocess pool; we just keep one `ClaudeSDKClient` cached per session

## Why this architecture

| Design choice | Rationale |
|---|---|
| Spawn `claude` subprocess instead of using the API key | Uses your Pro/Max subscription, zero API cost |
| One subprocess per session | Isolates context, allows parallel use |
| `resume=<uuid>` for restart | Conversations survive bot crashes / reboots |
| Forum topics → sessions | Telegram-native multi-conversation UX |
| `bypassPermissions` mode | The bot can't show interactive permission prompts; you've already granted permission to the bot itself |
| Whitelist on user IDs | Simplest possible auth — no need for tokens, just trust your Telegram account |
