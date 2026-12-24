"""Per-server player state storage: the name registry, achievements, and deaths.

These are free functions operating on a given ``Server`` (for the name registry)
or on a ``(dict, path)`` pair (achievements / deaths), each guarded by its own
lock. Depends only on the stdlib, the shared logger and the file helpers in
``utils.backup_utils``.
"""

import json
import logging
import threading
from pathlib import Path

from utils.backup_utils import atomic_write_json, quarantine_corrupt

logger = logging.getLogger("diamondsign")


# ---------------------------------------------------------------------------
# Player name registry
# ---------------------------------------------------------------------------
# The {player_id: name} registry is owned by the backend (Java: player_names.json
# keyed by UUID; Bedrock: projected from bedrock_players.json keyed by xuid) and
# mirrored in ``server.names``; these helpers operate on a given Server.
_names_lock = threading.Lock()


def refresh_player_names(server) -> None:
    # Read the file FIRST, then bring the live dict in line with it. Clearing
    # it before the read left it empty for the length of a file read + parse,
    # and a join, leave or death parsed in that window found no player id and
    # went unrecorded.
    fresh = server.backend.load_names()
    with _names_lock:
        names = server.names
        for gone in [k for k in list(names) if k not in fresh]:
            names.pop(gone, None)
        names.update(fresh)


def register_player(server, uuid: str, name: str) -> None:
    names = server.names
    old = names.get(uuid)
    names[uuid] = name
    changed = server.backend.register_name(uuid, name)
    if old and old != name:
        server.log.info("Player registry: %s renamed %s -> %s", uuid, old, name)
    elif changed and not old:
        server.log.info("Player registry: registered %s (%s)", name, uuid)


def uuid_by_name(player_name: str, names: dict) -> str | None:
    # A snapshot: the log watcher, command handlers and a refresh all touch
    # this dict from different threads.
    for uuid, name in list(names.items()):
        if name == player_name:
            return uuid
    return None


# ---------------------------------------------------------------------------
# Achievements storage
# ---------------------------------------------------------------------------
_achievements_lock = threading.Lock()


def _load_records(path: Path) -> dict:
    if path.exists():
        try:
            with open(path) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
            raise ValueError("not a JSON object")
        except ValueError:
            moved = quarantine_corrupt(path)
            logger.exception("Failed to load %s (set aside as %s)", path,
                             moved.name if moved else "nothing: move failed")
        except Exception:
            logger.exception("Failed to load %s", path)
    return {}


def load_achievements(path: Path) -> dict:
    return _load_records(path)


def _save_achievements(achievements: dict, path: Path) -> None:
    atomic_write_json(path, achievements, indent=2)


def save_achievements(achievements: dict, path: Path) -> None:
    """Write the achievements now (after a batch of ``save=False`` records)."""
    with _achievements_lock:
        _save_achievements(achievements, path)


def record_achievement(uuid: str, achievement: str, ach_type: str,
                       timestamp: str, achievements: dict, path: Path,
                       save: bool = True) -> bool:
    """``save=False`` records in memory only: a log scan finds thousands, and
    rewriting the whole file for each one made the scan quadratic. The caller
    then writes once with ``save_achievements``."""
    with _achievements_lock:
        entries = achievements.setdefault(uuid, [])
        for e in entries:
            if e["achievement"] == achievement and e["timestamp"] == timestamp:
                return False
        entries.append({
            "achievement": achievement,
            "type": ach_type,
            "timestamp": timestamp,
        })
        if save:
            _save_achievements(achievements, path)
    return True


# ---------------------------------------------------------------------------
# Deaths storage
# ---------------------------------------------------------------------------
_deaths_lock = threading.Lock()


def load_deaths(path: Path) -> dict:
    return _load_records(path)


def _save_deaths(deaths: dict, path: Path) -> None:
    atomic_write_json(path, deaths, indent=2)


def save_deaths(deaths: dict, path: Path) -> None:
    """Write the deaths now (after a batch of ``save=False`` records)."""
    with _deaths_lock:
        _save_deaths(deaths, path)


def record_death(uuid: str, message: str, timestamp: str,
                 deaths: dict, path: Path, save: bool = True) -> bool:
    """``save=False``: see ``record_achievement``."""
    with _deaths_lock:
        entries = deaths.setdefault(uuid, [])
        for e in entries:
            if e["message"] == message and e["timestamp"] == timestamp:
                return False
        entries.append({"message": message, "timestamp": timestamp})
        if save:
            _save_deaths(deaths, path)
    return True
