#!/usr/bin/env python3
"""Telegram → Claude bot (claude-agent-sdk backend).

Replaces the prior tmux-based screen-scraping architecture with the official
SDK. Each session is a long-lived ClaudeSDKClient; the SDK's session_id is
persisted to sessions.json and reused via `resume=` after bot restarts.
"""
import asyncio
import json
import logging
import os
import re
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    CLINotFoundError,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    TextBlock,
)

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler, filters,
)
from telegram.error import BadRequest, InvalidToken, RetryAfter, TelegramError

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
SESSIONS_PATH = BASE_DIR / "sessions.json"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        sys.stderr.write(f"Missing config: {CONFIG_PATH}\n")
        sys.exit(1)
    with CONFIG_PATH.open() as f:
        cfg = json.load(f)
    required = [
        "bot_token", "whitelist_user_ids", "session_timeout_seconds",
        "telegram_msg_max_chars", "telegram_split_max_messages",
        "telegram_file_threshold_chars", "logs_dir",
    ]
    for k in required:
        if k not in cfg:
            sys.stderr.write(f"Config missing key: {k}\n")
            sys.exit(1)
    return cfg


def setup_logging(logs_dir: str) -> logging.Logger:
    Path(logs_dir).mkdir(parents=True, exist_ok=True)
    log_path = Path(logs_dir) / "bot.log"
    handler = RotatingFileHandler(log_path, maxBytes=1_048_576, backupCount=5)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(handler.formatter)
    root.addHandler(stream)
    return logging.getLogger("tgclaude")


def split_smart(text: str, max_size: int = 4000) -> list[str]:
    """Split text into chunks ≤ max_size, preferring paragraph then line boundaries."""
    chunks: list[str] = []
    while len(text) > max_size:
        cut = text.rfind('\n\n', 0, max_size)
        if cut < max_size // 2:
            cut = text.rfind('\n', 0, max_size)
        if cut < max_size // 2:
            cut = max_size
        chunks.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        chunks.append(text)
    return chunks


def normalize_session_name(name: str) -> str:
    """Sanitize session name: lowercase, [a-z0-9_-] only, max 30 chars.

    Returns empty string if name is empty after sanitization.
    """
    if not name:
        return ""
    cleaned = re.sub(r"[^a-z0-9_-]", "_", name.lower().strip())
    cleaned = cleaned[:30]
    return cleaned


def get_thread_id(update: Update) -> int | None:
    """Return message_thread_id if the message belongs to a forum topic, else None.

    Telegram sets message_thread_id on messages inside topics of a forum
    supergroup. DMs and the General topic both report None.
    """
    msg = update.message or update.effective_message
    if msg and msg.message_thread_id:
        return msg.message_thread_id
    return None


def session_name_for_thread(thread_id: int | None) -> str:
    """Canonical session name for a given thread_id."""
    return f"topic_{thread_id}"


CONFIG: dict = {}
log: logging.Logger = logging.getLogger("tgclaude")


# Short aliases → full Claude model IDs. The SDK passes them through to the
# Claude CLI's `--model` flag.
MODEL_ALIASES = {
    "opus": "claude-opus-4-7",
    "sonnet": "claude-sonnet-4-6",
    "haiku": "claude-haiku-4-5",
}


def resolve_model(name: str) -> str | None:
    """Return the canonical model ID for an alias or full ID, else None."""
    name = name.strip().lower()
    if name in MODEL_ALIASES:
        return MODEL_ALIASES[name]
    if name.startswith("claude-"):
        return name
    return None


# ─────────────────────────────────────────────────────────────
# Session store (persisted to sessions.json)
# ─────────────────────────────────────────────────────────────
#
# Format:
# {
#   "<chat_id>": {
#     "active": "<session_name>" | null,
#     "sessions": {
#       "<session_name>": {
#         "conversation_uuid": "<uuid>",   # SDK session_id (set after first reply)
#         "started_at": <unix_ts>,
#         "last_activity": <unix_ts>,
#       },
#       ...
#     }
#   }
# }


def load_sessions() -> dict:
    if not SESSIONS_PATH.exists():
        return {}
    try:
        with SESSIONS_PATH.open() as f:
            return json.load(f)
    except json.JSONDecodeError:
        log.warning("sessions.json corrupt — starting empty")
        return {}


