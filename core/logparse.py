"""Parse Minecraft server log/console lines into ``(event_type, payload)`` tuples.

``parse_line(line, server)`` dispatches to the Java or Bedrock parser by the
server's edition. Join/leave/uuid parsing has the side effect of registering
players (via ``core.state.register_player``) and updating the server's online
set; death/achievement/chat return payloads for the notification layer to
deliver. The death phrase table and ``categorize_death`` are also used by the
``/death_summary`` command and the log-history scanners.
"""

import json
import re
from datetime import datetime

from core.state import register_player
from utils.config import EDITION_BEDROCK

# Paper 26.3+ prefixes server-broadcast lines (join/leave/advancement/death)
# with "System chat: "; older versions and vanilla print the bare message:
#
#   26.2  [01:47:20] [Server thread/INFO]: Steve joined the game
#   26.3  [09:59:45] [Server thread/INFO]: System chat: Steve joined the game
#
# Optional, so both shapes parse. Player chat and the UUID line are unchanged.
_SYS = r'(?:System chat: )?'
# The first login after a username change is worded differently:
#   Steve2 (formerly known as Steve) joined the game
RE_JOIN = re.compile(r'^\[[\d:]+\] \[Server thread/INFO\]: ' + _SYS
                     + r'(\w+)(?: \(formerly known as ([^)]*)\))? joined the game')
RE_LEAVE = re.compile(r'^\[[\d:]+\] \[Server thread/INFO\]: ' + _SYS + r'(\w+) left the game')
RE_UUID = re.compile(r'^\[[\d:]+\] \[User Authenticator #\d+/INFO\]: UUID of player (\w+) is ([0-9a-f-]+)')
RE_ACHIEVEMENT = re.compile(
    r'^\[([\d:]+)\] \[Server thread/INFO\]: ' + _SYS + r'(\w+) has '
    r'(made the advancement|reached the goal|completed the challenge) '
    r'\[(.+?)\]'
)
ACH_TYPE_MAP = {
    "made the advancement": "advancement",
    "reached the goal": "goal",
    "completed the challenge": "challenge",
}
ACH_VERB_MAP = {v: k for k, v in ACH_TYPE_MAP.items()}

RE_SERVER_MSG = re.compile(r'^\[([\d:]+)\] \[Server thread/INFO\]: ' + _SYS + r'(\w+) (.+)$')
# Player chat, e.g. "[12:34:56] [Server thread/INFO]: <Steve> hello" (or a
# Paper-style "[Async Chat Thread - #0/INFO]:"). The <> brackets distinguish it
# from join/leave/death lines (which start with a bare \w name).
# --- server version, read off the startup banner ----------------------------
# Bootstrap only. /update_server is the AUTHORITATIVE record of what is installed --
# it knows exactly what it just wrote -- so these exist purely so a server
# that predates the feature still has something to compare against before
# /update_server has ever run once. Both lines were taken verbatim from this repo's
# own captured logs (logs/log_*.txt), not guessed:
#
#   [16:37:28] [Server thread/INFO]: This server is running Paper version
#       1.21.11-117-main@79c77f5 (2026-02-20T...) (Implementing API version ...)
#   [10:12:45] [Server thread/INFO]: Starting minecraft server version 1.21.6
#
# Order matters: Paper prints BOTH lines, its own after the vanilla one, so the
# Paper match must win. The vanilla line alone cannot identify the flavour —
# Fabric and Paper both print it.
#
# Both are ANCHORED to the start of what the server said (after the optional
# log prefix), and matched with .match(): searched anywhere in the line, a
# player could type either banner into chat -- or name an item after one, which
# a death message then prints -- and have it recorded as the installed version.
_JAVA_LOG_PREFIX = r'(?:\[[^\]]*\](?: \[[^\]]*\])?: )?(?:System chat: )?'
RE_PAPER_VERSION = re.compile(
    r'^' + _JAVA_LOG_PREFIX
    + r'This server is running (\w+) version ([\d.]+)-(\d+)-\S+')
RE_VANILLA_VERSION = re.compile(
    r'^' + _JAVA_LOG_PREFIX + r'Starting minecraft server version (\S+)')


