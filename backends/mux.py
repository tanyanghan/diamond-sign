"""Terminal-multiplexer command injection for Bedrock servers.

Bedrock Dedicated Server has no RCON; commands are typed on the server's stdin.
When the server runs inside a tmux or screen session (the user runs it under
byobu, which wraps either), we can inject a command by sending keystrokes to
that session. Command *output* is not captured here — it appears on the
server's stdout, which the caller tails from console.log.

``detect()`` finds whichever multiplexer is hosting the server, or returns None
(the BedrockBackend then refuses to start). With no session named it only ever
answers when there is exactly ONE session to choose from: what gets typed into
the target includes ``stop``, Ctrl-C and a shell command line, so "the first
session listed" is not a guess worth making.
"""

import logging
import re
import subprocess
import threading
import time

logger = logging.getLogger("diamondsign")

# Serialise all injections process-wide: two senders interleaving keystrokes into
# the same pane is what corrupted "save hold" into "ave" in the wild. A short
# settle after each line keeps the server's stdin reader from coalescing rapid
# back-to-back commands.
_send_lock = threading.Lock()
_SETTLE_SECONDS = 0.3


class ConsoleMultiplexer:
    """Base class: knows how to send one command line to a session."""

    name = "mux"

    def __init__(self, target: str):
        self.target = target  # session (tmux) or session name / pid.name (screen)

    def send(self, cmd: str) -> None:
        """Inject one command line, after rejecting any that contains a control
        character.

        This is the single chokepoint for Bedrock console injection. Every legit
        command is either a fixed literal (``save hold``, ``list``, …) or
        ``allowlist <sub> <name>`` whose ``<name>`` /allowlist validated as words
        of ``[A-Za-z0-9_]`` separated by single spaces (double-quoted when it has
        a space), or a /say ``tellraw`` whose text is ``[A-Za-z0-9]`` plus
        ``\\uXXXX`` escapes only (backends/bedrock.py ``_rawtext_escape``) — all
        inert even at a shell prompt. A control char here means the input was
        not what the caller thinks. Refuse rather than send a partial or a second
        line: a newline would submit an extra console command (injection), and a
        CR/other control byte can corrupt the keystroke stream. Defence in depth
        so a future caller that forwards richer text (e.g. shlex-quoted args or a
        chat relay) can't turn this into a command-injection sink."""
        if any(ord(c) < 0x20 or ord(c) == 0x7f for c in cmd):
            logger.warning("mux: refusing command with control character(s): %r",
                           cmd)
            return
        self._send_line(cmd)

    def _send_line(self, cmd: str) -> None:  # pragma: no cover - subclass duty
        """Actually inject one already-sanitised command line."""
        raise NotImplementedError

    def interrupt(self) -> None:  # pragma: no cover - subclass duty
        """Send Ctrl-C (SIGINT) to the pane's foreground process — what an
        admin does by hand to a server that hung during shutdown. Deliberately
        not routed through send(), which refuses control characters: this is a
        keystroke, not a command line."""
        raise NotImplementedError

    # NOTE: a pane-process-tree check ("shell has no children == bare prompt")
    # was tried here as a fast stopped-server probe and removed: in the wild
    # (2026-07-15) the pane's shell held a resident child even at the prompt
    # (suspended job / lingering pipe reader / nested shell), so "has
    # children" is no proof of a running server. Liveness is decided by the
    # backend instead: is_online() + the sentinel echo (base.probe_stopped).

    @property
    def pin(self) -> str:
        """A ``mux.session`` value that finds this same target again."""
        return self.target

    def __repr__(self) -> str:
        return f"{type(self).__name__}(target={self.target!r})"


class AmbiguousSession(Exception):
    """No session was named and more than one is live."""

    def __init__(self, kind: str, sessions: list):
        super().__init__(
            f"{len(sessions)} {kind} sessions are live ({', '.join(sessions)}) "
            "and mux.session doesn't say which one hosts the server")
        self.sessions = sessions


