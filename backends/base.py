"""Edition-agnostic server backend interface.

A ``ServerBackend`` hides every difference between a Java server (RCON transport,
verbose ``latest.log``, per-player ``.dat`` files) and a Bedrock server (terminal
multiplexer transport, terse ``console.log``, LevelDB-embedded player data) from
the rest of the bot.

The edition-agnostic core (Telegram handlers, backup-chain bookkeeping,
scheduling) talks only to this interface and checks ``CAPABILITIES`` before
offering features that a given edition can't support.

Line parsing and the shared player-state bookkeeping deliberately stay in
``bot.py`` (edition-dispatched) to avoid a circular import; the backend owns
command transport, the save/flush sequence, and server-side queries.
"""

import logging
import re
import secrets
import shlex
import time
import unicodedata
from abc import ABC, abstractmethod
from pathlib import Path

logger = logging.getLogger("diamondsign")

# Minecraft formatting codes: the section sign (§, U+00A7) followed by one
# color/style char. They render as garbage in a chat message, so strip them
# from anything shown to the user.
_RE_MC_FORMAT = re.compile("§.")


def strip_minecraft_formatting(text: str) -> str:
    return _RE_MC_FORMAT.sub("", text)

# Normalized event types yielded by line parsing.
EVENT_JOIN = "join"
EVENT_LEAVE = "leave"
EVENT_DEATH = "death"
EVENT_ACHIEVEMENT = "achievement"
EVENT_CHAT = "chat"

# Non-event capabilities.
CAP_PLAYER_RESTORE = "player_restore"
CAP_STATS = "stats"  # backend can answer /stats and /playtime


# Free space a small write (an incremental's margin, a /restore_player) must
# leave: refusing up front beats freezing the world -- or, on Bedrock,
# stopping the server -- only to fail on a full disk.
SMALL_WRITE_MARGIN = 100 * 1024 * 1024


def free_space_problem(paths, need_bytes: int = 0) -> str | None:
    """None if every path's disk has ``need_bytes`` + SMALL_WRITE_MARGIN free,
    else a message naming the short one. A path that can't be measured is
    skipped (never blocks on a failed statvfs)."""
    import shutil
    want = need_bytes + SMALL_WRITE_MARGIN
    for path in paths:
        p = Path(path).absolute()
        while not p.exists() and p.parent != p:
            p = p.parent
        try:
            free = shutil.disk_usage(p).free
        except OSError:
            continue
        if free < want:
            return (f"not enough disk space: {free / 1024 ** 2:.0f} MB free on "
                    f"{p}, at least {want / 1024 ** 2:.0f} MB needed")
    return None


class BackendUnavailable(Exception):
    """Raised when a backend cannot operate at all (e.g. Bedrock with no
    tmux/screen session hosting the server). ``main()`` catches this and exits
    gracefully with a clear message."""


class NotSupported(Exception):
    """Raised by a backend method that an edition does not implement (e.g.
    per-player restore on Bedrock). Callers should gate on ``CAPABILITIES``
    rather than relying on catching this, but it guards against misuse."""


MSG_PREFIX = "<ethereal voice>"


# Bidi embedding/override/isolate controls: they can make a line read
# differently from what it says (U+202A-202E, U+2066-2069).
_BIDI_CONTROLS = (frozenset(range(0x202A, 0x202F)) | frozenset(range(0x2066, 0x206A))
                  | {0x200E, 0x200F, 0x061C})  # + LRM, RLM, ALM


def clean_chat_text(text: str) -> str:
    """Make chat-supplied text safe to show in game or write to a log: drop
    ``§`` (Minecraft formatting codes) and lone surrogates, turn control
    characters (newlines, tabs, …) and bidi controls into spaces, then
    collapse whitespace to single spaces.

    Other format characters are kept on purpose: ZWJ/ZWNJ and tag characters
    build emoji (family sequences, flags) and some scripts' words, and
    unassigned code points may just be emoji newer than this Python. Neither
    encoder relies on this for safety (Bedrock escapes all but [A-Za-z0-9],
    Java goes through json.dumps)."""
    out = []
    for ch in str(text):
        if ch == "\u00a7":
            continue
        cat = unicodedata.category(ch)
        if cat == "Cs":
            continue
        out.append(" " if cat == "Cc" or ord(ch) in _BIDI_CONTROLS else ch)
    return " ".join("".join(out).split())