# --- what the SERVER said on a line (as opposed to a player) -----------------
# Confirmation waiters ("Saved the game", "Quit correctly"), the server-start
# markers and the version banner are all found by looking for a phrase in the
# log. The log also carries text players choose: chat, /me, /say, and on
# Bedrock the behavior pack's chat marker. server_statement() returns the
# server's own message on a line, or None for a line a player wrote, so those
# phrases are only ever looked for in the former.
_RE_JAVA_PREFIX = re.compile(r'^\[[^\]]*\](?: \[[^\]]*\])?: ')
# "System chat: " (Paper 26.3+), "[Not Secure] ", then a command-feedback
# wrapper such as "[Rcon: Saved the game]" -- but not "[Steve] hi" (/say).
_RE_JAVA_WRAP = re.compile(
    r'^(?:System chat: )?(?:\[Not Secure\] )?(?:\[[^\]:<>]+: )?')
_RE_BEDROCK_PREFIX = re.compile(r'^\[[^\]]*\]\s*')


def server_statement(line: str, bedrock: bool) -> str | None:
    """The server's own message on ``line``, or None if a player wrote it (or
    the line has no recognisable shape).

    Java: the text after the log prefix and any command-feedback wrapper.
    Chat (``<Steve> ...``), ``/me`` (``* Steve ...``) and ``/say``
    (``[Steve] ...``) begin with the player's marker, so a caller matching a
    phrase at the START of the result can't be fooled by them -- nor by an
    item name inside a death message, which is never at the start.

    Bedrock: everything after the ``[ts LEVEL]`` prefix. BDS prints no player
    text itself; the only player-chosen text is in the behavior pack's
    ``DIAMONDSIGN {json}`` marker lines, which return None.
    """
    line = line.strip()
    if bedrock:
        if _BEDROCK_MARKER in line:
            return None
        body = _RE_BEDROCK_PREFIX.sub("", line)
        # "Player connected: <gamertag>, ..." and its siblings carry a name
        # the player chose; nothing waited for is on such a line.
        return None if body.startswith("Player ") else body
    m = _RE_JAVA_PREFIX.match(line)
    if not m:
        return None
    body = line[m.end():]
    return body[_RE_JAVA_WRAP.match(body).end():]


def statement_has(line: str, phrase: str, bedrock: bool) -> bool:
    """Whether the server itself said ``phrase`` on ``line``: at the start of
    its message on Java, anywhere in it on Bedrock (whose own lines carry no
    player text, and whose confirmations aren't all at the start)."""
    body = server_statement(line, bedrock)
    if body is None:
        return False
    return phrase in body if bedrock else body.startswith(phrase)


# The `version` console command, which BOTH Java flavours answer -- and in
# completely different shapes, which is what makes it a reliable way to tell
# them apart:
#
#   Paper    This server is running Paper version 26.2-121-main@a2a42c5 (...)
#            You are 2 version(s) behind
#            Previous version: 26.2-117-27af5dd (MC: 26.2)      <- NOT ours
#
#   Vanilla  Server version info:
#            id = 26.2
#            name = 26.2
#            stable = yes
#
# The vanilla block is only read when its header is present, so a stray
# "id = ..." elsewhere in a log can never be taken for a version.
_VANILLA_VERSION_HEADER = "Server version info:"
RE_VANILLA_VERSION_ID = re.compile(r'\bid\s*=\s*(\S+)\s*$')
RE_VANILLA_VERSION_STABLE = re.compile(r'\bstable\s*=\s*(\S+)\s*$')