def save_sessions(state: dict) -> None:
    tmp = SESSIONS_PATH.with_suffix(".json.tmp")
    with tmp.open("w") as f:
        json.dump(state, f, indent=2)
    tmp.replace(SESSIONS_PATH)


SESSIONS: dict = {}

# In-memory only: ClaudeSDKClient and per-session lock + last-response cache.
# Lost on bot restart; rebuilt lazily via resume=<uuid> on next message.
CLIENTS: dict[tuple[int, str], ClaudeSDKClient] = {}
SESSION_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}
LAST_RESPONSES: dict[tuple[int, str], str] = {}


def get_chat_state(chat_id: int) -> dict:
    key = str(chat_id)
    if key not in SESSIONS:
        SESSIONS[key] = {"active": None, "sessions": {}}
    return SESSIONS[key]


def get_active_session(chat_id: int) -> str | None:
    key = str(chat_id)
    if key not in SESSIONS:
        return None
    return SESSIONS[key].get("active")


def set_active_session(chat_id: int, session_name: str | None) -> None:
    chat = get_chat_state(chat_id)
    chat["active"] = session_name
    save_sessions(SESSIONS)


def list_sessions(chat_id: int) -> list[tuple[str, dict]]:
    key = str(chat_id)
    if key not in SESSIONS:
        return []
    items = SESSIONS[key].get("sessions", {})
    return sorted(items.items(), key=lambda kv: kv[0])


def session_exists(chat_id: int, session_name: str) -> bool:
    key = str(chat_id)
    if key not in SESSIONS:
        return False
    return session_name in SESSIONS[key].get("sessions", {})


def touch_session(chat_id: int, session_name: str) -> None:
    chat = get_chat_state(chat_id)
    if session_name in chat["sessions"]:
        chat["sessions"][session_name]["last_activity"] = time.time()
        save_sessions(SESSIONS)


def _session_lock(chat_id: int, session_name: str) -> asyncio.Lock:
    key = (chat_id, session_name)
    lock = SESSION_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        SESSION_LOCKS[key] = lock
    return lock


async def get_or_create_client(chat_id: int, session_name: str) -> tuple[ClaudeSDKClient, bool]:
    """Return (client, created).

    Creates a fresh ClaudeSDKClient if not cached. Resumes an existing
    conversation when conversation_uuid is stored, otherwise starts new.
    """
    key = (chat_id, session_name)
    if key in CLIENTS:
        return CLIENTS[key], False

    chat = get_chat_state(chat_id)
    existing = chat["sessions"].get(session_name)

    options_kwargs: dict = {
        "permission_mode": "bypassPermissions",
        "cwd": CONFIG.get("claude_cwd") or str(BASE_DIR),
        # Token-level streaming so we can edit the Telegram placeholder while
        # Claude is still generating instead of waiting for the full reply.
        "include_partial_messages": True,
    }
    # Per-session model wins over the global config default.
    session_model = (existing or {}).get("model")
    chosen_model = session_model or CONFIG.get("claude_model")
    if chosen_model:
        options_kwargs["model"] = chosen_model
    if CONFIG.get("claude_effort"):
        options_kwargs["effort"] = CONFIG["claude_effort"]
    if existing and existing.get("conversation_uuid"):
        options_kwargs["resume"] = existing["conversation_uuid"]
        log.info("resuming session %s uuid=%s (chat=%s)",
                 session_name, existing["conversation_uuid"], chat_id)
    else:
        log.info("creating session %s (chat=%s)", session_name, chat_id)

    client = ClaudeSDKClient(options=ClaudeAgentOptions(**options_kwargs))
    await client.connect()
    CLIENTS[key] = client

    if not existing:
        chat["sessions"][session_name] = {
            "conversation_uuid": None,
            "started_at": time.time(),
            "last_activity": time.time(),
        }
        save_sessions(SESSIONS)

    return client, True


