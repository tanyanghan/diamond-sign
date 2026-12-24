"""Central configuration for Diamond Sign.

Loads a hierarchical JSON config (``diamondsign.json``): a list of **bots**, each
with its chat identity (Telegram/Slack tokens + platforms) and a list of
Minecraft **servers**. This lets one process run either shape — many
single-server bots, or one bot fronting several servers, or any mix.

The rest of the code receives an ``AppConfig`` (``.bots`` -> ``BotConfig`` ->
``.servers`` -> ``ServerConfig``). Each ``ServerConfig`` is per-server (edition,
dir, rcon/mux, backups) and owns its ``data_dir`` (``data/<server-name>/``);
chat tokens live on ``BotConfig``.

Also hosts the world-layout helpers (``read_server_properties``,
``get_level_name``) shared by ``bot.py`` and the backends.
"""

import json
import os
import math
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Recognised server editions.
EDITION_JAVA = "java"
EDITION_BEDROCK = "bedrock"
_EDITIONS = (EDITION_JAVA, EDITION_BEDROCK)

_KNOWN_PLATFORMS = ("telegram", "slack")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONFIG_PATH = _REPO_ROOT / "diamondsign.json"
_EXAMPLE_PATH = _REPO_ROOT / "diamondsign.example.json"
_DATA_DIR = _REPO_ROOT / "data"            # per-server state lives in data/<key>/


class ConfigError(Exception):
    """Raised when the config is missing or misconfigured. The message lists
    every problem; the caller (bot.py) prints it and stops."""


def _slug(name: str) -> str:
    """Filesystem-safe directory key for a server name (data/<key>/)."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-._")
    return s or "server"


# ---------------------------------------------------------------------------
# Config dataclasses
# ---------------------------------------------------------------------------
@dataclass
class ServerConfig:
    """One Minecraft server. ``log_path`` is derived from the edition (Java:
    ``logs/latest.log``; Bedrock tails the captured-stdout ``console.log``).
    ``data_dir`` is where this server's state files live, namespaced by name."""
    name: str
    edition: str
    minecraft_dir: Path
    backup_dir: Path

    # Edition-specific settings — parsed from the nested "edition" object
    # ({"type": ..., ...}). rcon.* is Java-only; console_log and
    # bedrock_script_events are Bedrock-only.
    rcon_host: str = "localhost"
    rcon_port: int = 25575
    rcon_password: str = ""
    console_log: Path | None = None
    bedrock_script_events: bool = False

    # Shared (both editions), parsed from the server top level:
    #   mux — Bedrock's console transport AND Java's optional /restore restart;
    #   chat_relay — relay in-game chat to the chat platforms (an on/off toggle;
    #   on Bedrock it additionally requires bedrock_script_events).
    mux_session: str = ""
    mux_start_cmd: str = ""
    chat_relay: bool = False

    # Backup behaviour (edition-agnostic)
    incremental_enabled: bool = False
    incremental_interval_minutes: int = 15
    backup_hour: int = 4
    backup_schedule: str = "daily"
    # Optional off-server copy run after each backup; "{file}" is replaced with
    # the backup zip path (e.g. "rsync -az {file} user@nas:/backups/"). Empty
    # disables the copy step.
    backup_copy_cmd: str = ""
    # Retention: keep this many full backups (the most recently used valid
    # ones, plus the current chain's base) and the incrementals built on them;
    # older ones are pruned after the scheduled full. 0 keeps everything.
    keep_full: int = 2
    # World-restore (/restore): take a fresh full backup of the CURRENT world
    # before wiping it (a recoverable pre-restore snapshot). Off by default
    # (faster, less disk); when off, /restore is a direct stop -> wipe -> extract.
    pre_restore_backup: bool = False
    # Seconds of in-game "server restoring, you'll be disconnected" warning before
    # /restore stops the server.
    restore_warning_seconds: int = 15

    # --- server-version updates (/update_server) ---
    # Whether this server takes part in release monitoring at all.
    updates_enabled: bool = True
    # Java only: the jar the start command actually launches, relative to
    # minecraft_dir. /update_server overwrites exactly this path, so a version bump
    # never has to rewrite mux_start_cmd (or the operator's shell aliases).
    # The jar filename appears NOWHERE else in the code — it lives only
    # inside the opaque start_cmd string — so the updater has no other way
    # to know what to replace.
    server_jar: str = "server.jar"
    # Java only: which upstream to follow, "paper" or "vanilla". Empty means
    # auto — detected from the version line in the startup log, defaulting
    # to vanilla until a Paper banner is seen.
    java_flavor: str = ""
    # Stay on the current Minecraft version and only take new builds of it
    # (Paper). Off means a new Minecraft version is also offered — which
    # migrates the world format irreversibly, so it is always labelled as such.
    updates_pin_mc_version: bool = False

    @property
    def log_path(self) -> Path:
        if self.edition == EDITION_BEDROCK:
            return self.console_log or (self.minecraft_dir / "console.log")
        return self.minecraft_dir / "logs" / "latest.log"

    @property
    def key(self) -> str:
        """Unique, filesystem-safe key used for ``data/<key>/``."""
        return _slug(self.name)

    @property
    def data_dir(self) -> Path:
        return _DATA_DIR / self.key