# Characters that render as nothing (or a blank) although their category says
# letter/symbol/mark: Hangul fillers, the braille blank, the combining
# grapheme joiner, Khmer inherent vowels.
_BLANK_LOOKING = frozenset({0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x034F,
                            0x17B4, 0x17B5})


def has_visible_text(text: str) -> bool:
    """True if ``text`` would show something: at least one letter, number,
    punctuation or symbol that isn't one of the blank-looking ones, or a
    private-use or unassigned code point (Bedrock draws its button/emoji
    icons from private use; unassigned may be an emoji newer than this
    Python). Marks, format characters and separators alone show nothing."""
    return any((unicodedata.category(c)[0] in "LNPS"
                or unicodedata.category(c) in ("Co", "Cn"))
               and ord(c) not in _BLANK_LOOKING for c in text)


def clean_chat_name(name: str) -> str:
    """``clean_chat_text`` for a sender name, stricter: also drop every format
    character and blank-looking character, so "Al<ZWSP>ice" shows as "Alice"
    rather than as a look-alike of someone else's name."""
    kept = "".join(c for c in clean_chat_text(name)
                   if unicodedata.category(c) != "Cf"
                   and ord(c) not in _BLANK_LOOKING)
    return " ".join(kept.split())


# A cut can leave a ZWJ joining nothing. (Variation selectors and tag
# characters are left alone: they may complete the emoji before them.)
def _dangling(c: str) -> bool:
    return c == "\u200d"