def _run(args: list[str]) -> subprocess.CompletedProcess | None:
    """Run a command, returning the CompletedProcess or None if the binary is
    missing. stdout/stderr captured as text."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        logger.warning("mux: command timed out: %s", " ".join(args))
        return None


class TmuxMux(ConsoleMultiplexer):
    name = "tmux"

    @classmethod
    def detect(cls, session: str = "") -> "TmuxMux | None":
        res = _run(["tmux", "list-sessions", "-F", "#{session_name}"])
        if res is None or res.returncode != 0:
            return None
        sessions = [s.strip() for s in res.stdout.splitlines() if s.strip()]
        if not sessions:
            return None
        if session:
            # ``session`` may be a full send-keys target: "name",
            # "name:window", or "name:window.pane". Only the part before the
            # first ':' is the session name to verify; the whole string is kept
            # as the target so a specific window/pane can be pinned. Pinning the
            # window matters with byobu grouped sessions, where the active-window
            # pointer is shared and unreliable.
            name = session.split(":", 1)[0]
            return cls(session) if name in sessions else None
        if len(sessions) > 1:
            raise AmbiguousSession("tmux", sessions)
        return cls(sessions[0])

    def _send_line(self, cmd: str) -> None:
        # `-l` sends the command as a LITERAL string so tmux never interprets a
        # word as a key name (and never coalesces/escapes characters). Enter is
        # sent as a separate keystroke. Both are serialised + settled so two
        # commands can't interleave in the pane.
        with _send_lock:
            _run(["tmux", "send-keys", "-t", self.target, "-l", "--", cmd])
            _run(["tmux", "send-keys", "-t", self.target, "Enter"])
            time.sleep(_SETTLE_SECONDS)

    def interrupt(self) -> None:
        with _send_lock:
            _run(["tmux", "send-keys", "-t", self.target, "C-c"])
            time.sleep(_SETTLE_SECONDS)


# The screen server rebuilds a -X command in a 768-byte buffer (MAXSTR) and
# drops what doesn't fit ("Remote command too long").
_SCREEN_MAX_STUFF = 740

# screen -ls lines look like: "\t12345.mc\t(Detached)"
_RE_SCREEN = re.compile(r'^\s*(\d+\.\S+)', re.MULTILINE)


class ScreenMux(ConsoleMultiplexer):
    name = "screen"

    def __init__(self, target: str, window: str = "0"):
        super().__init__(target)
        self.window = window

    @classmethod
    def detect(cls, session: str = "") -> "ScreenMux | None":
        # `screen -ls` exits non-zero even when sessions exist, so parse stdout.
        res = _run(["screen", "-ls"])
        if res is None:
            return None
        entries = _RE_SCREEN.findall(res.stdout)  # e.g. ["12345.mc", ...]
        if not entries:
            return None
        if session:
            # ``session`` may be "name" or "name:window"; the window (a screen
            # window number) pins which window receives commands.
            name, _, window = session.partition(":")
            window = window or "0"
            for e in entries:
                if e == name or e.split(".", 1)[-1] == name:
                    return cls(e, window)
            return None
        if len(entries) > 1:
            raise AmbiguousSession("screen", entries)
        return cls(entries[0])

    @property
    def pin(self) -> str:
        # By name, not "pid.name": the pid changes if the session is recreated.
        return f"{self.target.split('.', 1)[-1]}:{self.window}"

    def _send_line(self, cmd: str) -> None:
        # `stuff` injects literal text; the trailing newline submits the line.
        # `-p <window>` selects which window of the session receives it.
        # Serialised + settled so commands can't interleave in the window.
        #
        # NOT literal as given, though: the screen server wraps the argument
        # in double quotes and runs it through its command parser (socket.c
        # DoCommandMsg -> process.c Parse; read in 4.9.0-5.0.1), where a
        # backslash starts an escape, ``^X`` is a control character and
        # ``$NAME`` an environment variable. Unescaped, /say's \uXXXX escapes
        # only survived by luck, a trailing backslash or caret lost the whole
        # command, and ``$`` text was expanded. ``"`` is escaped by the server
        # itself and must be left alone.
        text = (cmd.replace("\\", "\\\\").replace("^", "\\^")
                .replace("$", "\\$"))
        if len(text) + text.count('"') > _SCREEN_MAX_STUFF:
            logger.warning("mux: command is longer than screen accepts in one "
                           "-X call (%d bytes); it will probably be dropped",
                           len(text))
        with _send_lock:
            _run(["screen", "-S", self.target, "-p", self.window,
                  "-X", "stuff", text + "\n"])
            time.sleep(_SETTLE_SECONDS)

    def interrupt(self) -> None:
        # ^C is ASCII 0x03; `stuff` delivers it as a raw keystroke.
        with _send_lock:
            _run(["screen", "-S", self.target, "-p", self.window,
                  "-X", "stuff", "\x03"])
            time.sleep(_SETTLE_SECONDS)


def detect(session: str = "", quiet: bool = False) -> ConsoleMultiplexer | None:
    """Return the multiplexer hosting the server (tmux preferred), or None.

    If ``session`` is given it must match. Otherwise a session is used only
    when it is the ONLY one live in that multiplexer; with several,
    ``AmbiguousSession`` is raised (it used to be "the first one listed",
    which could be anything the same user had open). ``quiet`` skips the
    "Detected ..." log line, for callers that re-check a known target.
    """
    mux = TmuxMux.detect(session) or ScreenMux.detect(session)
    if mux and not quiet:
        logger.info("Detected %s session for command injection: %s",
                    mux.name, mux.target)
    return mux