async def kill_client(chat_id: int, session_name: str) -> bool:
    """Disconnect client and remove session state. Returns True if it existed."""
    chat = get_chat_state(chat_id)
    key = (chat_id, session_name)

    client = CLIENTS.pop(key, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception as e:
            log.warning("error disconnecting client %s: %s", session_name, e)

    LAST_RESPONSES.pop(key, None)
    SESSION_LOCKS.pop(key, None)

    existed = session_name in chat["sessions"]
    if existed:
        del chat["sessions"][session_name]
    if chat.get("active") == session_name:
        chat["active"] = None
    save_sessions(SESSIONS)
    if existed:
        log.info("session killed: %s (chat=%s)", session_name, chat_id)
    return existed


async def kill_all_clients(chat_id: int) -> int:
    chat = get_chat_state(chat_id)
    count = 0
    for name in list(chat["sessions"].keys()):
        if await kill_client(chat_id, name):
            count += 1
    return count


async def query_session(
    chat_id: int,
    session_name: str,
    prompt: str,
    progress_cb=None,
) -> str:
    """Send prompt to the session's client, return the assistant's text reply.

    Captures and persists the SDK session_id on first response. Updates
    last_activity. Caches the response for /refresh.

    progress_cb(partial_text) is awaited each time a new TextBlock arrives,
    so the UI layer can stream-edit a Telegram placeholder.
    """
    client, _ = await get_or_create_client(chat_id, session_name)

    text_chunks: list[str] = []  # final TextBlocks from AssistantMessage
    streaming_buf: list[str] = []  # live token deltas from StreamEvent
    new_session_id: str | None = None

    await client.query(prompt)

    async for msg in client.receive_response():
        if isinstance(msg, SystemMessage):
            if getattr(msg, "subtype", "") == "init":
                sid = getattr(msg, "session_id", None)
                if not sid and hasattr(msg, "data"):
                    sid = msg.data.get("session_id") if isinstance(msg.data, dict) else None
                if sid:
                    new_session_id = sid
        elif isinstance(msg, StreamEvent):
            # Token-level streaming: accumulate text_deltas and call progress.
            ev = msg.event or {}
            if ev.get("type") == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta":
                    chunk = delta.get("text", "")
                    if chunk:
                        streaming_buf.append(chunk)
                        if progress_cb is not None:
                            partial = "".join(streaming_buf)
                            try:
                                await progress_cb(partial)
                            except Exception as e:
                                log.debug("progress_cb error: %s", e)
            elif ev.get("type") == "content_block_stop":
                # New block starts → flush stream buffer back into the chunks
                # so that multi-block responses are separated by blank line.
                if streaming_buf:
                    streaming_buf.append("\n\n")
        elif isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    text_chunks.append(block.text)
        elif isinstance(msg, ResultMessage):
            break

    # Prefer the final AssistantMessage text (authoritative) over the streamed
    # deltas (which can be partial if the stream was interrupted).
    response = "\n\n".join(c for c in text_chunks if c).strip()
    if not response and streaming_buf:
        response = "".join(streaming_buf).strip()

    chat = get_chat_state(chat_id)
    info = chat["sessions"].get(session_name)
    if info is not None:
        if new_session_id and not info.get("conversation_uuid"):
            info["conversation_uuid"] = new_session_id
        info["last_activity"] = time.time()
        save_sessions(SESSIONS)

    LAST_RESPONSES[(chat_id, session_name)] = response
    return response


# ─────────────────────────────────────────────────────────────
# Telegram handlers
# ─────────────────────────────────────────────────────────────

HELP_TEXT = (
    "Telegram → Claude bot (SDK)\n\n"
    "Mode DM (chat privé) :\n"
    "  /new <nom> — Crée une session nommée + l'active\n"
    "  /new      — Restart l'active (ou crée 'default')\n"
    "  /switch <nom> — Change la session active\n\n"
    "Mode Forum (groupe avec topics) :\n"
    "  /newtopic <nom> — Crée un topic + sa session\n"
    "  Chaque topic = 1 session indépendante (auto-créée)\n"
    "  /new dans un topic — Restart la session de ce topic\n\n"
    "Commun :\n"
    "  /list     — Liste les sessions du chat\n"
    "  /status   — État de la session courante\n"
    "  /model    — Voir / changer le modèle (opus|sonnet|haiku)\n"
    "  /stop     — Ferme la session courante\n"
    "  /stop --delete — (topic) Ferme + supprime le topic\n"
    "  /stop <nom> — Ferme une session nommée\n"
    "  /stop --all — Ferme toutes les sessions du chat\n"
    "  /refresh  — Renvoie la dernière réponse\n"
    "  /help     — Cette aide\n"
)


def is_whitelisted(user_id: int) -> bool:
    return user_id in CONFIG["whitelist_user_ids"]


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not is_whitelisted(user.id):
        log.warning("unauthorized /start from user_id=%s", user.id)
        return
    chat_id = update.effective_chat.id
    chat = get_chat_state(chat_id)
    n_sessions = len(chat.get("sessions", {}))
    active = chat.get("active")
    if active:
        status_line = f"Session active : {active} ({n_sessions} total)"
    elif n_sessions:
        status_line = f"{n_sessions} sessions inactives"
    else:
        status_line = "Aucune session"
    msg = f"Bonjour {user.first_name} !\n\n{status_line}\n\n" + HELP_TEXT
    await update.message.reply_text(msg)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    await update.message.reply_text(HELP_TEXT)


async def send_response(update: Update, text: str) -> None:
    """Send response respecting Telegram limits (msg / split / file).

    Routes back into the source message's forum topic when applicable.
    """
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)
    bot = update.get_bot()
    L = len(text)
    max_chars = CONFIG["telegram_msg_max_chars"]
    max_messages = CONFIG["telegram_split_max_messages"]
    file_threshold = CONFIG["telegram_file_threshold_chars"]

    extra: dict = {}
    if thread_id is not None:
        extra["message_thread_id"] = thread_id

    if not text:
        await bot.send_message(chat_id, "(no output)", **extra)
        return

    if L <= max_chars:
        await bot.send_message(chat_id, text, **extra)
        return

    if L <= file_threshold:
        chunks = split_smart(text, max_chars)
        chunks = chunks[:max_messages]
        for i, chunk in enumerate(chunks, start=1):
            footer = f"\n\n— part {i}/{len(chunks)}"
            await bot.send_message(chat_id, chunk + footer, **extra)
            await asyncio.sleep(0.3)
        return

    fpath = f"/tmp/claude_response_{chat_id}_{int(time.time())}.txt"
    try:
        with open(fpath, "w") as f:
            f.write(text)
        preview = text[:300] + "...\n\n(réponse complète dans le fichier joint)"
        with open(fpath, "rb") as f:
            await bot.send_document(chat_id, document=f, caption=preview, **extra)
    finally:
        if os.path.exists(fpath):
            os.remove(fpath)