def parse_version_command(text: str) -> dict | None:
    """Parse the output of the `version` command, either Java flavour.

    Paper's banner wins when present: it carries the build number, which the
    vanilla block has no equivalent of. Only if no banner appears is the
    structured vanilla block read, so a Paper server is never mislabelled.
    """
    best = None
    # RCON replies can carry colour codes and indentation ahead of the text.
    text = re.sub("\u00a7.", "", text)
    for line in text.splitlines():
        parsed = parse_version_line(line.strip())
        if parsed:
            best = parsed
            if parsed.get("build") is not None:
                return best
    if best:
        return best
    if _VANILLA_VERSION_HEADER not in text:
        return None
    version = stable = None
    for line in text.splitlines():
        m = RE_VANILLA_VERSION_ID.search(line)
        if m and version is None:
            version = m.group(1)
        m = RE_VANILLA_VERSION_STABLE.search(line)
        if m and stable is None:
            stable = m.group(1).lower() == "yes"
    if not version:
        return None
    return {"source": "vanilla", "software": "Vanilla",
            "mc_version": version, "build": None, "stable": stable}


# BDS prints its version in the first few lines of every run:
#   [2026-09-15 12:37:33:754 INFO] Version: 1.26.45.1
# Anchored on the whole line so a chat message mentioning a version cannot be
# mistaken for the banner. BDS has no `version` console command to ask instead
# (it answers "Unknown command"), so the log is the only source.
RE_BEDROCK_VERSION = re.compile(
    r'^\[[^\]]*INFO\]\s*Version:\s*([\d.]+)\s*$')


def parse_bedrock_version_line(line: str) -> dict | None:
    """Extract the BDS version from one console line, or None."""
    m = RE_BEDROCK_VERSION.match(line.strip())
    if not m:
        return None
    return {"source": "bedrock", "software": "Bedrock Dedicated Server",
            "mc_version": m.group(1), "build": None}


def parse_version_line(line: str) -> dict | None:
    """Extract a server version from one Java startup line, or None.

    Returns ``{"source", "mc_version", "build", "software"}``. ``build`` is
    the Paper build number, or None for vanilla-style lines.
    """
    m = RE_PAPER_VERSION.match(line)
    if m:
        software, mc_version, build = m.group(1), m.group(2), m.group(3)
        return {"source": "paper" if software.lower() == "paper" else "vanilla",
                "software": software, "mc_version": mc_version,
                "build": int(build)}
    m = RE_VANILLA_VERSION.match(line)
    if m:
        return {"source": "vanilla", "software": "Vanilla",
                "mc_version": m.group(1), "build": None}
    return None


RE_CHAT = re.compile(r'^\[[\d:]+\] \[[^\]]*/INFO\]: <([^>]+)> (.+)$')
DEATH_PHRASES = (
    "was slain by", "was shot by", "was killed",
    "was blown up by", "was squashed by", "was fireballed by",
    "was pummeled by", "was stung by", "was impaled",
    "was skewered by", "was struck by lightning",
    "was burnt to", "was frozen to death", "was pricked to death",
    "was poked to death", "was doomed to fall",
    "was roasted in dragon", "was obliterated by",
    "was squished",
    "drowned", "suffocated", "starved to death",
    "burned to death",
    "fell from", "fell off", "fell out of", "fell into", "fell while",
    "hit the ground too hard",
    "tried to swim in lava",
    "walked into",
    "froze to death", "withered away",
    "experienced kinetic energy",
    "went up in flames", "went off with a bang",
    "died", "didn't want to live",
    "discovered the floor was lava",
    "blew up",
    "left the confines of this world",
)


DEATH_CATEGORIES = [
    ("Combat (was slain by)", ["was slain by"]),
    ("Shot by", ["was shot by"]),
    ("Blown up", ["was blown up by"]),
    ("Falls", ["fell from", "fell off", "fell out of", "fell into",
               "fell while", "hit the ground too hard"]),
    ("Lava", ["tried to swim in lava"]),
    ("Fire", ["burned to death", "was burnt to", "went up in flames",
              "walked into fire"]),
    ("Drowning", ["drowned"]),
    ("Withered away", ["withered away"]),
    ("Impaled", ["was impaled"]),
    ("Frozen", ["froze to death", "was frozen to death"]),
    ("Lightning", ["was struck by lightning"]),
    ("Kinetic energy", ["experienced kinetic energy"]),
    ("Suffocation", ["suffocated"]),
    ("Starvation", ["starved to death"]),
    ("Cactus", ["walked into a cactus", "was pricked to death",
                "was poked to death"]),
    ("Dragon", ["was doomed to fall", "was roasted in dragon"]),
    ("Sonic shriek", ["was obliterated by"]),
    ("Explosions", ["blew up", "went off with a bang"]),
    ("Void", ["left the confines of this world"]),
    ("Magic", ["was killed by magic", "was killed by even more magic"]),
]