class ServerBackend(ABC):
    """Abstract transport + save + query surface for one server edition."""

    # Set of capability/event strings this backend supports. Subclasses override.
    CAPABILITIES: set[str] = set()

    def __init__(self, config):
        self.config = config
        # Per-server state lives under data/<server-name>/ (config.data_dir),
        # so two servers in one process never share a state file.
        self.data_dir = config.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._watcher = None  # LogWatcher, attached after construction

    def _data_path(self, filename: str) -> Path:
        """Resolve a per-server state file under ``data/<key>/``."""
        return self.data_dir / filename

    def attach_watcher(self, watcher) -> None:
        """Give the backend the LogWatcher it uses to await server log lines.

        Construction happens before the watcher exists in ``main()``, so the
        watcher is wired in afterwards.
        """
        self._watcher = watcher

    def supports(self, cap: str) -> bool:
        return cap in self.CAPABILITIES

    # --- availability / readiness ---
    # True where is_online() costs a full console query (Bedrock): a caller
    # about to query the player list anyway should let that answer both.
    ONLINE_PROBE_IS_QUERY = False

    @abstractmethod
    def is_available(self, log_warnings: bool = False) -> bool:
        """Whether the backend is CONFIGURED to issue commands (RCON set up and
        server.properties valid for Java; a mux session for Bedrock). This is a
        config check — it does NOT mean the server process is running; use
        ``is_online`` for liveness."""

    def is_online(self) -> bool:
        """Whether the server PROCESS is currently running/reachable — distinct
        from ``is_available`` (config only). Subclasses probe cheaply (Java: the
        RCON port; Bedrock: the world-db lock). Defaults True so a backend
        without a probe doesn't over-restrict command gating."""
        return True

    def wait_until_online(self, log_fn=None, *, stall: float = 120,
                          cap: float = 900) -> bool:
        """Wait for the server to accept commands, tolerating a slow boot.

        Polls ``is_online`` and EXTENDS the wait as long as the server log keeps
        growing (boot in progress) — so a server that takes minutes to start
        (Paper + plugins on a Pi) isn't abandoned on a fixed timeout. Gives up
        only if the log stays idle for ``stall`` seconds with the server still
        offline (stuck/crashed), or after ``cap`` seconds overall. Uses
        ``is_online`` (a port/lock probe), so it's robust across the log rotation
        a restart causes — unlike matching a one-off 'ready' log line."""
        def log(msg):
            if log_fn:
                log_fn(msg)

        def size():
            try:
                return self.config.log_path.stat().st_size
            except OSError:
                return -1

        start = time.time()
        last_size, last_activity = size(), time.time()
        announced = False
        while time.time() - start < cap:
            if self.is_online():
                return True
            time.sleep(3)
            cur = size()
            if cur != last_size:            # log grew -> boot is making progress
                last_size, last_activity = cur, time.time()
                if not announced:
                    log("Server is starting (log active); waiting for it to "
                        "accept commands...")
                    announced = True
            elif time.time() - last_activity > stall:
                log(f"Server log idle for {int(stall)}s and still not accepting "
                    "commands — giving up.")
                return False
        log(f"Server did not come online within {int(cap)}s.")
        return False

    # --- command transport ---
    @abstractmethod
    def send_command(self, cmd: str) -> str:
        """Send a console command. Returns the command's textual response when
        the transport supports it (Java/RCON); returns ``""`` for fire-and-forget
        transports (Bedrock mux), where output must be read from the log."""

    def capture_command(self, full_cmd: str, timeout: float = 3.0) -> str:
        """Run a console command and return its textual response.

        Default suits transports whose ``send_command`` already returns the
        response (Java/RCON). Fire-and-forget transports (Bedrock mux) override
        this to read the server's output back from the captured log.
        """
        return self.send_command(full_cmd)

    # The server-side command that manages the player allow/whitelist. Java calls
    # it ``whitelist``; Bedrock calls it ``allowlist``. Subclasses override.
    ALLOWLIST_VERB = "whitelist"

    def allowlist_command(self, args: list, timeout: float = 3.0) -> str:
        """Run an allow/whitelist subcommand (on/off/add/remove/list/reload) and
        return the server's response. ``args`` is the subcommand + operands."""
        cmd = self.ALLOWLIST_VERB
        if args:
            cmd += " " + " ".join(args)
        # Java RCON responses carry § colour codes; strip them so the chat reply
        # is clean (Bedrock's captured output is already plain).
        return strip_minecraft_formatting(self.capture_command(cmd, timeout=timeout))

    # Whether seed_command() needs the server running. True here because the
    # base implementation asks the console (Java/RCON); Bedrock overrides it
    # to False, reading level.dat instead.
    SEED_NEEDS_ONLINE = True

    def seed_command(self, timeout: float = 5.0) -> str:
        """Ask the server for its world seed and return the console response.

        Both editions expose a ``seed`` console command (Java answers over
        RCON, Bedrock echoes to the captured console log), so this needs no
        per-edition override. The response is passed back verbatim rather
        than parsed: the exact wording differs between editions and across
        versions (Java brackets the value, Bedrock does not), and reporting
        whatever the server actually said is both simpler and more robust
        than pattern-matching it. Colour codes are stripped for chat.
        """
        return strip_minecraft_formatting(
            self.capture_command("seed", timeout=timeout))

    # --- /say: a chat user's line in the game chat ---
    # Encoded line budget (bytes), per edition; subclasses set their own.
    MSG_LINE_LIMIT = 600
    # Longest message considered before fitting it to the budget.
    _MSG_MAX_INPUT = 2000

    def _tellraw_line(self, name: str, message: str) -> str:
        """The console command that shows ``<ethereal voice> name: message``
        to every player. Edition-specific; ``name`` and ``message`` are
        already cleaned by ``clean_chat_text``."""
        raise NotImplementedError

    def tell_all(self, name: str, message: str, guard):
        """Show a chat user's message to every player via ``tellraw``.

        ``guard`` is the server's ``lifecycle_lock``: it is taken without
        waiting, only around the send, so a restore/update/start already under
        way blocks the message but a message never blocks them for longer than
        the send. Returns None if ``guard`` was busy (nothing sent), else
        ``(sent_text, trimmed)`` -- the message is shortened, never the
        encoded line cut, to fit ``MSG_LINE_LIMIT``."""
        # Fitting can take a while (re-encoding per dropped character), so
        # it's done before any lock is taken.
        line, sent, trimmed = self._fit_tellraw(name, message)
        if not self._send_guarded(line, guard):
            return None
        return sent, trimmed

    def _send_guarded(self, line: str, guard) -> bool:
        """Send ``line`` holding ``guard`` (taken without waiting); False if
        it was busy and nothing was sent."""
        if not guard.acquire(blocking=False):
            return False
        try:
            self.send_command(line)
        finally:
            guard.release()
        return True

    def _fit_tellraw(self, name: str, message: str):
        text = message[:self._MSG_MAX_INPUT]
        trimmed = len(text) < len(message)
        line = self._tellraw_line(name, text + ("…" if trimmed else ""))
        while len(line.encode("utf-8")) > self.MSG_LINE_LIMIT and text:
            # Drop a whole code point (never half an escape or surrogate
            # pair), plus any ZWJ / variation selector / tag it leaves
            # dangling, then re-encode.
            text = text[:-1]
            while text and (_dangling(text[-1]) or text[-1].isspace()):
                text = text[:-1]
            trimmed = True
            line = self._tellraw_line(name, text + "…")
        if len(line.encode("utf-8")) > self.MSG_LINE_LIMIT:
            # Only a name too long to leave room for any text gets here (/say
            # caps names at 32 characters, which always fits).
            raise ValueError("name too long to fit a message line")
        if trimmed and not has_visible_text(text):
            raise ValueError("nothing visible is left after shortening")
        return line, (text + "…" if trimmed else text), trimmed

    def broadcast(self, message: str) -> None:
        """Announce ``message`` to all players in-game via the console ``say``
        command. Works on both editions (Java over RCON, Bedrock over the mux).
        Newlines are stripped: ``say`` is a single line and the mux guard
        (backends/mux.py) refuses control characters anyway."""
        one_line = " ".join(message.split())
        if one_line:
            self.send_command(f"say {one_line}")

    # --- backup freeze/flush ---
    @abstractmethod
    def begin_save(self, log_fn=None) -> None:
        """Freeze the world and flush pending writes (Java: save-off + save-all;
        Bedrock: save hold)."""

    @abstractmethod
    def files_ready(self, log_fn=None) -> list[tuple[Path, int]] | None:
        """Return the consistent file set to copy.

        Java: returns ``None`` — the caller copies the whole directory after the
        filesystem settles. Bedrock: returns ``[(path, max_bytes), ...]`` from
        ``save query``; each file must be copied truncated to ``max_bytes``.
        """

    @abstractmethod
    def end_save(self, log_fn=None) -> None:
        """Resume normal saving (Java: save-on; Bedrock: save resume)."""

    # --- server-side queries ---
    @abstractmethod
    def query_online_players(self) -> list[str]:
        """Ask the server who is online. Raises on transport failure."""

    @abstractmethod
    def is_player_online(self, username: str) -> bool:
        """Whether ``username`` is currently online, per the server (not the
        bot's in-memory set). Used as the destructive-restore precondition."""

    # Per-player data restore (live ``.dat`` scanning + LevelDB editing) is
    # edition-specific and gated by ``CAP_PLAYER_RESTORE``. The Java
    # implementation lives in ``bot.py`` because it is tightly coupled to the
    # backup manifest/chain state; Bedrock simply omits the capability. The
    # backend's role there is limited to the save dance and ``is_player_online``.

    # --- server lifecycle (stop -> replace files -> start) ---
    # Used by Bedrock per-player restore and by the world-restore command on both
    # editions. Bedrock always overrides these; Java overrides them only when a
    # mux + start command are configured (else they stay NotSupported, and
    # ``can_restart`` is False so /restore is refused with a clear message).
    @property
    def can_restart(self) -> bool:
        """Whether this backend can stop and relaunch the server (needed for a
        world restore). Subclasses override based on their transport."""
        return False

    def stop_server(self, log_fn=None) -> bool:
        """Request a stop and return once the server has acknowledged it (actual
        shutdown is confirmed by ``wait_until_stopped``)."""
        raise NotSupported("stop_server")

    def wait_until_stopped(self, timeout: float = 120) -> bool:
        """Block until the server process is fully down (Bedrock: world db lock
        released; Java: RCON no longer answering)."""
        raise NotSupported("wait_until_stopped")

    def _confirm_console_free(self, timeout: float, log_fn=None):
        """Confirm the server's mux pane has returned to a shell prompt — i.e.
        the server process has fully exited and its world files/db are released.

        The server runs in a tmux/screen pane as ``<start cmd> | tee``; while it
        is up, an injected line reaches the *server's* console stdin, and once it
        exits the pane falls back to the *shell*. So we inject a command only a
        shell can satisfy — write a nonce to a sentinel file — and watch for that
        file. A running server takes the injection as a bogus console command
        (logged as unknown) and cannot create the file, so the file appearing
        means the pane is a shell again. Keying on a file the server can't write
        (rather than grepping the log) rules out a false positive from the server
        echoing the command back. Re-injects each probe so a line lands as soon
        as the shell is ready.

        Returns True (confirmed free), False (timed out), or None if there is no
        mux to inject through — the caller then trusts its own weaker signal.
        """
        mux = getattr(self, "_mux", None)
        if mux is None:
            return None

        def log(msg):
            if log_fn:
                log_fn(msg)

        nonce = secrets.token_hex(8)
        sentinel = (self.data_dir / "stopcheck").resolve()
        try:
            sentinel.unlink()  # clear any stale sentinel from a prior run
        except OSError:
            pass
        # Absolute path so the shell's cwd doesn't matter; quoted for safety.
        cmd = f"echo {nonce} > {shlex.quote(sentinel.as_posix())}"

        deadline = time.time() + timeout
        while time.time() < deadline:
            mux.send(cmd)       # -> server console (ignored) or shell (runs it)
            time.sleep(3)
            try:
                if sentinel.read_text().strip() == nonce:
                    sentinel.unlink()
                    return True
            except OSError:
                pass            # not written yet -> pane still busy with the server
        try:
            sentinel.unlink()
        except OSError:
            pass
        log("Console did not return to a shell prompt in time")
        return False

    def probe_stopped(self, timeout: float = 10, log_fn=None) -> bool | None:
        """Establish whether the server process has ALREADY exited, safely in
        either state — unlike ``is_online``, whose Bedrock probe types ``list``
        into the pane and so must not run blind.

        Returns True (confirmed stopped: the pane is a shell prompt — any
        server command injected now would run as a SHELL command), False
        (something still owns the console; treat the server as running), or
        None (no mux to probe through; state unknown).

        Two signals, definitive one first:

        1. ``is_online()``: a live server answers its console/port (Bedrock:
           ``list`` echoed into console.log; Java: the RCON port accepts). A
           response is definitive "running" — no further probing.
        2. Sentinel echo (``_confirm_console_free``): the server did not
           respond, so send a line only a shell can satisfy — write a nonce
           to a file. The file appearing proves a shell owns the console
           (stopped); silence within ``timeout`` means something unresponsive
           still holds it (treat as running; do NOT inject).

        A pane-process-tree check ("shell has no children == prompt") was
        tried as a faster first signal and removed: the pane shell can hold
        resident children at a prompt — in the wild it was a hung Ubuntu
        command-not-found handler spawned by earlier blind injections — so
        "has children" proves nothing (see backends/mux.py).

        Every decision is logged, so a misread is diagnosable from the bot
        log. Lifecycle paths (stop, restore, the save dance) must call this
        before injecting: after a hung shutdown that an admin resolved by
        hand, the pane is a prompt and blind injection executes there.
        """
        mux = getattr(self, "_mux", None)
        if mux is None:
            return None
        try:
            online = self.is_online()
        except Exception:
            online = False
        if online:
            logger.info("[%s] Probe: server responding -> running",
                        self.config.name)
            return False
        logger.info("[%s] Probe: server not responding — sentinel probe "
                    "decides...", self.config.name)
        result = self._confirm_console_free(timeout, log_fn=log_fn)
        logger.info("[%s] Probe: sentinel verdict: %s", self.config.name,
                    {True: "console free -> server stopped",
                     False: "console owned -> treating as running",
                     None: "no mux -> unknown"}[result])
        return result

    def force_stop(self, log_fn=None) -> bool:
        """Last-resort stop for a server that acknowledged ``stop`` but never
        exited (BDS is known to occasionally hang during shutdown): send
        Ctrl-C (SIGINT) to its console pane — exactly what an admin does by
        hand — and confirm the pane returned to a shell prompt. Retries the
        interrupt a few times; True only when the exit is confirmed.

        Only appropriate when losing unflushed state is acceptable (e.g. a
        world restore is about to replace the files anyway) — callers make
        that call.
        """
        mux = getattr(self, "_mux", None)
        if mux is None:
            return False

        def log(msg):
            if log_fn:
                log_fn(msg)

        for attempt in range(1, 4):
            log(f"Interrupting the server (Ctrl-C, attempt {attempt}/3)...")
            mux.interrupt()
            if self._confirm_console_free(20, log_fn=None):
                return True
        log("Server did not exit after Ctrl-C")
        return False

    def relaunch(self, log_fn=None) -> bool:
        """Relaunch the server and return once it reports ready."""
        raise NotSupported("relaunch")

    # --- per-player restore (edition-agnostic surface; gated by CAP_PLAYER_RESTORE) ---
    # The /restore_player handler is a thin 3-step state machine over these; the
    # edition-specific work (Java: replace one <uuid>.dat live; Bedrock: stop ->
    # edit the world LevelDB -> relaunch) lives in the subclasses.
    def resolve_player(self, name: str, names: dict):
        """Case-insensitive name -> (canonical_name, player_id), or None.

        player_id is the player-names registry key — a UUID on Java, an xuid on
        Bedrock. Default suits both; subclasses rarely need to override.
        """
        target = name.lower()
        for player_id, canonical in names.items():
            if canonical.lower() == target:
                return canonical, player_id
        return None

    def list_player_versions(self, player_id: str, chain: tuple) -> list:
        """Restore points for a player, newest first. Each is a dict with at
        least ``timestamp`` and ``source`` (for display) plus backend-internal
        keys consumed by ``restore_player``. ``chain`` is ``(chain_id,
        base_full)`` from the backup manifest."""
        raise NotSupported("list_player_versions")

    def restore_player(self, username: str, player_id: str, version: dict,
                       status_cb=None) -> None:
        """Perform the restore for one ``version`` from ``list_player_versions``.
        Assumes the caller holds the backup mutex. ``status_cb(msg)`` reports
        progress (the handler forwards it to Telegram)."""
        raise NotSupported("restore_player")

    def learn_player(self, name: str, player_id: str, idents: list) -> bool:
        """Persist a learned identity binding (Bedrock only; no-op elsewhere)."""
        return False

    def known_identities(self) -> set:
        """All identity uuids already bound to some player (Bedrock only)."""
        return set()

    # --- player-name registry (the bot's `names` dict is sourced from here) ---
    # Java keeps player_names.json keyed by UUID; Bedrock projects names from its
    # richer bedrock_players.json keyed by xuid. Either way bot.py just sees a
    # {player_id: name} dict.
    @abstractmethod
    def load_names(self) -> dict:
        """Return the {player_id: name} registry from disk."""

    @abstractmethod
    def register_name(self, player_id: str, name: str) -> bool:
        """Persist player_id -> name. Returns True if it created/changed an entry
        (used only for logging — Bedrock may still touch last_seen and return
        False)."""

    # --- stats (gated by CAP_STATS) ---
    def list_known_players(self, names: dict) -> list:
        """Player names for /list. Default: the registry's names."""
        return sorted(set(names.values()))

    def player_stats(self, names: dict) -> list:
        """Per-player stat dicts for /stats and /playtime. Each has at least
        ``name`` and ``time_played_hours``; richer editions add more fields."""
        raise NotSupported("player_stats")

    # --- online-time tracking (Bedrock only; no-op default) ---
    def record_player_session(self, event_type: str, player_id: str) -> None:
        """Accumulate connected time from a join/leave event."""

    def reset_open_sessions(self) -> None:
        """Clear sessions left open by a crash (called at startup)."""

    def checkpoint_open_sessions(self) -> None:
        """Bank elapsed time for open sessions without ending them, so a later
        crash loses at most the time since this checkpoint."""

    def close_open_sessions(self) -> None:
        """Flush any open sessions (called on graceful shutdown)."""