async def _final_edit_or_send(
    context: ContextTypes.DEFAULT_TYPE,
    update: Update,
    chat_id: int,
    message_id: int,
    text: str,
) -> None:
    """Replace the ⏳ placeholder with the final response.

    On RetryAfter (flood control), wait then retry once — and if that also
    fails, fall back to sending a brand-new message via send_response so the
    user always receives the answer instead of seeing the placeholder stuck.
    """
    for attempt in (1, 2):
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=text,
            )
            return
        except RetryAfter as e:
            wait = float(e.retry_after) + 0.5
            log.warning("final edit flood (attempt %d): waiting %ss", attempt, wait)
            await asyncio.sleep(wait)
        except BadRequest as e:
            log.warning("final edit BadRequest, falling back to new message: %s", e)
            break
        except TelegramError as e:
            log.warning("final edit failed (attempt %d), falling back: %s", attempt, e)
            break
    # Edit path exhausted — drop placeholder, send as a fresh message.
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError as e:
        log.debug("delete placeholder failed: %s", e)
    await send_response(update, text)


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat_id = update.effective_chat.id
    text = update.message.text or ""
    thread_id = get_thread_id(update)

    if not is_whitelisted(user.id):
        log.warning("unauthorized message from user_id=%s text=%r",
                    user.id, text[:50])
        return

    log.info("user %s → %r (thread=%s)", user.id, text[:200], thread_id)

    if thread_id is not None:
        # Forum topic: each topic owns its own session, keyed by thread_id.
        active = session_name_for_thread(thread_id)
        chat = get_chat_state(chat_id)
        if active not in chat["sessions"]:
            log.info("auto-creating session for new topic thread=%s (chat=%s)",
                     thread_id, chat_id)
            chat["sessions"][active] = {
                "conversation_uuid": None,
                "thread_id": thread_id,
                "topic_name": None,
                "started_at": time.time(),
                "last_activity": time.time(),
            }
            save_sessions(SESSIONS)
    else:
        n_sessions = len(get_chat_state(chat_id).get("sessions", {}))
        active = get_active_session(chat_id)

        if n_sessions == 0:
            active = "default"
            await get_or_create_client(chat_id, active)
            set_active_session(chat_id, active)
        elif active is None:
            await update.message.reply_text(
                "Aucune session active.\n"
                "Tape /list pour voir les sessions, /switch <nom> pour activer."
            )
            return

    status = await update.message.reply_text("⏳ Claude travaille…")

    # Throttled progress callback: stream partial response into the placeholder.
    # Telegram per-chat editMessageText sustains ~1/3s; 2.5s throttle stays
    # under the flood threshold even on long responses. On 429, we honour
    # Retry-After by pushing last_at forward so subsequent edits are skipped.
    max_chars = CONFIG["telegram_msg_max_chars"]
    throttle = {"last_text": "", "last_at": 0.0}

    async def progress_cb(partial: str) -> None:
        if not partial:
            return
        now = time.time()
        if now - throttle["last_at"] < 2.5:
            return
        truncated = partial if len(partial) <= max_chars - 5 else partial[: max_chars - 5]
        display = truncated + " ⏳"
        if display == throttle["last_text"]:
            return
        throttle["last_text"] = display
        throttle["last_at"] = now
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=status.message_id, text=display,
            )
        except RetryAfter as e:
            # Stop streaming edits until the flood window clears.
            throttle["last_at"] = time.time() + float(e.retry_after) + 0.5
            log.warning("progress edit flood: pausing %ss", e.retry_after)
        except BadRequest as e:
            # MessageNotModified or content unchanged — ignore.
            log.debug("progress edit skipped: %s", e)
        except TelegramError as e:
            log.debug("progress edit skipped: %s", e)

    lock = _session_lock(chat_id, active)
    try:
        async with lock:
            response = await query_session(chat_id, active, text, progress_cb)

        if not response:
            response = "(réponse vide)"

        if len(response) <= CONFIG["telegram_msg_max_chars"]:
            await _final_edit_or_send(
                context, update, chat_id, status.message_id, response,
            )
        else:
            try:
                await context.bot.delete_message(
                    chat_id=chat_id, message_id=status.message_id,
                )
            except TelegramError as e:
                log.debug("delete placeholder failed: %s", e)
            await send_response(update, response)

        log.info("response %d chars sent (chat=%s, session=%s)",
                 len(response), chat_id, active)
    except CLINotFoundError as e:
        log.error("claude CLI not found: %s", e)
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=status.message_id,
            text="❌ Erreur : claude CLI introuvable",
        )
    except ClaudeSDKError as e:
        log.error("SDK error: %s", e)
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=status.message_id,
            text=f"❌ Erreur SDK : {type(e).__name__}: {e}",
        )
    except TelegramError as e:
        log.error("telegram error: %s", e)
    except Exception as e:
        log.exception("unexpected error in message_handler")
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=status.message_id,
                text=f"❌ Erreur : {type(e).__name__}: {e}",
            )
        except Exception:
            pass