@dataclass
class BotConfig:
    """One chat identity (one Telegram bot and/or one Slack app) serving a set
    of servers. Token attribute names match the old ServerConfig so the chat
    adapters need no changes."""
    name: str
    platforms: tuple = ("telegram",)
    bot_token: str = ""          # Telegram (from @BotFather)
    slack_bot_token: str = ""    # xoxb-… (Slack Web API)
    slack_app_token: str = ""    # xapp-… (Slack Socket Mode)
    servers: list = field(default_factory=list)   # list[ServerConfig]


@dataclass
class AppConfig:
    """The whole config: every bot (each with its servers)."""
    bots: list = field(default_factory=list)      # list[BotConfig]
    # Low-disk levels for every disk the servers use, each ("x", N) = N times
    # the full backups of every server backing up to that disk, or ("gb", N)
    # = N GB free. Warn below the first; prune surplus backups below the
    # second. ("bad", raw) is reported by validate_config.
    low_disk_warn: tuple = ("x", 4.0)
    low_disk_prune: tuple = ("x", 2.0)

    def all_servers(self) -> list:
        return [s for b in self.bots for s in b.servers]

    def bot(self, name: str):
        for b in self.bots:
            if b.name == name:
                return b
        return None


# ---------------------------------------------------------------------------
# JSON -> dataclasses
# ---------------------------------------------------------------------------
_SCHEDULES = ("daily", "weekly", "monthly")


def _int(d: dict, key: str, default: int, zero_is_default: bool = False) -> int:
    """``d[key]`` as an int; ``default`` when it is absent, null or "".

    ``x or default`` must not be used for settings where 0 means something:
    it turned ``backup.hour: 0`` (midnight) into 4 and
    ``restore_warning_seconds: 0`` (no warning) into 15.
    """
    v = d.get(key)
    if v is None or v == "" or (zero_is_default and v == 0):
        return default
    if isinstance(v, bool) or isinstance(v, float) and not v.is_integer():
        raise ValueError(f'"{key}" must be a whole number (got {v!r})')
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ValueError(f'"{key}" must be a whole number (got {v!r})')


