"""Slack adapter — slack_bolt in Socket Mode (no public URL).

Socket Mode opens an outbound websocket, so the bot works behind NAT like the
Telegram long-poller. Commands are Slack **slash commands** (``/online`` …);
each must be declared in the Slack app manifest (see README), but a single
regex catch-all here routes them all into the shared CommandRouter. Replies and
announcements go out via ``chat.postMessage``; monospace uses triple backticks.
"""

import logging
import re
import threading
import time
import traceback
from collections import deque
from queue import Queue

from slack_bolt import App
from slack_sdk.errors import SlackApiError
from slack_bolt.adapter.socket_mode import SocketModeHandler

from .base import ChatAdapter, Context, chunk_text

logger = logging.getLogger("diamondsign")

# Slack hard limit is 40k chars; keep well under for readable, un-truncated posts.
_MAX_LEN = 3500

# apps.connections.open errors that retrying cannot fix. Anything else (network
# trouble, a proxy's HTML page, a truncated body, Slack 5xx) is retried.
_FATAL_SOCKET_ERRORS = {
    "access_denied", "account_inactive", "invalid_auth", "missing_scope", "no_permission",
    "not_allowed_token_type", "not_authed", "token_expired", "token_revoked",
}


def _escape(text: str) -> str:
    """Escape Slack's three control characters, as its API asks for any text
    that isn't meant as markup. Much of what the bot posts is text players
    chose -- chat, death messages naming a renamed item -- and unescaped,
    ``<!channel>`` pings everyone and ``<https://x|label>`` posts a link
    wearing a different label. The bot itself never sends Slack markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _fatal_error_code(exc):
    """Return Slack's error code if ``exc`` is a permanent rejection, else None.
    HTTP 429 and 5xx are always temporary, whatever the body says, and a proxy
    can put anything at all in the body."""
    if not isinstance(exc, SlackApiError):
        return None
    status = getattr(exc.response, "status_code", 200)
    data = getattr(exc.response, "data", exc.response)
    code = data.get("error") if isinstance(data, dict) else None
    if status == 429 or status >= 500 or not isinstance(code, str):
        return None
    return code if code in _FATAL_SOCKET_ERRORS else None


def _log_socket_error(client, error) -> None:
    """Record which thread and call failed. The SDK runs error listeners on the
    failing thread, so different sessions all failing in ``read`` on the same
    thread id is the signature of python-slack-sdk #2268."""
    try:
        thread = threading.current_thread()
        frames = traceback.extract_tb(error.__traceback__)
        logger.warning("Slack: %s in %s on thread %s (id %s), session %s",
                       type(error).__name__, frames[-1].name if frames else "unknown",
                       thread.name, thread.native_id, client.session_id())
    except Exception:
        # Raising here would stop the SDK from cleaning up the failed session.
        logger.exception("Slack: socket error diagnostics failed")


class _SlackNetworkErrorFilter(logging.Filter):
    """Collapse slack_sdk's noisy transient network / reconnect errors into a
    single one-line warning, mirroring the Telegram adapter's filter.

    During a network or DNS outage slack_sdk logs multi-line ``error`` records
    from several child loggers (``slack_sdk.web.base_client``,
    ``slack_sdk.socket_mode.builtin.client``, …); by default these reach Python's
    unformatted last-resort stderr handler and spam the log. ``install()`` routes
    the ``slack_sdk`` / ``slack_bolt`` loggers through the bot's own handlers and
    attaches this filter to them — a *handler* filter is consulted for records
    from every descendant logger (a logger filter is not), so one blip becomes a
    single ``Slack: network error, retrying...`` line. Non-transient and
    non-Slack records pass through untouched (and now land in the log file with
    the normal prefix).
    """
    _TRANSIENT = (
        "Temporary failure in name resolution",
        "Name or service not known",
        "Network is unreachable",
        "Failed to send a request to Slack API server",
        "Failed to check the current session or reconnect",
        "Connection to Slack failed",
        "timed out",
    )

    def __init__(self):
        super().__init__()
        self._next_pipe_log = 0.0

    def filter(self, record) -> bool:
        if not record.name.startswith("slack"):
            return True  # not ours — leave every other record untouched
        msg = record.getMessage()
        if "BrokenPipeError" in msg:
            # Each output handler keeps its own throttle. The adapter also
            # reports every transport restart with the next retry delay.
            now = time.monotonic()
            if now < self._next_pipe_log:
                return False
            self._next_pipe_log = now + 60
            return True
        if any(p in msg for p in self._TRANSIENT):
            logger.warning("Slack: network error, retrying...")
            return False  # drop the raw multi-line SDK error
        return True

    @classmethod
    def install(cls) -> None:
        """Route the slack_sdk / slack_bolt loggers through the bot's handlers
        with this filter attached. Idempotent; safe to call once per adapter."""
        mc_handlers = logging.getLogger("diamondsign").handlers
        if not mc_handlers:
            return  # logging not set up yet; nothing to attach to
        for h in mc_handlers:
            if not any(isinstance(f, cls) for f in h.filters):
                h.addFilter(cls())
        for name in ("slack_sdk", "slack_bolt"):
            lg = logging.getLogger(name)
            for h in mc_handlers:
                if h not in lg.handlers:
                    lg.addHandler(h)
            lg.propagate = False  # don't also hit the unformatted last-resort handler