async def post_init(app: Application) -> None:
    me = await app.bot.get_me()
    log.info("connected as @%s id=%s", me.username, me.id)

    # Pre-warm clients: connect SDK subprocess for every known session so the
    # first user message doesn't pay the ~10s cold-start cost.
    if CONFIG.get("prewarm_sessions", True):
        tasks = []
        for chat_id_str, chat_state in SESSIONS.items():
            chat_id = int(chat_id_str)
            for session_name in chat_state.get("sessions", {}).keys():
                tasks.append(_prewarm_one(chat_id, session_name))
        if tasks:
            log.info("pre-warming %d sessions…", len(tasks))
            results = await asyncio.gather(*tasks, return_exceptions=True)
            ok = sum(1 for r in results if not isinstance(r, Exception))
            log.info("pre-warm done: %d/%d ok", ok, len(tasks))


async def _prewarm_one(chat_id: int, session_name: str) -> None:
    try:
        await get_or_create_client(chat_id, session_name)
        log.info("pre-warmed %s (chat=%s)", session_name, chat_id)
    except Exception as e:
        log.warning("pre-warm failed for %s (chat=%s): %s", session_name, chat_id, e)
        raise


def _format_idle(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    return f"{hours}h{minutes % 60}m"


def _format_session_info(chat_id: int, thread_id: int | None = None) -> str:
    chat = get_chat_state(chat_id)
    sessions = chat.get("sessions", {})

    if thread_id is not None:
        active = session_name_for_thread(thread_id)
        if active not in sessions:
            return (
                f"Pas encore de session pour ce topic (thread {thread_id}).\n"
                f"Envoie un message pour la créer."
            )
        label = sessions[active].get("topic_name") or active
    else:
        active = chat.get("active")
        if not sessions:
            return "Aucune session active.\nTape /new <nom> pour en créer une."
        if active is None:
            return (
                f"Aucune session active.\n"
                f"{len(sessions)} sessions inactives — tape /list pour voir."
            )
        label = active

    s = sessions[active]
    started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["started_at"]))
    idle_sec = int(time.time() - s["last_activity"])
    connected = "yes" if (chat_id, active) in CLIENTS else "no (resume on next msg)"
    return (
        f"Session : {label}\n"
        f"Démarrée : {started}\n"
        f"Idle : {_format_idle(idle_sec)}\n"
        f"Client connecté : {connected}\n"
        f"Total sessions : {len(sessions)}"
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)
    await update.message.reply_text(_format_session_info(chat_id, thread_id))


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)
    args = context.args or []

    # In a forum topic, /new always operates on the topic's own session.
    # Naming via /new is ignored — use /newtopic to spawn a new topic.
    if thread_id is not None:
        active = session_name_for_thread(thread_id)
        chat = get_chat_state(chat_id)
        if active in chat["sessions"]:
            await kill_client(chat_id, active)
        chat["sessions"][active] = {
            "conversation_uuid": None,
            "thread_id": thread_id,
            "topic_name": chat["sessions"].get(active, {}).get("topic_name"),
            "started_at": time.time(),
            "last_activity": time.time(),
        }
        save_sessions(SESSIONS)
        await get_or_create_client(chat_id, active)
        await update.message.reply_text("Session de ce topic redémarrée.")
        return

    if not args:
        active = get_active_session(chat_id)
        n_sessions = len(get_chat_state(chat_id).get("sessions", {}))
        if active is None and n_sessions == 0:
            await kill_client(chat_id, "default")
            await get_or_create_client(chat_id, "default")
            set_active_session(chat_id, "default")
            await update.message.reply_text("Session 'default' créée et activée.")
            return
        if active is None:
            await update.message.reply_text(
                "Pas de session active à redémarrer.\n"
                "Tape /new <nom> pour créer une nouvelle session, ou /switch <nom>."
            )
            return
        await kill_client(chat_id, active)
        await get_or_create_client(chat_id, active)
        set_active_session(chat_id, active)
        await update.message.reply_text(f"Session '{active}' redémarrée.")
        return

    raw_name = " ".join(args)
    name = normalize_session_name(raw_name)
    if not name:
        await update.message.reply_text("Nom invalide.")
        return

    notice = f" (normalisé en '{name}')" if name != raw_name else ""

    if session_exists(chat_id, name):
        await kill_client(chat_id, name)
        await get_or_create_client(chat_id, name)
        set_active_session(chat_id, name)
        await update.message.reply_text(f"Session '{name}' redémarrée et activée{notice}.")
        return

    await get_or_create_client(chat_id, name)
    set_active_session(chat_id, name)
    await update.message.reply_text(f"Session '{name}' créée et activée{notice}.")


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)
    args = context.args or []

    if args and args[0] == "--all":
        count = await kill_all_clients(chat_id)
        await update.message.reply_text(f"{count} session(s) fermée(s).")
        return

    # In a topic, /stop closes the topic's session. With --delete, also
    # delete the Telegram topic itself (requires bot admin + manage_topics).
    if thread_id is not None and (not args or args[0] == "--delete"):
        delete_topic = bool(args) and args[0] == "--delete"
        name = session_name_for_thread(thread_id)
        existed = session_exists(chat_id, name)
        if existed:
            await kill_client(chat_id, name)
        if delete_topic:
            try:
                await context.bot.delete_forum_topic(
                    chat_id=chat_id, message_thread_id=thread_id,
                )
                # No reply needed — the topic is gone.
                return
            except TelegramError as e:
                log.warning("delete_forum_topic failed: %s", e)
                await update.message.reply_text(
                    f"Session fermée mais suppression topic échouée : {e}\n"
                    "Le bot a-t-il les droits 'Manage topics' ?"
                )
                return
        if not existed:
            await update.message.reply_text("Pas de session pour ce topic.")
            return
        await update.message.reply_text("Session du topic fermée.")
        return

    if args:
        raw_name = " ".join(args)
        name = normalize_session_name(raw_name)
        if not name:
            await update.message.reply_text("Nom invalide.")
            return
        if not session_exists(chat_id, name):
            await update.message.reply_text(f"Session '{name}' inexistante.")
            return
        await kill_client(chat_id, name)
        await update.message.reply_text(f"Session '{name}' fermée.")
        return

    active = get_active_session(chat_id)
    if active is None:
        await update.message.reply_text("Aucune session active.")
        return
    await kill_client(chat_id, active)
    await update.message.reply_text(f"Session '{active}' fermée.")


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    sessions = list_sessions(chat_id)
    active = get_active_session(chat_id)

    if not sessions:
        await update.message.reply_text(
            "Aucune session active.\nTape /new <nom> pour en créer une."
        )
        return

    lines = [f"Sessions ({len(sessions)}) :"]
    for name, info in sessions:
        idle_sec = int(time.time() - info["last_activity"])
        marker = " (active)" if name == active else ""
        topic_name = info.get("topic_name")
        thread_id = info.get("thread_id")
        if topic_name:
            display = f"{topic_name} (topic #{thread_id})"
        else:
            display = name
        lines.append(f"  • {display}{marker} — idle {_format_idle(idle_sec)}")
    await update.message.reply_text("\n".join(lines))