def _server_from_dict(d: dict) -> ServerConfig:
    # Edition-specific settings are nested under "edition": a tagged object
    # {"type": "java"|"bedrock", ...}. Java carries "rcon"; Bedrock carries
    # "bedrock_script_events" and "console_log". A bare string (or a missing
    # object) still names the type — there are then no nested settings, and
    # validate_config flags an unknown/blank type.
    ed = d.get("edition")
    if not isinstance(ed, dict):
        ed = {"type": ed} if isinstance(ed, str) else {}
    edition = (ed.get("type") or EDITION_JAVA).strip().lower()

    mc_raw = (d.get("minecraft_dir") or "").strip()
    mc_dir = Path(os.path.expanduser(mc_raw)) if mc_raw else None
    name = (d.get("name") or "").strip()
    if not name and mc_dir is not None:
        # Fall back to the Minecraft level-name, slugified: the user didn't type
        # this, and level-names routinely contain spaces (e.g. "Bedrock level"),
        # so make it a safe key rather than tripping name validation. An
        # explicitly-set name is left as-is and validated (see validate_config).
        name = _slug(get_level_name(mc_dir))

    rcon = ed.get("rcon") or {}          # Java-only (under "edition")
    updates = d.get("updates") or {}     # shared (server top level)
    mux = d.get("mux") or {}             # shared (server top level)
    backup = d.get("backup") or {}
    incr = backup.get("incremental") or {}

    backup_dir = Path(os.path.expanduser(backup.get("dir") or "~/minecraft_backup"))

    console_cfg = ed.get("console_log")  # Bedrock-only (under "edition")
    console_raw = console_cfg.strip() if isinstance(console_cfg, str) else ""
    if console_raw:
        console_log = Path(os.path.expanduser(console_raw))
    elif edition == EDITION_BEDROCK and mc_dir is not None:
        console_log = mc_dir / "console.log"
    else:
        console_log = None

    mux_start = (mux.get("start_cmd") or "").strip()
    if not mux_start and edition == EDITION_BEDROCK and mc_dir is not None:
        log_target = console_log or (mc_dir / "console.log")
        mux_start = (f"cd {shlex.quote(mc_dir.as_posix())} && "
                     f"./bedrock_server 2>&1 | tee -a "
                     f"{shlex.quote(log_target.as_posix())}")

    return ServerConfig(
        name=name,
        edition=edition,
        minecraft_dir=mc_dir if mc_dir is not None else Path(""),
        backup_dir=backup_dir,
        rcon_host=(rcon.get("host") or "localhost"),
        rcon_port=_int(rcon, "port", 25575, zero_is_default=True),
        rcon_password=(rcon.get("password") or ""),
        console_log=console_log,
        bedrock_script_events=bool(ed.get("bedrock_script_events", False)),
        mux_session=(mux.get("session") or "").strip(),
        mux_start_cmd=mux_start,
        chat_relay=bool(d.get("chat_relay", False)),
        incremental_enabled=bool(incr.get("enabled", False)),
        incremental_interval_minutes=_int(incr, "interval_minutes", 15,
                                          zero_is_default=True),
        backup_hour=_int(backup, "hour", 4),
        backup_schedule=(backup.get("schedule") or "daily").lower(),
        backup_copy_cmd=(backup.get("copy_cmd") or "").strip(),
        keep_full=_int(backup, "keep_full", 2),
        pre_restore_backup=bool(backup.get("pre_restore_backup", False)),
        restore_warning_seconds=_int(backup, "restore_warning_seconds", 15),
        updates_enabled=bool(updates.get("enabled", True)),
        server_jar=(ed.get("server_jar") or "server.jar").strip(),
        java_flavor=(ed.get("flavor") or "").strip().lower(),
        updates_pin_mc_version=bool(updates.get("pin_mc_version", False)),
    )


def _bot_from_dict(d: dict) -> BotConfig:
    platforms = tuple(str(p).strip().lower()
                      for p in (d.get("platforms") or ["telegram"])
                      if str(p).strip()) or ("telegram",)
    tg = d.get("telegram") or {}
    sl = d.get("slack") or {}
    return BotConfig(
        name=(d.get("name") or "").strip(),
        platforms=platforms,
        bot_token=(tg.get("bot_token") or "").strip(),
        slack_bot_token=(sl.get("bot_token") or "").strip(),
        slack_app_token=(sl.get("app_token") or "").strip(),
        servers=[_server_from_dict(s) for s in (d.get("servers") or [])],
    )


def _app_from_dict(doc: dict) -> AppConfig:
    return AppConfig(bots=[_bot_from_dict(b) for b in (doc.get("bots") or [])],
                     low_disk_warn=_disk_level(doc, "low_disk_warn", 4.0),
                     low_disk_prune=_disk_level(doc, "low_disk_prune", 2.0))


_LEVEL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[xX]\s*$")


def _disk_level(doc: dict, key: str, default_x: float) -> tuple:
    """Parse a low-disk level: "4x" (times the full backups on that disk) or
    a number (GB free). Missing/null: the default multiple. The older
    ``<key>_gb`` spelling is still read."""
    raw = doc.get(key)
    if raw is None:
        raw = doc.get(key + "_gb")
    if raw is None:
        return ("x", default_x)
    if isinstance(raw, bool):
        return ("bad", raw)
    if isinstance(raw, (int, float)):
        try:
            return ("gb", float(raw))
        except OverflowError:
            return ("bad", raw)
    if isinstance(raw, str):
        m = _LEVEL_RE.match(raw)
        if m:
            return ("x", float(m.group(1)))
        try:
            return ("gb", float(raw.strip()))
        except ValueError:
            pass
    return ("bad", raw)