def categorize_death(message: str) -> str:
    for category, phrases in DEATH_CATEGORIES:
        if any(message.startswith(p) for p in phrases):
            return category
    return "Other"


# Death phrases that name the killer: "was slain by Iron Golem", "was shot by
# Skeleton using [Bow]", "was killed by Witch using magic".
_KILLER_PHRASES = (
    "was slain by ", "was shot by ", "was blown up by ", "was fireballed by ",
    "was pummeled by ", "was stung to death by ", "was impaled by ",
    "was killed by ",
)


def death_cause(message: str) -> str:
    """What killed the player, for /death_summary: the killer when the message
    names one ("Iron Golem"), else the ``categorize_death`` label ("Lava")."""
    category = categorize_death(message)
    if category == "Magic":  # "was killed by magic" names no killer
        return category
    for phrase in _KILLER_PHRASES:
        if message.startswith(phrase):
            killer = message[len(phrase):].split(" using ", 1)[0].strip()
            if killer:
                return killer
    return category


# The name->uuid pending map lives on the Server (server.pending_uuids).


def _parse_line_java(line: str, server) -> tuple:
    """Return (event_type, payload) or (None, None).

    For join/leave, payload is the player name string.
    For achievement, payload is a dict with player, achievement, type, time.
    """
    line = line.strip()

    m = RE_UUID.match(line)
    if m:
        name, uuid = m.group(1), m.group(2)
        server.pending_uuids[name] = uuid
        register_player(server, uuid, name)
        return None, None

    m = RE_JOIN.match(line)
    if m:
        name, former = m.group(1), m.group(2)
        if former:
            server.pending_renames[name] = former
        uuid = server.pending_uuids.pop(name, None)
        if uuid:
            register_player(server, uuid, name)
        server.player_join(name)
        return "join", name

    m = RE_LEAVE.match(line)
    if m:
        name = m.group(1)
        server.player_leave(name)
        return "leave", name

    m = RE_ACHIEVEMENT.match(line)
    if m:
        time_str, name, ach_type_full, achievement = m.groups()
        return "achievement", {
            "player": name,
            "achievement": achievement,
            "type": ACH_TYPE_MAP[ach_type_full],
            "time": time_str,
        }

    m = RE_SERVER_MSG.match(line)
    if m:
        time_str, name, msg = m.groups()
        if any(msg.startswith(p) for p in DEATH_PHRASES):
            return "death", {
                "player": name,
                "message": msg,
                "time": time_str,
            }

    if server.config.chat_relay:
        m = RE_CHAT.match(line)
        if m:
            return "chat", {"player": m.group(1), "message": m.group(2)}

    return None, None


# Bedrock Dedicated Server console lines (terser than Java's log). Names may
# contain spaces, so capture up to the ", xuid:" delimiter. BDS's own console
# reports only join/leave; death and chat come from the bedrock_pack behavior
# pack as `DIAMONDSIGN {json}` marker lines (see below).
RE_BEDROCK_CONNECT = re.compile(r'Player connected:\s*(.+?),\s*xuid:\s*(\d+)')
RE_BEDROCK_DISCONNECT = re.compile(r'Player disconnected:\s*(.+?),\s*xuid:\s*(\d+)')

# Behavior-pack event marker, e.g.
#   [<ts> WARN] [Scripting] DIAMONDSIGN {"t":"death","player":"X","cause":"lava"}
_BEDROCK_MARKER = "DIAMONDSIGN "