async def cmd_switch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    if not args:
        await update.message.reply_text("Usage : /switch <nom>")
        return
    raw_name = " ".join(args)
    name = normalize_session_name(raw_name)
    if not name:
        await update.message.reply_text("Nom invalide.")
        return
    if not session_exists(chat_id, name):
        await update.message.reply_text(
            f"Session '{name}' inexistante. Tape /list pour voir."
        )
        return
    set_active_session(chat_id, name)
    await update.message.reply_text(f"Session active : {name}")


async def cmd_newtopic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Create a new forum topic + register a session for it.

    Requires the chat to be a forum supergroup with the bot granted
    'manage topics' permission.
    """
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    args = context.args or []
    if not args:
        await update.message.reply_text("Usage : /newtopic <nom>")
        return
    name = " ".join(args)[:128]
    try:
        topic = await context.bot.create_forum_topic(chat_id=chat_id, name=name)
    except TelegramError as e:
        log.warning("create_forum_topic failed: %s", e)
        await update.message.reply_text(
            f"Erreur création topic : {e}\n"
            "Vérifie que le chat est un forum et que le bot peut gérer les topics."
        )
        return
    thread_id = topic.message_thread_id
    session_name = session_name_for_thread(thread_id)
    chat = get_chat_state(chat_id)
    chat["sessions"][session_name] = {
        "conversation_uuid": None,
        "thread_id": thread_id,
        "topic_name": name,
        "started_at": time.time(),
        "last_activity": time.time(),
    }
    save_sessions(SESSIONS)
    await context.bot.send_message(
        chat_id=chat_id,
        message_thread_id=thread_id,
        text=f"Topic '{name}' créé. Envoie un message ici pour démarrer la session.",
    )


async def on_forum_topic_created(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Capture the topic name when a forum topic is created."""
    msg = update.message or update.effective_message
    if not msg or not msg.forum_topic_created:
        return
    chat_id = update.effective_chat.id
    thread_id = msg.message_thread_id
    if not thread_id:
        return
    name = msg.forum_topic_created.name
    session_name = session_name_for_thread(thread_id)
    chat = get_chat_state(chat_id)
    if session_name not in chat["sessions"]:
        chat["sessions"][session_name] = {
            "conversation_uuid": None,
            "thread_id": thread_id,
            "topic_name": name,
            "started_at": time.time(),
            "last_activity": time.time(),
        }
    else:
        chat["sessions"][session_name]["topic_name"] = name
    save_sessions(SESSIONS)
    log.info("forum topic registered: chat=%s thread=%s name=%r",
             chat_id, thread_id, name)