def describe_disk_level(level: tuple) -> str:
    kind, n = level
    return f"{n:g}x" if kind == "x" else f"{n:g} GB"


# Track which server had no explicit minecraft_dir so validation can flag it
# (Path("") would otherwise resolve to ".", which is a real directory).
def _has_dir(server: ServerConfig) -> bool:
    return str(server.minecraft_dir) not in ("", ".")


def validate_config(app: AppConfig) -> list:
    """Return a human-readable list of every problem; empty means good to go."""
    problems = []
    if not app.bots:
        problems.append('no bots configured (need at least one entry under "bots")')

    for key, level in (("low_disk_warn", app.low_disk_warn),
                       ("low_disk_prune", app.low_disk_prune)):
        if level[0] == "bad" or not math.isfinite(level[1]) or level[1] < 0 \
                or level[1] > (1000 if level[0] == "x" else 10 ** 6):
            problems.append(f'{key} must be a multiple of the full backup size '
                            f'like "2x", or a number of GB like 10 '
                            f'(got {level[1]!r})')
    warn, prune = app.low_disk_warn, app.low_disk_prune
    if warn[0] == prune[0] != "bad" and warn[1] < prune[1]:
        problems.append(
            f"low_disk_warn ({describe_disk_level(warn)}) is below "
            f"low_disk_prune ({describe_disk_level(prune)}) -- the warning "
            "must come before backups are pruned")
    seen_bots = set()
    seen_keys = {}
    # (rcon_host, rcon_port) -> server name. Both default, so two Java servers
    # that simply omit edition.rcon.port share localhost:25575 without a word.
    seen_rcon = {}
    for bi, bot in enumerate(app.bots):
        blabel = bot.name or f"bot[{bi}]"
        if not bot.name:
            problems.append(f"{blabel}: missing \"name\"")
        elif bot.name in seen_bots:
            problems.append(f"bot name '{bot.name}' is used more than once")
        seen_bots.add(bot.name)

        bad = [p for p in bot.platforms if p not in _KNOWN_PLATFORMS]
        if bad:
            problems.append(f"{blabel}: unknown platforms {bad}; "
                            f"allowed {list(_KNOWN_PLATFORMS)}")
        if "telegram" in bot.platforms and not bot.bot_token:
            problems.append(f"{blabel}: telegram.bot_token required for telegram "
                            "(get one from @BotFather)")
        if "slack" in bot.platforms:
            if not bot.slack_bot_token:
                problems.append(f"{blabel}: slack.bot_token required (xoxb-...)")
            if not bot.slack_app_token:
                problems.append(f"{blabel}: slack.app_token required (xapp-...)")

        if not bot.servers:
            problems.append(f"{blabel}: has no servers")
        for si, s in enumerate(bot.servers):
            slabel = f"{blabel} / {s.name or f'server[{si}]'}"
            if not _has_dir(s):
                problems.append(f"{slabel}: minecraft_dir is required")
            elif not s.minecraft_dir.is_dir():
                problems.append(f"{slabel}: minecraft_dir does not exist: "
                                f"{s.minecraft_dir}")
            if s.edition not in _EDITIONS:
                problems.append(f"{slabel}: edition.type must be one of "
                                f"{list(_EDITIONS)} (got '{s.edition}')")
            # Bedrock relays in-game chat via the behavior pack's script events,
            # so chat_relay there depends on edition.bedrock_script_events. Java
            # parses chat from its log and has no such dependency.
            if (s.edition == EDITION_BEDROCK and s.chat_relay
                    and not s.bedrock_script_events):
                problems.append(
                    f"{slabel}: chat_relay needs edition.bedrock_script_events = "
                    "true on Bedrock (chat is relayed through the behavior pack's "
                    "script events). Enable script events, or turn chat_relay off.")
            # Two Java servers cannot share one RCON endpoint. It is not
            # merely ambiguous: is_online() is a bare TCP connect to this
            # host:port, so whichever server actually holds the port answers
            # for BOTH -- a stopped server reports itself online as soon as the
            # other one starts. send_command() goes to the same address, so
            # /seed, /list, /stats and the backup's save-off/save-all for one
            # server are executed against the other; a backup can then zip an
            # unfrozen world while flushing somebody else's.
            #
            # Checked regardless of rcon.password: the liveness connect does
            # not authenticate, so the conflation happens even where RCON is
            # otherwise unused.
            if s.edition == EDITION_JAVA:
                endpoint = (s.rcon_host, s.rcon_port)
                if endpoint in seen_rcon:
                    problems.append(
                        f"{slabel}: RCON endpoint {s.rcon_host}:{s.rcon_port} "
                        f"is already used by '{seen_rcon[endpoint]}' — two Java "
                        "servers cannot share one. Each would report the "
                        "other's liveness, and RCON commands for one would run "
                        "on the other. Set edition.rcon.port per server to "
                        "match the rcon.port in that server's "
                        "server.properties.")
                else:
                    seen_rcon[endpoint] = s.name
            # Unchecked, a bad hour (24, -1) raised inside the scheduler
            # thread and killed it without a word: no scheduled backups, no
            # alert. An unknown schedule silently ran daily.
            if not 0 <= s.backup_hour <= 23:
                problems.append(f"{slabel}: backup.hour must be 0-23 "
                                f"(got {s.backup_hour})")
            if s.backup_schedule not in _SCHEDULES:
                problems.append(f"{slabel}: backup.schedule must be one of "
                                f"{list(_SCHEDULES)} (got '{s.backup_schedule}')")
            if s.incremental_interval_minutes < 1:
                problems.append(f"{slabel}: backup.incremental.interval_minutes "
                                "must be 1 or more (got "
                                f"{s.incremental_interval_minutes})")
            if s.restore_warning_seconds < 0:
                problems.append(f"{slabel}: backup.restore_warning_seconds must "
                                "be 0 (no warning) or more (got "
                                f"{s.restore_warning_seconds})")
            if s.edition == EDITION_JAVA and not 1 <= s.rcon_port <= 65535:
                problems.append(f"{slabel}: edition.rcon.port must be 1-65535 "
                                f"(got {s.rcon_port})")
            if s.keep_full < 0:
                problems.append(f"{slabel}: backup.keep_full must be 0 (keep "
                                f"everything) or more (got {s.keep_full})")
            if not s.name:
                problems.append(f"{slabel}: could not determine a server name; "
                                "set \"name\"")
            elif _slug(s.name) != s.name:
                # The name is used verbatim as the data-dir key, the chat->server
                # binding, and the /use & /chats authorize argument, so it must be
                # filesystem- and command-token-safe: letters, digits, '.', '_',
                # '-' only, no spaces.
                problems.append(
                    f"{slabel}: server name '{s.name}' isn't allowed — use only "
                    f"letters, digits, '.', '_' and '-' with no spaces (replace "
                    f"each space with '-' or '_'). Try \"{_slug(s.name)}\".")
            else:
                key = s.key
                if key in seen_keys:
                    problems.append(
                        f"server name '{s.name}' collides with '{seen_keys[key]}'; "
                        f"give one a unique \"name\"")
                else:
                    seen_keys[key] = s.name
    # The mux session is where the bot TYPES: console commands, `stop`,
    # Ctrl-C, the start command line. So it has to be unambiguous.
    servers = list(app.all_servers())
    seen_mux: dict = {}
    for s in servers:
        if s.edition == EDITION_BEDROCK and not s.mux_session and len(servers) > 1:
            problems.append(
                f"server '{s.name}': mux.session must be set when more than "
                "one server is configured -- left blank, the bot has to guess "
                "which tmux/screen session to type this server's commands into")
        if s.mux_session:
            if s.mux_session in seen_mux:
                problems.append(
                    f"server '{s.name}': mux.session '{s.mux_session}' is "
                    f"already used by '{seen_mux[s.mux_session]}' -- each "
                    "server needs its own window (\"<session>:<window>\")")
            else:
                seen_mux[s.mux_session] = s.name
    return problems