# Bedrock damage cause -> death phrase, worded to mirror Java so the same
# categorize_death / DEATH_CATEGORIES logic works for /death_summary. "{by}"
# is filled with the prettified killer entity when present.
_BEDROCK_DEATH_PHRASES = {
    "lava": "tried to swim in lava",
    "fire": "went up in flames",
    "fire_tick": "burned to death",
    "fall": "fell from a high place",
    "drowning": "drowned",
    "suffocation": "suffocated in a wall",
    "starve": "starved to death",
    "freezing": "froze to death",
    "lightning": "was struck by lightning",
    "void": "fell out of the world",
    "contact": "was pricked to death",
    "magma": "discovered the floor was lava",
    "wither": "withered away",
    "anvil": "was squashed by a falling anvil",
    "falling_block": "was squashed by a falling block",
    "magic": "was killed by magic",
    "sonic_boom": "was obliterated by a sonically-charged shriek",
    "block_explosion": "blew up",
    "entity_explosion": "blew up",
    "entity_attack": "was slain",
    "projectile": "was shot",
    "thorns": "was killed trying to hurt",
    "self_destruct": "blew up",
}


def _pretty_entity(type_id: str) -> str:
    """'minecraft:zombie' -> 'Zombie'."""
    return type_id.split(":")[-1].replace("_", " ").title()


def _bedrock_death_message(cause: str, by) -> str:
    """Build a Java-style death message from a Bedrock damage cause + killer."""
    phrase = _BEDROCK_DEATH_PHRASES.get((cause or "").lower())
    killer = _pretty_entity(by) if by else None
    if phrase is None:
        return f"was killed by {killer}" if killer else "died"
    # Causes that read naturally with a "by <killer>" suffix.
    if cause.lower() in ("entity_attack", "projectile", "thorns") and killer:
        verb = {"entity_attack": "was slain by", "projectile": "was shot by",
                "thorns": "was killed trying to hurt"}[cause.lower()]
        return f"{verb} {killer}"
    return phrase


def _parse_line_bedrock(line: str, server) -> tuple:
    """Return (event_type, payload) or (None, None) for a Bedrock console line.

    Join/leave come from BDS itself; death/chat come from the bedrock_pack
    behavior pack's DIAMONDSIGN marker lines (gated by config). The player's xuid
    is the registry key (Bedrock has no per-player UUID file).
    """
    line = line.strip()
    # Behavior-pack marker lines FIRST, and nothing else is read out of them:
    # their chat text is whatever a player typed, and "Player connected: X,
    # xuid: 1" typed into chat used to be taken for a real connect line --
    # renaming registry entries and announcing a join that never happened.
    idx = line.find(_BEDROCK_MARKER)
    if idx != -1:
        try:
            ev = json.loads(line[idx + len(_BEDROCK_MARKER):])
        except (ValueError, TypeError):
            return None, None
        if not isinstance(ev, dict):
            return None, None
        t = ev.get("t")
        if t == "death" and server.config.bedrock_script_events:
            return "death", {
                "player": str(ev.get("player", "?")),
                "message": _bedrock_death_message(ev.get("cause"), ev.get("by")),
                "time": datetime.now().strftime("%H:%M:%S"),
            }
        if t == "chat" and server.config.chat_relay:
            return "chat", {"player": str(ev.get("player", "?")),
                            "message": str(ev.get("msg", ""))}
        return None, None

    m = RE_BEDROCK_CONNECT.search(line)
    if m:
        name, xuid = m.group(1).strip(), m.group(2).strip()
        if xuid:
            # BDS doesn't mention a changed gamertag; the registry knows the
            # name this account last used.
            former = server.names.get(xuid)
            if former and former != name:
                server.pending_renames[name] = former
            register_player(server, xuid, name)
        server.player_join(name)
        return "join", name
    m = RE_BEDROCK_DISCONNECT.search(line)
    if m:
        name, xuid = m.group(1).strip(), m.group(2).strip()
        # The disconnect line carries the xuid too, so register it even if we
        # never saw this player's connect line (e.g. they were already online
        # when the bot started). Otherwise their identity would go unrecorded.
        if xuid:
            register_player(server, xuid, name)
        server.player_leave(name)
        return "leave", name
    return None, None


def parse_line(line: str, server) -> tuple:
    """Dispatch line parsing to the edition-specific parser."""
    if server.config.edition == EDITION_BEDROCK:
        return _parse_line_bedrock(line, server)
    return _parse_line_java(line, server)