async def on_forum_topic_edited(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sync renamed topic into the session store."""
    msg = update.message or update.effective_message
    if not msg or not msg.forum_topic_edited:
        return
    chat_id = update.effective_chat.id
    thread_id = msg.message_thread_id
    if not thread_id:
        return
    new_name = msg.forum_topic_edited.name
    if new_name is None:
        return
    session_name = session_name_for_thread(thread_id)
    chat = get_chat_state(chat_id)
    if session_name in chat["sessions"]:
        chat["sessions"][session_name]["topic_name"] = new_name
        save_sessions(SESSIONS)
        log.info("forum topic renamed: chat=%s thread=%s name=%r",
                 chat_id, thread_id, new_name)


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """View / change the Claude model for the current session.

    /model              → show current + list aliases
    /model <alias|id>   → switch model (kills client, recreates with resume)
    """
    if not is_whitelisted(update.effective_user.id):
        return
    # PTB CommandHandler also fires on edited_message — fall back accordingly.
    msg = update.effective_message
    if msg is None:
        return
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)
    args = context.args or []

    if thread_id is not None:
        active = session_name_for_thread(thread_id)
        if not session_exists(chat_id, active):
            await msg.reply_text(
                "Pas encore de session pour ce topic — envoie un message d'abord."
            )
            return
    else:
        active = get_active_session(chat_id)
        if active is None:
            await msg.reply_text("Aucune session active.")
            return

    chat = get_chat_state(chat_id)
    info = chat["sessions"][active]

    if not args:
        current = info.get("model") or CONFIG.get("claude_model") or "default (CLI)"
        aliases = "\n".join(f"  • {a} → {m}" for a, m in MODEL_ALIASES.items())
        await msg.reply_text(
            f"Modèle actuel : {current}\n\n"
            f"Alias dispo :\n{aliases}\n\n"
            f"Usage : /model <alias|id>"
        )
        return

    raw = " ".join(args)
    resolved = resolve_model(raw)
    if not resolved:
        await msg.reply_text(
            f"Modèle inconnu : {raw}\n"
            f"Alias : {', '.join(MODEL_ALIASES)} ou un ID 'claude-*' complet."
        )
        return

    info["model"] = resolved
    save_sessions(SESSIONS)

    # Drop the cached client so the next message reconnects with the new model.
    # resume=<uuid> in get_or_create_client preserves conversation history.
    key = (chat_id, active)
    client = CLIENTS.pop(key, None)
    if client is not None:
        try:
            await client.disconnect()
        except Exception as e:
            log.warning("disconnect during /model failed: %s", e)

    await msg.reply_text(
        f"Modèle : {resolved}\n"
        f"(client recréé au prochain message, historique conservé)"
    )


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-send the last response cached for this session (or topic)."""
    if not is_whitelisted(update.effective_user.id):
        return
    chat_id = update.effective_chat.id
    thread_id = get_thread_id(update)

    if thread_id is not None:
        active = session_name_for_thread(thread_id)
        if not session_exists(chat_id, active):
            await update.message.reply_text("Pas de session pour ce topic.")
            return
    else:
        active = get_active_session(chat_id)
        if active is None:
            await update.message.reply_text("Aucune session active.")
            return

    cached = LAST_RESPONSES.get((chat_id, active))
    if not cached:
        await update.message.reply_text(
            "Pas de réponse en cache pour cette session — envoie un message d'abord."
        )
        return
    await send_response(update, cached)


def main() -> None:
    global CONFIG, log, SESSIONS
    CONFIG = load_config()
    log = setup_logging(CONFIG["logs_dir"])
    SESSIONS = load_sessions()

    # Drop sessions without a conversation_uuid — they can't be resumed
    # (created but never received a first reply, or malformed state).
    for chat_id, chat_state in list(SESSIONS.items()):
        sessions = chat_state.get("sessions", {})
        for name, info in list(sessions.items()):
            if not info.get("conversation_uuid"):
                log.info("dropping un-resumable session %s (chat=%s)", name, chat_id)
                del sessions[name]
        if chat_state.get("active") and chat_state["active"] not in sessions:
            chat_state["active"] = None
        if not sessions:
            del SESSIONS[chat_id]
    save_sessions(SESSIONS)

    total_sessions = sum(len(s.get("sessions", {})) for s in SESSIONS.values())
    log.info("config loaded — whitelist=%s chats=%d sessions=%d",
             CONFIG["whitelist_user_ids"], len(SESSIONS), total_sessions)

    try:
        app = (
            Application.builder()
            .token(CONFIG["bot_token"])
            .post_init(post_init)
            .build()
        )
    except InvalidToken:
        log.error("invalid bot token")
        sys.exit(1)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("newtopic", cmd_newtopic))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("switch", cmd_switch))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(MessageHandler(
        filters.StatusUpdate.FORUM_TOPIC_CREATED, on_forum_topic_created,
    ))
    app.add_handler(MessageHandler(
        filters.StatusUpdate.FORUM_TOPIC_EDITED, on_forum_topic_edited,
    ))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))

    log.info("starting polling…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