def _write_doc(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc, indent=2) + "\n")
    try:
        os.chmod(path, 0o600)  # holds bot tokens and the RCON password
    except OSError:
        pass


def _warn_if_exposed(path: Path) -> None:
    """Say so if other users on this machine can read the config: it holds
    the chat tokens and RCON passwords. (POSIX only; the file isn't changed.)"""
    if os.name != "posix":
        return
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if mode & 0o077:
        print(f"Warning: {path} is readable by other users on this machine "
              f"and holds tokens/passwords. Run: chmod 600 {path}",
              file=sys.stderr)


# ---------------------------------------------------------------------------
# Interactive first-run setup (emits diamondsign.json)
# ---------------------------------------------------------------------------
def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:
        return False


def _prompt(question: str, default: str = "", validate=None) -> str:
    while True:
        suffix = f" [{default}]" if default else ""
        ans = input(f"  {question}{suffix}: ").strip() or default
        if not ans:
            print("    (required)")
            continue
        if validate:
            err = validate(ans)
            if err:
                print(f"    {err}")
                continue
        return ans


def _wizard_doc() -> dict:
    """Prompt for a single bot + single server and return a config doc."""
    print("\nDiamond Sign setup")
    print("No config found. Answer the prompts to get started")
    print(f"(saved to {_CONFIG_PATH}; press Ctrl-C to abort).\n")

    edition = _prompt(
        f"Server edition ({'/'.join(_EDITIONS)})", default=EDITION_JAVA,
        validate=lambda v: None if v.lower() in _EDITIONS
        else f"choose one of: {', '.join(_EDITIONS)}").lower()
    mc = _prompt("Minecraft server directory",
                 validate=lambda v: None if Path(os.path.expanduser(v)).is_dir()
                 else "no such directory; check the path and try again")

    def _vplat(v):
        bad = [p.strip().lower() for p in v.split(",")
               if p.strip() and p.strip().lower() not in _KNOWN_PLATFORMS]
        return (f"unknown: {bad}; allowed: {', '.join(_KNOWN_PLATFORMS)}"
                if bad else None)
    raw = _prompt(f"Chat platforms ({', '.join(_KNOWN_PLATFORMS)}; comma-separated)",
                  default="telegram", validate=_vplat)
    platforms = [p.strip().lower() for p in raw.split(",") if p.strip()]

    bot = {"name": "default", "platforms": platforms,
           "servers": [{"edition": {"type": edition}, "minecraft_dir": mc}]}
    if "telegram" in platforms:
        bot["telegram"] = {"bot_token":
                           _prompt("Telegram bot token (from @BotFather)")}
    if "slack" in platforms:
        bot["slack"] = {"bot_token": _prompt("Slack bot token (xoxb-...)"),
                        "app_token": _prompt("Slack app token (xapp-...)")}
    return {"version": 1, "bots": [bot]}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def load_config() -> AppConfig:
    """Load and validate the Diamond Sign config.

    Order of precedence: an existing ``diamondsign.json``; else a first-run
    wizard (interactive) or an emitted example + ``ConfigError``
    (non-interactive). All problems are collected and raised together as one
    ``ConfigError``.
    """
    if _CONFIG_PATH.exists():
        try:
            doc = json.loads(_CONFIG_PATH.read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise ConfigError(f"Could not read {_CONFIG_PATH}: {e}")
        try:
            if not isinstance(doc, dict):
                raise ValueError("the top level must be a JSON object")
            app = _app_from_dict(doc)
        except (ValueError, TypeError, AttributeError) as e:
            # A value of the wrong type (a string where an object or a number
            # belongs): say so, rather than dying with a traceback.
            raise ConfigError(f"{_CONFIG_PATH} has a setting of the wrong "
                              f"type: {e}")
        _warn_if_exposed(_CONFIG_PATH)
    elif _interactive():
        try:
            doc = _wizard_doc()
        except (EOFError, KeyboardInterrupt):
            raise ConfigError("Setup cancelled.")
        app = _app_from_dict(doc)
        try:
            _write_doc(_CONFIG_PATH, doc)
            print(f"\nSaved {_CONFIG_PATH.name}. Starting Diamond Sign...\n")
        except OSError:
            pass
    else:
        try:
            _write_doc(_EXAMPLE_PATH, _EXAMPLE_DOC)
        except OSError:
            pass
        raise ConfigError(
            f"No config found. A template was written to {_EXAMPLE_PATH.name}; "
            f"fill it in and save it as {_CONFIG_PATH.name}.")

    problems = validate_config(app)
    if problems:
        raise ConfigError("Diamond Sign cannot start - fix the following in "
                          f"{_CONFIG_PATH}:\n"
                          + "\n".join(f"  - {p}" for p in problems))
    # Non-fatal: a Java server without an RCON password still gets log-driven
    # notifications, but /online, /backup save-flush, and /allowlist need RCON.
    for s in app.all_servers():
        if s.edition == EDITION_JAVA and not s.rcon_password:
            print(f"Warning: server '{s.name}' has no rcon.password — "
                  "commands and backups that need RCON will be unavailable.",
                  file=sys.stderr)
        # World restore (/restore) needs BOTH a mux session and a start command
        # to restart the server; one without the other can't restart it. (Bedrock
        # synthesizes a start_cmd and may auto-detect the session, so this only
        # meaningfully applies to Java, where both are operator-provided.)
        if s.edition == EDITION_JAVA and bool(s.mux_session) != bool(s.mux_start_cmd):
            missing = "mux.start_cmd" if s.mux_session else "mux.session"
            print(f"Warning: server '{s.name}' sets one of mux.session/"
                  f"mux.start_cmd but not the other ({missing} is empty) — "
                  "/restore can't restart this server until both are set.",
                  file=sys.stderr)
    return app


_EXAMPLE_DOC = {
    "version": 1,
    "bots": [
        {
            "name": "default",
            "platforms": ["telegram"],
            "telegram": {"bot_token": "123456:your-telegram-bot-token"},
            "servers": [
                {
                    "name": "survival",
                    "edition": {"type": "java",
                                "rcon": {"password": "your_rcon_password",
                                         "port": 25575}},
                    "minecraft_dir": "/path/to/your/server",
                    "chat_relay": True,   # relay in-game chat to the chat platform(s)
                    "backup": {"dir": "~/minecraft_backup", "schedule": "daily",
                               "hour": 4,
                               "copy_cmd": "",  # e.g. "rsync -az {file} user@nas:/backups/"
                               "incremental": {"enabled": True,
                                               "interval_minutes": 15}},
                }
                # A Bedrock server instead would look like:
                # {
                #     "name": "bedrock-smp",
                #     "edition": {"type": "bedrock",
                #                 "bedrock_script_events": True,
                #                 "console_log": None},   # None -> <dir>/console.log
                #     "minecraft_dir": "/path/to/bedrock",
                #     "mux": {"session": "", "start_cmd": ""},
                #     "chat_relay": True,   # Bedrock needs bedrock_script_events too
                #     "backup": {"dir": "~/bedrock_backup"},
                # }
            ],
        }
    ],
}


# ---------------------------------------------------------------------------
# World-layout helpers (shared by bot.py and the backends)
# ---------------------------------------------------------------------------
def read_server_properties(minecraft_dir: Path) -> dict:
    """Parse ``<minecraft_dir>/server.properties`` into a dict.

    Java .properties files escape special characters with backslashes
    (e.g. ``\\!`` ``\\:`` ``\\=`` ``\\\\``). Values are unescaped so they
    compare cleanly against equivalents from config. Returns an empty dict if the
    file is missing or unreadable. (Bedrock also ships a server.properties with
    a ``level-name`` key, so this is edition-agnostic.)
    """
    props_path = Path(minecraft_dir) / "server.properties"
    props: dict = {}
    try:
        with open(props_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    value = value.strip().replace("\\!", "!").replace("\\:", ":") \
                                 .replace("\\=", "=").replace("\\\\", "\\")
                    props[key.strip()] = value
    except FileNotFoundError:
        pass
    except Exception:
        # Caller's logger isn't available here; swallow and return what we have.
        pass
    return props


def get_level_name(minecraft_dir: Path) -> str:
    """Return the world directory name from ``server.properties`` ``level-name``.

    Falls back to ``world`` (the vanilla default) if the file is missing or the
    key isn't set.
    """
    return read_server_properties(minecraft_dir).get("level-name", "world")


def backup_exclude_names(server: ServerConfig) -> set:
    """Basenames to exclude from backups (and the change manifest) in addition
    to the chain marker, for one server: bot infrastructure that lives in the
    server directory but isn't server data — the Bedrock ``console.log`` the bot
    tails. Shared by ``bot.py`` and ``restore.py`` so both keep the backup zips
    and the manifest in sync.
    """
    if server.console_log is not None:
        return {server.console_log.name}
    return {"console.log"} if server.edition == EDITION_BEDROCK else set()