# Slack reserves some slash-command names (e.g. /status, /help, /msg) and
# rejects them in an app manifest, so every command uses a name Slack allows
# (/online, /commands, /say) on all platforms. If a command ever has to be
# exposed under a different name on Slack only, map it here (canonical name ->
# Slack name) and the router and help text follow.
_RENAMED: dict = {}
_RENAMED_INV = {slack: canon for canon, slack in _RENAMED.items()}


class SlackAdapter(ChatAdapter):
    name = "slack"

    def command_label(self, name: str) -> str:
        return "/" + _RENAMED.get(name, name)

    def __init__(self, config):
        super().__init__(config)
        # Quieten slack_sdk's transient network/reconnect spam (mirrors Telegram).
        _SlackNetworkErrorFilter.install()
        # token_verification_enabled=False so construction makes no network call
        # (make_adapters runs before start(); auth happens when the socket opens).
        self._app = App(token=config.slack_bot_token,
                        token_verification_enabled=False)
        self._stopped = threading.Event()
        self._errors = Queue()

    def start(self, dispatch) -> None:
        @self._app.command(re.compile(r"/.*"))
        def _on_command(ack, command):
            ack()  # Slack requires acknowledging within 3s
            try:
                cmd = command.get("command", "")           # e.g. "/online"
                name = cmd[1:] if cmd.startswith("/") else cmd
                cmd = "/" + _RENAMED_INV.get(name, name)    # Slack-only renames, if any
                arg_text = command.get("text", "") or ""    # args after the command
                full = cmd + ((" " + arg_text) if arg_text else "")
                channel_id = command["channel_id"]
                channel_name = command.get("channel_name")
                # A DM is identified by its channel ID ("D…"), which Slack
                # assigns, not by the "directmessage" name: DMs carry admin and
                # moderator powers, so the check must not hinge on a string.
                is_private = channel_id.startswith("D")
                ctx = Context(
                    adapter=self,
                    chat_id=channel_id,
                    user_id=command["user_id"],
                    is_private=is_private,
                    text=full,
                    args=arg_text.split(),
                    sender_label=command.get("user_name") or command["user_id"],
                    reply_to=None,  # slash commands aren't messages — no thread anchor
                    chat_name=channel_name,  # Slack channel name (no API call)
                )
                dispatch(ctx)
            except Exception:
                logger.exception("Slack: failed handling command")

        self._run_socket()

    def _run_socket(self):
        # Keep command registration on the shared Bolt app. Only replace the
        # transport, and never close it from one of its own worker callbacks.
        #
        # Workaround for https://github.com/slackapi/python-slack-sdk/issues/2268:
        # the SDK reads every session on one thread, and a dropped connection can
        # leave a stale OpenSSL error there that breaks all later sessions. A new
        # handler brings a new thread. Reconsider this once the SDK is fixed.
        # The stale error decides the exception type, so count every OSError.
        delay = 10
        while not self._stopped.is_set():
            errors = self._errors = Queue()
            if self._stopped.is_set():
                return

            handler = None
            try:
                handler = SocketModeHandler(self._app, self.config.slack_app_token)

                # Runs on the SDK thread that failed.
                def on_error(error, inbox=errors, client=handler.client):
                    if isinstance(error, OSError):
                        inbox.put(time.monotonic())
                        _log_socket_error(client, error)

                handler.client.on_error_listeners.append(on_error)
                handler.connect()
                started = time.monotonic()
                recent = deque(maxlen=3)
                while not self._stopped.is_set():
                    when = errors.get()
                    if when is None:
                        return
                    recent.append(when)
                    if len(recent) == 3 and when - recent[0] <= 60:
                        if recent[0] - started >= 300:
                            delay = 10
                        logger.warning("Slack: 3 socket errors within 60s, "
                                       "restarting Socket Mode in %ds", delay)
                        break
            except Exception as exc:
                code = _fatal_error_code(exc)
                if code:
                    logger.error("Slack: adapter stopped, Slack rejected the app token (%s). "
                                 "Fix the token or app settings and restart the bot.", code)
                    raise
                detail = " ".join(str(exc).split())[:200]  # may be a whole HTML page
                logger.warning("Slack: opening socket failed (%s: %s), retrying in %ds",
                               type(exc).__name__, detail, delay)
            finally:
                if handler is not None:
                    try:
                        handler.close()
                    except Exception:
                        logger.exception("Slack: handler close failed")

            if self._stopped.is_set() or self._stopped.wait(delay):
                return
            delay = min(delay * 2, 300)

    def stop(self) -> None:
        self._stopped.set()
        self._errors.put(None)

    def send(self, chat_id, text, *, monospace=False, reply_to=None) -> None:
        # Chunk first, then wrap each chunk, so a code block is never split.
        limit = _MAX_LEN - 8 if monospace else _MAX_LEN  # 8 covers ```\n…\n```
        for chunk in chunk_text(text, limit):
            # Escaped AFTER chunking (Slack's own limit is far above ours, so
            # the growth is harmless, and an entity is never cut in half).
            chunk = _escape(chunk)
            if monospace:
                # A ``` in the text would close the code block early.
                chunk = chunk.replace("```", "`\u200b`\u200b`")
            body = f"```\n{chunk}\n```" if monospace else chunk
            try:
                self._app.client.chat_postMessage(channel=chat_id, text=body)
            except Exception as e:
                logger.warning("Slack: send to %s failed: %s", chat_id, e)
