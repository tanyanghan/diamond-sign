"""Headless backup-restore core, shared by the bot (``/restore``) and the
standalone ``restore.py`` CLI.

Backups are organised into **chains**: one full backup + zero or more incremental
backups that build on it. Restoring to a point in time means: extract the chain's
full backup, then apply each incremental in order up to the selected point
(overwriting changed files, removing files listed in ``_deletions.json``).

This module is deliberately free of UI and environment access — no curses, no
``input()``, no ``os.environ``. Callers pass in the target/backup directories,
the per-server exclude set, the offsite copy command, and the manifest/marker
paths. ``restore.py`` wraps this with a curses selector + prompts; the bot wraps
it with a chat list/select/confirm flow and its own stop/restart orchestration.

Chain discovery is self-contained: it parses full/incremental filenames and reads
``_meta.json`` from inside each incremental zip (chain_id + base_full) — it does
not depend on ``backup_manifest.json`` or the chain marker.
"""

import json
import logging
import os
import shutil
import stat
import time
import zipfile
from datetime import datetime
from pathlib import Path

from .backup_utils import (
    walk_tree, zip_level,
    CHAIN_MARKER_NAME, META_FILES, RE_FULL, RE_INCR,
    atomic_write_json, backup_tmp_path, build_file_manifest, finalize_backup_zip,
    is_full_name,
    new_chain_id, run_copy_command, validate_backup_zip,
)

logger = logging.getLogger("diamondsign")


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def parse_timestamp(ts: str) -> str:
    """Format '20260401_040000' as '2026-04-01 04:00:00'."""
    return f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[9:11]}:{ts[11:13]}:{ts[13:15]}"


def format_size(size_bytes: int) -> str:
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.1f} GB"
    if size_bytes >= 1024 ** 2:
        return f"{size_bytes / (1024 ** 2):.1f} MB"
    return f"{size_bytes / 1024:.1f} KB"


def _apply_zip_mode(info: zipfile.ZipInfo, path: Path) -> None:
    """Reapply the Unix mode stored in a zip entry to the extracted file.

    Python's zipfile records the source file's mode in external_attr on write
    but does NOT restore it on extract, so executables (e.g. the Bedrock
    ``bedrock_server`` binary) come out non-executable. Reapply it here.
    """
    mode = info.external_attr >> 16
    if mode:
        try:
            os.chmod(path, stat.S_IMODE(mode))
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Chain discovery
# ---------------------------------------------------------------------------
def scan_backups(backup_dir: Path, server_name: str | None = None) -> tuple:
    """Scan ``backup_dir`` for full and incremental backup zips.

    Returns ``(fulls, incrs)`` where ``fulls`` is ``{filename: entry}`` and
    ``incrs`` is a list of entries. Each entry has path/server/timestamp/size,
    and incrementals also carry ``chain_id`` parsed from the filename.

    When ``server_name`` is given, only zips whose filename's server-name
    component matches it EXACTLY are included. The patterns' leading wildcard
    otherwise swallows any prefix — a quarantined
    ``corrupt_mc-bedrock_incr_<chain>_<ts>.zip`` parses as server
    ``corrupt_mc-bedrock`` and, since chains group by chain ID alone, would
    silently rejoin the chain it was renamed to escape. Skips are logged so a
    deliberately renamed file is visibly excluded, not silently.
    """
    def name_mismatch(f, parsed: str) -> bool:
        if server_name is not None and parsed != server_name:
            logger.info("Ignoring %s: server-name prefix %r does not match %r",
                        f.name, parsed, server_name)
            return True
        return False

    fulls = {}
    incrs = []
    for f in backup_dir.iterdir():
        if not f.is_file() or f.suffix != ".zip":
            continue
        # Incremental pattern first — it's more specific (RE_FULL would also
        # match an incremental filename without this ordering).
        m = RE_INCR.match(f.name)
        if m:
            if name_mismatch(f, m.group(1)):
                continue
            st = f.stat()
            incrs.append({
                "path": f, "server": m.group(1), "chain_id": m.group(2),
                "timestamp": m.group(3), "size": st.st_size,
                # When the file was WRITTEN, which is not what its name says:
                # a restore's merged incremental is named after the restore
                # POINT. See group_by_chain's sort_key.
                "mtime": st.st_mtime,
            })
            continue
        m = RE_FULL.match(f.name)
        if m:
            if name_mismatch(f, m.group(1)):
                continue
            st = f.stat()
            fulls[f.name] = {
                "path": f, "server": m.group(1), "timestamp": m.group(2),
                "size": st.st_size, "mtime": st.st_mtime,
            }
    return fulls, incrs


def read_incr_meta(zip_path: Path) -> dict:
    """Read ``_meta.json`` (``{chain_id, base_full}``) from an incremental zip;
    ``{}`` on failure."""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if "_meta.json" in zf.namelist():
                return json.loads(zf.read("_meta.json"))
    except Exception:
        pass
    return {}


def group_by_chain(fulls: dict, incrs: list) -> list:
    """Group incrementals by chain ID and resolve each chain's base full backup.

    Returns a list of ``{chain_id, full, incrementals}`` dicts (incrementals
    sorted chronologically). Chains whose base full is missing are skipped;
    standalone fulls appear with ``chain_id=None`` and no incrementals. Sorted by
    full timestamp then LATEST-incremental timestamp (how recently the chain
    was active — not when it started; see sort_key).
    """
    chain_map = {}
    for incr in incrs:
        chain_map.setdefault(incr["chain_id"], []).append(incr)
    for chain_id in chain_map:
        chain_map[chain_id].sort(key=lambda e: e["timestamp"])

    chains = []
    for chain_id, chain_incrs in chain_map.items():
        meta = read_incr_meta(chain_incrs[0]["path"])
        full_entry = fulls.get(meta.get("base_full", ""))
        if not full_entry:
            continue  # base full deleted/moved — chain unusable
        chains.append({"chain_id": chain_id, "full": full_entry,
                       "incrementals": chain_incrs})

    referenced = {c["full"]["path"].name for c in chains}
    for name, entry in fulls.items():
        if name not in referenced:
            chains.append({"chain_id": None, "full": entry, "incrementals": []})

    def sort_key(c):
        # Two chains can share the same base full (a merged-incremental
        # restore keeps riding on the original full instead of cutting a new
        # one), tying the primary key — so the tie-break must reflect which
        # chain is more CURRENT.
        #
        # The tie-break is the newest member's MTIME, not the timestamp in its
        # name. A restore's merged incremental is named after the restore
        # POINT, so the chain a restore has just created carries whatever
        # timestamp the operator restored TO: restoring to an 11:20 point at
        # 11:24 produced a brand-new chain whose latest member read "11:20",
        # which sorted it BELOW the stale chain it had just replaced, and
        # /restore then listed the superseded chain first under a header that
        # promises "latest first". The mtime says 11:24, which is when the
        # chain actually became current.
        #
        # (chain_incrs[0], the chain's start, was used before [-1] and was
        # wrong for a different reason: a chain that merely started later than
        # another, then went stale while the other kept taking real
        # incrementals for hours, still sorted as "newer".)
        ts = c["full"]["timestamp"]
        newest = c["incrementals"][-1] if c["incrementals"] else c["full"]
        return (ts, newest.get("mtime", 0.0))

    chains.sort(key=sort_key)
    return chains


def discover_chains(backup_dir: Path, server_name: str | None = None) -> list:
    """Convenience: ``scan_backups`` + ``group_by_chain`` for ``backup_dir``.

    Callers with server context pass ``server_name`` (the server directory's
    basename — the same name backups are created with) so foreign or
    quarantined zips can't join the chain; see ``scan_backups``.
    """
    fulls, incrs = scan_backups(backup_dir, server_name)
    return group_by_chain(fulls, incrs)


# CRC verdicts of full backups: a prune that can't make progress (a kept
# corrupt full, a disk below the prune level) runs every 10 minutes, and
# re-reading multi-GB zips each time held backup_lock for minutes, starving
# incrementals. Keyed by the file's full identity, re-checked daily (a file
# can rot without changing), and only for files that could be read at all.
_CRC_VERDICTS: dict = {}
_CRC_TTL = 24 * 60 * 60


def _fingerprint(path: Path):
    st = path.stat()
    return (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            st.st_ctime_ns)


def _cached_validation(path: Path):
    try:
        key = _fingerprint(path)
    except OSError as e:
        return f"unreadable ({e})"
    hit = _CRC_VERDICTS.get(key)
    if hit is not None and time.time() - hit[0] < _CRC_TTL:
        return hit[1]
    problem = validate_backup_zip(path)
    try:
        unchanged = _fingerprint(path) == key
    except OSError:
        unchanged = False
    if unchanged and not (problem or "").startswith("unreadable"):
        _CRC_VERDICTS[key] = (time.time(), problem)
    return problem


def prune_backups(backup_dir: Path, prefix: str, keep_full: int, *,
                  protect=(), verified=(), log=None) -> dict:
    """Delete old full backups beyond ``keep_full`` and the incrementals built
    on them. Returns ``{"deleted": [names], "freed": bytes, "problems": [str]}``.

    Called with the server's ``backup_lock`` and the prune lock held. What is
    kept, and why:
    - Fulls are ranked by LAST USE -- the full's own mtime or the newest
      incremental of any chain on it, whichever is later (not the timestamp in
      the name: a re-based restore full is named after the restore point, and
      a merged restore's chain keeps riding on an old full). Ties: the name's
      timestamp.
    - Every name in ``protect`` (the current chain's base, a just-made full) is
      always kept, but counts toward ``keep_full`` only if it is a valid zip;
      then the ranking is walked newest-first, keeping valid fulls until
      ``keep_full`` are counted. A full that fails verification is neither
      counted nor deleted (it is reported). Names in ``verified`` were just
      CRC-checked and aren't re-read.
    - If fewer than ``keep_full`` valid fulls exist, nothing is deleted.
    - A chain goes only when all its members name the same base and this
      prune deletes that base. A chain whose base is already gone is kept (on
      Bedrock its _players.json sidecars still serve /restore_player). If any
      chain's base can't be determined (unreadable or conflicting _meta.json),
      no full is deleted at all this run -- it might be the one it needs.
    - A doomed chain's incrementals go newest-first and the prune stops at the
      first one it can't delete, so an interrupted run leaves a gap-free chain.
    """
    def say(msg):
        if log:
            log(msg)

    result = {"deleted": [], "freed": 0, "problems": []}
    if keep_full <= 0 or not backup_dir.is_dir():
        return result
    fulls, incrs = scan_backups(backup_dir, prefix)
    if len(fulls) <= keep_full:
        return result

    # Chains: chain_id -> members (oldest first) and their agreed base.
    chain_members: dict = {}
    for incr in incrs:
        chain_members.setdefault(incr["chain_id"], []).append(incr)
    chain_base: dict = {}
    undetermined = []
    for chain_id, members in chain_members.items():
        members.sort(key=lambda e: e["timestamp"])
        bases = set()
        for m in members:
            meta = read_incr_meta(m["path"])
            base = meta.get("base_full") if isinstance(meta, dict) else None
            bases.add(base if is_full_name(base, prefix) else None)
        if len(bases) == 1 and None not in bases:
            chain_base[chain_id] = bases.pop()
        else:
            undetermined.append(chain_id)
    if undetermined:
        result["problems"].append(
            f"chain: can't tell which full backup chain(s) "
            f"{', '.join(sorted(undetermined))} "
            "belong to (unreadable or conflicting _meta.json) -- no full backup "
            "deleted until that's resolved")
        return result

    # Last use of each full.
    last_use = {name: e["mtime"] for name, e in fulls.items()}
    for chain_id, base in chain_base.items():
        if base in last_use:
            newest = max(m["mtime"] for m in chain_members[chain_id])
            last_use[base] = max(last_use[base], newest)
    ranked = sorted(fulls, key=lambda n: (last_use[n], fulls[n]["timestamp"]),
                    reverse=True)

    def valid(name):
        if name in verified:
            return True
        problem = _cached_validation(fulls[name]["path"])
        if problem is not None:
            result["problems"].append(f"corrupt: {name} is corrupt ({problem}) "
                                      "-- kept, not counted as a backup")
            return False
        return True

    keep = set()
    counted = 0
    for name in ranked:                       # protected first, in rank order
        if name in protect:
            keep.add(name)
            counted += valid(name)
    for name in ranked:
        if counted >= keep_full:
            break
        if name in keep:
            continue
        if valid(name):
            keep.add(name)
            counted += 1
        else:
            keep.add(name)                    # corrupt: neither counted nor deleted
    if counted < keep_full:
        result["problems"].append(
            f"few: only {counted} valid full backup(s) of {keep_full} wanted -- "
            "nothing deleted")
        return result

    doomed = [n for n in ranked if n not in keep and valid(n)]
    for name in doomed:
        for chain_id, base in chain_base.items():
            if base != name:
                continue
            for member in sorted(chain_members[chain_id],
                                 key=lambda e: e["timestamp"], reverse=True):
                try:
                    member["path"].unlink()
                except OSError as e:
                    result["problems"].append(
                        f"delete: couldn't delete {member['path'].name} ({e}) -- "
                        "stopped pruning")
                    return result
                result["deleted"].append(member["path"].name)
                result["freed"] += member["size"]
                say(f"Pruned {member['path'].name}")
        try:
            fulls[name]["path"].unlink()
        except OSError as e:
            result["problems"].append(f"delete: couldn't delete {name} ({e}) -- "
                                      "stopped pruning")
            return result
        result["deleted"].append(name)
        result["freed"] += fulls[name]["size"]
        say(f"Pruned {name}")
    return result


def validate_chain_files(chain: dict, point_idx: int) -> list[str]:
    """CRC-verify every zip needed to restore ``chain`` up to ``point_idx``.

    Returns ``["<filename>: <problem>", ...]`` — empty when the whole segment
    is healthy. Run BEFORE touching the world: a truncated incremental
    discovered mid-restore (after the wipe) once left a server running on a
    4-day-old partial world.
    """
    to_check = [chain["full"]["path"]]
    if point_idx >= 0:
        to_check += [i["path"] for i in chain["incrementals"][:point_idx + 1]]
    problems = []
    for path in to_check:
        problem = validate_backup_zip(path)
        if problem is not None:
            problems.append(f"{path.name}: {problem}")
    return problems


def estimate_restore_bytes(chain: dict, point_idx: int) -> tuple[int, int]:
    """Estimate the disk space a restore needs, from zip central directories.

    Returns ``(world_bytes, merge_bytes)``: the uncompressed size of the full
    backup plus every incremental up to ``point_idx`` (an upper bound on the
    restored world — overwrites make the true size smaller), and the
    uncompressed incrementals alone (the merged-incremental staging tree).
    Cheap: reads only each zip's central directory, no data.
    """
    def uncompressed(path: Path) -> int:
        with zipfile.ZipFile(path, "r") as zf:
            return sum(i.file_size for i in zf.infolist())

    incrs = 0 if point_idx == -1 else sum(
        uncompressed(i["path"]) for i in chain["incrementals"][:point_idx + 1])
    return uncompressed(chain["full"]["path"]) + incrs, incrs


def list_restore_points(chains: list) -> list:
    """Flatten chains into a newest-first list of restore points for display.

    Each point: ``{n, kind ('FULL'|'INCR'), timestamp, pretty_ts, size,
    pretty_size, chain_id, chain_idx, point_idx, base_full}``. ``point_idx`` is
    -1 for the full backup, else the incremental's index within its chain. The
    ordering (chains latest-first; within a chain, incrementals newest-first then
    the full) matches the CLI selector so numbering is consistent.
    """
    points = []
    n = 1
    for ci in reversed(range(len(chains))):
        chain = chains[ci]
        full = chain["full"]
        for ii in reversed(range(len(chain["incrementals"]))):
            incr = chain["incrementals"][ii]
            points.append({
                "n": n, "kind": "INCR", "timestamp": incr["timestamp"],
                "pretty_ts": parse_timestamp(incr["timestamp"]),
                "size": incr["size"], "pretty_size": format_size(incr["size"]),
                "chain_id": chain["chain_id"], "chain_idx": ci, "point_idx": ii,
                "base_full": full["path"].name,
                # The point's own zip. chain_idx/point_idx are positions in a
                # list rebuilt from the backup directory, so they shift the
                # moment a backup is added or pruned; the filename does not.
                "file": incr["path"].name,
            })
            n += 1
        points.append({
            "n": n, "kind": "FULL", "timestamp": full["timestamp"],
            "pretty_ts": parse_timestamp(full["timestamp"]),
            "size": full["size"], "pretty_size": format_size(full["size"]),
            "chain_id": chain["chain_id"], "chain_idx": ci, "point_idx": -1,
            "base_full": full["path"].name, "file": full["path"].name,
        })
        n += 1
    return points


def locate_point(chains: list, point: dict):
    """Find the chain and point index for a point described by a PAST listing.

    ``/restore <n>`` happens seconds or minutes after the list was printed, and
    the backup directory keeps moving in between — an incremental lands every
    few minutes while players are online. Re-deriving the list and indexing it
    by ``n`` therefore resolves the number against a DIFFERENT list than the
    operator read: in the wild, a listing at 11:30:43 was followed by a new
    incremental at 11:30:46, and the selection at 11:31:37 landed three rows
    away from the row the operator had chosen.

    So points are matched by identity (chain id + filename), never by position.
    Returns ``(chain, point_idx)``, or ``None`` if that backup is no longer
    there — pruned, renamed, or quarantined since the list was printed.
    """
    want_file = point.get("file")
    want_chain = point.get("chain_id")
    for chain in chains:
        if chain["chain_id"] != want_chain:
            continue
        if point.get("kind") == "FULL":
            if chain["full"]["path"].name == want_file:
                return chain, -1
            continue
        for idx, incr in enumerate(chain["incrementals"]):
            if incr["path"].name == want_file:
                return chain, idx
    return None


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------
class PreflightError(RuntimeError):
    """A restore refused to start — raised BEFORE any world file is touched
    (corrupt zip in the chain, not enough disk space). Callers can treat this
    as fully safe: the world is coherent and the server may be brought back
    up, unlike a mid-restore failure after the wipe."""


def validate_chain_structure(chain: dict, point_idx: int) -> list[str]:
    """Cheap structural check of every zip a restore would need.

    Opening a zip reads its central directory, which is what a truncated
    write destroys — the failure mode actually seen in the wild (a backup
    killed mid-write). Unlike ``validate_chain_files`` this does NOT
    decompress anything, so it is milliseconds rather than ~50s on a long
    chain, and is what the /restore listing uses to reject a bad point while
    the admin is still choosing. Full CRC verification still happens later:
    ``zipfile`` raises ``BadZipFile: Bad CRC-32`` while extracting, and the
    staged restore extracts before anything is touched.
    """
    to_check = [chain["full"]["path"]]
    if point_idx >= 0:
        to_check += [i["path"] for i in chain["incrementals"][:point_idx + 1]]
    problems = []
    for path in to_check:
        try:
            with zipfile.ZipFile(path, "r") as zf:
                zf.namelist()
        except zipfile.BadZipFile as e:
            problems.append(f"{path.name}: not a valid zip ({e})")
        except OSError as e:
            problems.append(f"{path.name}: unreadable ({e})")
    return problems


def check_disk_space(chain: dict, point_idx: int, target_dir: Path,
                     backup_dir: Path, establish_chain: bool, log) -> None:
    """Abort (raise PreflightError) if the restore can't fit on disk.

    The restore writes the uncompressed world into ``target_dir`` and — when
    establishing a chain from an incremental point — the merged zip under
    ``backup_dir``. Requirements on the same
    filesystem (st_dev) are summed. Estimates are upper bounds (overwrites
    across incrementals shrink the real footprint) and the check runs before
    the wipe frees the old world's space, so it is conservative in the safe
    direction. Note: ``disk_usage`` sees filesystem free space, not user
    quotas — a quota can still fail a restore this check passed.
    """
    world_bytes, merge_bytes = estimate_restore_bytes(chain, point_idx)
    # The merged zip (≤ the uncompressed changed files; deflate only
    # shrinks). It is zipped straight from the restored world: there is no
    # uncompressed staging tree to budget for any more.
    staging = merge_bytes if (point_idx >= 0 and establish_chain) else 0

    def existing(path: Path) -> Path:
        # The target dir may not exist yet (restore into a fresh directory
        # creates it later); measure its nearest existing ancestor's fs.
        path = path.resolve()
        while not path.exists() and path.parent != path:
            path = path.parent
        return path

    need = {}  # st_dev -> [bytes, [labels]]
    for path, size, label in ((target_dir, world_bytes, "world"),
                              (backup_dir, staging, "merged backup")):
        if size <= 0:
            continue
        path = existing(path)
        dev = os.stat(path).st_dev
        entry = need.setdefault(dev, [0, [], path])
        entry[0] += size
        entry[1].append(label)
    for size, labels, path in need.values():
        free = shutil.disk_usage(path).free
        if free < size + 128 * 1024 * 1024:  # headroom for margin of error
            raise PreflightError(
                f"not enough disk space for {' + '.join(labels)} on "
                f"{path}: need ~{format_size(size)}, "
                f"{format_size(free)} free — world untouched. Free up space "
                "and retry (the estimate is an upper bound).")
    log(f"Disk space OK (world ~{format_size(world_bytes)}, "
        f"staging ~{format_size(staging)})")


def _safe_rel(name) -> str | None:
    """``name`` (a zip entry, or a path from ``_deletions.json``) as a clean
    relative posix path, or None if it could land outside the directory it is
    applied to: absolute, drive-qualified, or with a ``..`` component.

    The bot only ever writes plain relative paths, so None means the backup
    was not written by it, or was altered since (zips come back from off-server
    storage). ``zipfile.extract`` sanitises names itself; the incremental
    apply writes and deletes by path, so it has to check.
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        return None
    norm = name.replace("\\", "/")
    if norm.startswith("/") or (len(norm) > 1 and norm[1] == ":"):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)


def _plan_incrementals(incrementals: list, backup_dir: Path,
                       target_dir: Path) -> tuple:
    """Read each incremental's entry list and deletions (no file data) and
    work out the NET result of applying them in order.

    Returns ``(writes, deletions)``: ``writes[i]`` is the list of
    ``(entry name, relative path)`` to extract from incremental ``i`` — only
    paths that no later incremental overwrites or deletes — and ``deletions``
    the paths that end up deleted, in first-seen order. Within one incremental
    its files are written before its deletions apply, as they always were.

    Raises ``PreflightError`` for a path that would escape the world
    directory, or a deletion aimed at the backups themselves.
    """
    # Where the backup dir sits inside the world dir, if it does (deletions
    # must never reach into it).
    nested = None
    if backup_dir is not None:
        try:
            nested = Path(backup_dir).resolve().relative_to(
                Path(target_dir).resolve()).as_posix()
        except (ValueError, OSError):
            nested = None

    last: dict = {}        # rel path -> (incremental index, "w" | "d")
    entry_of: dict = {}    # (incremental index, rel path) -> zip entry name
    order: list = []       # deleted paths, first-seen order
    for i, incr in enumerate(incrementals):
        zname = incr["path"].name
        with zipfile.ZipFile(incr["path"], "r") as zf:
            names = zf.namelist()
            for name in names:
                if name in META_FILES or name.endswith("/"):
                    continue
                rel = _safe_rel(name)
                if rel is None:
                    raise PreflightError(
                        f"{zname} holds an entry with an unsafe path "
                        f"({name!r}) — not a backup this bot wrote, or it "
                        "was altered. World untouched.")
                last[rel] = (i, "w")
                entry_of[(i, rel)] = name
            dels = (json.loads(zf.read("_deletions.json"))
                    if "_deletions.json" in names else [])
        if not isinstance(dels, list):
            raise PreflightError(f"{zname}: _deletions.json is not a list. "
                                 "World untouched.")
        for raw in dels:
            rel = _safe_rel(raw)
            if rel is None or (nested is not None and (
                    rel == nested or rel.startswith(nested + "/"))):
                raise PreflightError(
                    f"{zname} asks to delete an unsafe path ({raw!r}) — not "
                    "a backup this bot wrote, or it was altered. World "
                    "untouched.")
            if rel not in last or last[rel][1] != "d":
                order.append(rel)
            last[rel] = (i, "d")

    writes: list = [[] for _ in incrementals]
    for rel, (i, kind) in last.items():
        if kind == "w":
            writes[i].append((entry_of[(i, rel)], rel))
    seen: set = set()
    deletions = []
    for rel in order:
        if last[rel][1] == "d" and rel not in seen:
            seen.add(rel)
            deletions.append(rel)
    return writes, deletions


def _world_walk(target_dir: Path, backup_dir: Path, exclude_names):
    """Yield the restored world's files — the set a full backup would zip:
    skips backup-format entries (META_FILES), the chain marker, per-server
    excludes, and the backup_dir subtree if it lives inside the world dir.
    Mirrors the skip set of ``build_file_manifest``/``run_backup``."""
    skip = {CHAIN_MARKER_NAME} | META_FILES | set(exclude_names or ())
    for dp, filenames in walk_tree(target_dir, backup_dir):
        for fn in filenames:
            if fn in skip:
                continue
            yield dp / fn


def _world_bytes(target_dir: Path, backup_dir: Path, exclude_names) -> int:
    """Total bytes a full backup of the restored world would contain."""
    total = 0
    for fp in _world_walk(target_dir, backup_dir, exclude_names):
        try:
            total += fp.stat().st_size
        except OSError:
            pass
    return total


def _write_full_of_restored(target_dir: Path, backup_dir: Path, server: str,
                            restore_ts: str, exclude_names, log) -> str:
    """Zip the restored world as a NEW full backup and return its filename.

    Used when the merged incremental would rival a full in size (Bedrock's
    LevelDB churn): the chain re-bases on this zip instead. Named with the
    restore point's timestamp so /restore listings show the point in time it
    represents (falls back to now on a name collision). Atomic + verified
    like every backup zip. A Bedrock player sidecar is embedded when possible
    — the restored db files are quiescent at full length — via the
    memory-isolated worker; failure to build one (e.g. amulet absent on a
    bare restore.py host) is logged and never fails the restore, matching
    write_player_sidecar's contract.
    """
    full_name = f"{server}_{restore_ts}.zip"
    if (backup_dir / full_name).exists():
        full_name = f"{server}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    full_path = backup_dir / full_name
    full_tmp = backup_tmp_path(full_path)
    log(f"Creating full backup {full_name} from the restored world ...")
    with zipfile.ZipFile(full_tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for fp in _world_walk(target_dir, backup_dir, exclude_names):
            rel = str(fp.relative_to(target_dir)).replace("\\", "/")
            zf.write(fp, rel, compresslevel=zip_level(fp.name))
        try:
            sidecar = _restored_world_sidecar(target_dir, backup_dir)
            if sidecar is not None:
                zf.writestr("_players.json", json.dumps(sidecar))
                log(f"Player sidecar: {len(sidecar.get('players', {}))} "
                    "player(s)")
        except Exception as e:
            log(f"Player sidecar skipped ({e})")
    # The published name can differ (a same-second clash takes the next
    # second's): the chain must be based on the file that actually exists.
    return finalize_backup_zip(full_tmp, full_path, log_fn=log).name


def _restored_world_sidecar(target_dir: Path, backup_dir: Path):
    """Build the _players.json sidecar from the restored world's LevelDB, or
    None when there is no Bedrock world layout (Java). The server is stopped
    and the files are quiescent at full length, so unlike a live backup no
    save-query truncation is needed."""
    db_files = []
    worlds = target_dir / "worlds"
    if worlds.is_dir():
        for db in worlds.glob("*/db"):
            db_files += [(p, p.stat().st_size)
                         for p in db.iterdir() if p.is_file()]
    if not db_files:
        return None
    from . import bedrock_player
    return bedrock_player.build_sidecar_subprocess(db_files,
                                                   tmp_dir=backup_dir)


class SwapError(RuntimeError):
    """A staged swap failed. ``world_intact`` says whether the live server
    directory was left coherent (rollback succeeded, or the swap never got
    far enough to matter) — the caller uses it to decide between relaunching
    and leaving the server deliberately stopped."""

    def __init__(self, message: str, *, world_intact: bool):
        super().__init__(message)
        self.world_intact = world_intact


def can_stage_swap(target_dir: Path, backup_dir: Path) -> tuple[bool, str]:
    """Whether ``target_dir`` can be replaced by renaming a staging sibling in.

    Returns ``(True, "")`` or ``(False, reason)``. Conservative by design: the
    fallback (today's in-place wipe+extract) only costs extra downtime, while
    a swap attempted on an unsuitable layout can orphan backups or silently
    change directory permissions. Every "no" is reported so a slow restore is
    explainable from the log.
    """
    try:
        target_dir = Path(target_dir)
        if target_dir.is_symlink():
            # os.rename would move the SYMLINK, leaving the real directory
            # orphaned elsewhere and a plain dir in its place.
            return False, "server directory is a symlink"
        if not target_dir.is_dir():
            return False, "server directory does not exist"
        if os.path.ismount(target_dir):
            return False, "server directory is a mount point"
        parent = target_dir.parent
        if not os.access(parent, os.W_OK | os.X_OK):
            return False, f"no write access to {parent}"
        # The staging dir is created in the parent, and rename() cannot cross
        # filesystems, so the parent must be on the same device.
        if os.stat(parent).st_dev != os.stat(target_dir).st_dev:
            return False, "server directory is on a different filesystem "                          "from its parent"
        if backup_dir is not None:
            try:
                Path(backup_dir).resolve().relative_to(target_dir.resolve())
            except ValueError:
                pass  # not nested — the normal case
            else:
                # Renaming the server dir aside would carry every backup zip
                # away with it, and the swapped-in tree would have none.
                return False, "backup dir lives inside the server directory"
    except OSError as e:
        return False, f"could not inspect the server directory ({e})"
    return True, ""


def swap_in_staging(staging: Path, target_dir: Path, preserve_names,
                    log, what: str = "restored world") -> Path:
    """Replace ``target_dir`` with ``staging`` via two renames.

    Returns the path the old directory was renamed aside to (the caller
    deletes it once the server is confirmed back up, so a world that will not
    boot can still be rolled back by hand).

    Raises ``SwapError`` on failure, with ``world_intact`` telling the caller
    whether the original directory is back in place.
    """
    staging, target_dir = Path(staging), Path(target_dir)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    old = target_dir.parent / f"{target_dir.name}.pre-restore-{ts}"

    # The in-place path preserves target_dir's own inode, so its mode, setgid
    # bit and timestamps survive a restore. A freshly created staging dir has
    # only the default umask, so copy that metadata across or the swap would
    # silently change the server directory's permissions.
    try:
        shutil.copystat(target_dir, staging)
    except OSError as e:
        log(f"Could not copy directory permissions to staging ({e}) — continuing")

    moved: list = []
    try:
        os.rename(target_dir, old)                                     # A
    except OSError as e:
        raise SwapError(f"could not move the old world aside: {e}",
                        world_intact=True) from e
    try:
        # Bot infrastructure that is not world data and is never in a backup
        # zip (the Bedrock console.log the bot tails). The in-place path keeps
        # it by not deleting it; a swap has to carry it across explicitly.
        for name in preserve_names:
            src = old / name
            if src.exists():
                os.replace(src, staging / name)
                moved.append(name)
        os.rename(staging, target_dir)                                 # C
    except OSError as e:
        # Undo in reverse: preserved files back, then the directory back.
        try:
            for name in moved:
                os.replace(staging / name, old / name)
            os.rename(old, target_dir)
        except OSError as rollback_err:
            raise SwapError(
                f"swap failed ({e}) AND rollback failed ({rollback_err}) — "
                f"the world is at {old}", world_intact=False) from e
        raise SwapError(f"swap failed, original world restored: {e}",
                        world_intact=True) from e
    log(f"Swapped in the {what} (previous kept at {old.name})")
    return old


def _wipe_target(target_dir: Path, preserve_names, backup_dir: Path,
                 log) -> None:
    """Clear ``target_dir`` before extracting a full snapshot, keeping bot
    infrastructure that isn't world data: top-level entries whose basename is in
    ``preserve_names`` (e.g. the Bedrock ``console.log`` the bot tails) and the
    ``backup_dir`` subtree if it happens to live inside the server directory."""
    backup_resolved = backup_dir.resolve() if backup_dir else None
    for entry in target_dir.iterdir():
        if entry.name in preserve_names:
            continue
        if backup_resolved is not None:
            try:
                entry.resolve().relative_to(backup_resolved)
                continue  # inside the backup dir — never delete backups
            except ValueError:
                pass
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
        else:
            try:
                entry.unlink()
            except OSError:
                pass
    log("Cleared existing world files")


def restore_chain(chain: dict, point_idx: int, target_dir: Path, *,
                  backup_dir: Path, exclude_names, copy_cmd: str = "",
                  manifest_path: Path = None, marker_dir: Path = None,
                  establish_chain: bool = True, preserve_names=frozenset(),
                  wipe: bool = True, log_fn=None, dry_run: bool = False,
                  preflight_done: bool = False) -> dict:
    """Restore ``chain`` up to ``point_idx`` into ``target_dir`` (in-place).

    ``point_idx`` == -1 restores the full backup only; >= 0 applies incrementals
    up to and including that index. The server must be stopped by the caller.

    When ``establish_chain`` is True (an in-place restore over the live server
    dir), a fresh chain is set up so the bot can resume incrementals: a merged
    incremental zip is written to ``backup_dir`` (for an incremental point),
    the chain marker is written into ``marker_dir``, and ``manifest_path`` is
    rebuilt. ``exclude_names`` (the server's ``backup_exclude_names``) and
    ``copy_cmd`` (its ``backup.copy_cmd``) come from the caller's config.

    Returns a summary dict ``{full, incrementals, chain_id, merged, files}``.
    """
    def log(msg):
        if log_fn:
            log_fn(msg)

    full_zip = chain["full"]["path"]
    incrementals = [] if point_idx == -1 else chain["incrementals"][:point_idx + 1]

    if not dry_run and not preflight_done:
        # Never touch the world on a chain that can't complete. Both checks
        # run BEFORE the wipe: a truncated zip or full disk discovered
        # mid-apply once left a server on a days-old partial world.
        #
        # ``preflight_done`` lets a caller that just ran these same two checks
        # on the same files skip the repeat — it is not a cheap one: the CRC
        # pass decompresses every zip, ~50s for an 8.4 GB / 84-zip chain, and
        # it was running twice per restore, the second time with the server
        # already stopped. restore.py has no pre-flight of its own, so the
        # default keeps verifying.
        problems = validate_chain_files(chain, point_idx)
        if problems:
            raise PreflightError(
                "backup validation failed — world untouched:\n  "
                + "\n  ".join(problems))
        check_disk_space(chain, point_idx, target_dir, backup_dir,
                         establish_chain, log)

    if dry_run:
        with zipfile.ZipFile(full_zip, "r") as zf:
            full_n = len(zf.namelist())
        incr_summary = []
        for incr in incrementals:
            with zipfile.ZipFile(incr["path"], "r") as zf:
                names = zf.namelist()
                changed = len([n for n in names if n not in META_FILES])
                dels = (len(json.loads(zf.read("_deletions.json")))
                        if "_deletions.json" in names else 0)
            incr_summary.append({"name": incr["path"].name,
                                 "changed": changed, "deletions": dels})
        log(f"[dry-run] full {full_zip.name}: {full_n} files; "
            f"{len(incrementals)} incremental(s)")
        return {"full": full_zip.name, "incrementals": incr_summary,
                "chain_id": None, "merged": None, "files": full_n}

    # Plan the incrementals BEFORE anything is wiped: read every entry list
    # and deletion list, reject paths that would leave the world directory,
    # and work out which copy of each file is the one that survives.
    writes, net_deletions = _plan_incrementals(incrementals, backup_dir,
                                               target_dir)

    target_dir.mkdir(parents=True, exist_ok=True)
    if wipe and any(target_dir.iterdir()):
        _wipe_target(target_dir, set(preserve_names), backup_dir, log)

    # Step 1: extract the full snapshot. Per-member so the stored Unix mode is
    # reapplied (extractall drops it → non-executable bedrock_server). Skip
    # META_FILES so a backup-format file that ever slipped into a full zip is
    # never written into the world directory.
    log(f"Extracting full backup {full_zip.name} ...")
    with zipfile.ZipFile(full_zip, "r") as zf:
        for info in zf.infolist():
            if info.filename in META_FILES:
                continue
            extracted = zf.extract(info, target_dir)
            _apply_zip_mode(info, Path(extracted))

    # Step 2: apply the incrementals' NET effect. Each surviving file is
    # decompressed exactly once, from the newest incremental that holds it —
    # a region file rewritten by fifty incrementals used to be decompressed
    # and written fifty times (and each a second time into a merge staging
    # tree, which no longer exists: the merged zip in step 3 is built from the
    # restored files themselves).
    total = len(incrementals)
    report_step = max(1, (total + 9) // 10)  # ceil(total/10)
    for i, incr in enumerate(incrementals, 1):
        # Per-file detail goes to the bot log only (it's the forensic
        # trail that identified a corrupt zip in the wild); the chat sees
        # ~10% milestones — one message per zip flooded Telegram/Slack on
        # long chains.
        todo = writes[i - 1]
        logger.info("Applying incremental %s (%d/%d): %d file(s)",
                    incr["path"].name, i, total, len(todo))
        if i == 1 or i == total or i % report_step == 0:
            log(f"Applying incremental {i} of {total} ...")
        if not todo:
            continue
        with zipfile.ZipFile(incr["path"], "r") as zf:
            for name, rel in todo:
                info = zf.getinfo(name)
                dest = target_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                _apply_zip_mode(info, dest)

    # Files that end up deleted (they can only be here from the full).
    for rel in net_deletions:
        del_path = target_dir / rel
        if del_path.is_file() or del_path.is_symlink():
            del_path.unlink()
            parent = del_path.parent
            while parent != target_dir and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent

    # What a merged incremental would hold: every file an incremental
    # contributed, as it now stands in the restored world.
    merged_files = sorted(rel for todo in writes for _name, rel in todo)
    tmp = merged_files if (incrementals and establish_chain) else None

    if not establish_chain:
        log(f"Restored {full_zip.name} + {len(incrementals)} incremental(s) "
            f"(files only; no chain established)")
        return {"full": full_zip.name,
                "incrementals": [i["path"].name for i in incrementals],
                "chain_id": None, "merged": None, "files": None}

    # Step 3: establish a fresh chain so the bot can resume incrementals.
    # The new chain's base artifact is EITHER a merged incremental (riding
    # on the old full) or a brand-new full backup of the restored world —
    # whichever is smaller. The merged form exists to keep future restores
    # small (Java: ~100 MB merged vs a 3.5 GB full), but on Bedrock LevelDB
    # renames every file within days, so the trimmed merge converges to the
    # whole world and a restore through it does strictly more work than one
    # fresh full. Decided by measured size, not edition, so it adapts.
    chain_id = new_chain_id(backup_dir)
    merged_name = new_full_name = None
    base_full_name = full_zip.name
    if tmp is not None:
        restore_ts = incrementals[point_idx]["timestamp"]
        staging_bytes = sum((target_dir / rel).stat().st_size
                            for rel in merged_files)
        world_bytes = _world_bytes(target_dir, backup_dir, exclude_names)
        if staging_bytes >= 0.5 * world_bytes:
            # Merged would save less than half a full while forcing a
            # two-zip restore: re-base the chain on a fresh full instead.
            log(f"Merged incremental would be ~{format_size(staging_bytes)} "
                f"vs ~{format_size(world_bytes)} world — re-basing on a "
                "new full backup instead")
            new_full_name = _write_full_of_restored(
                target_dir, backup_dir, chain["full"]["server"],
                restore_ts, exclude_names, log)
            base_full_name = new_full_name
            run_copy_command(backup_dir / new_full_name, copy_cmd,
                             log_fn=log_fn)
        else:
            final_deletions = net_deletions
            merged_name = (f"{chain['full']['server']}_incr_{chain_id}_"
                           f"{restore_ts}.zip")
            merged_path = backup_dir / merged_name
            merged_tmp = backup_tmp_path(merged_path)
            log(f"Creating merged incremental {merged_name} ...")
            with zipfile.ZipFile(merged_tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for rel in merged_files:
                    zf.write(target_dir / rel, rel,
                             compresslevel=zip_level(rel))
                if final_deletions:
                    zf.writestr("_deletions.json",
                                json.dumps(final_deletions, indent=2))
                zf.writestr("_meta.json", json.dumps({
                    "chain_id": chain_id, "base_full": full_zip.name}))
            merged_path = finalize_backup_zip(merged_tmp, merged_path,
                                              log_fn=log)
            merged_name = merged_path.name
            run_copy_command(merged_path, copy_cmd, log_fn=log_fn)

    # Chain marker in the world dir.
    marker_root = marker_dir or target_dir
    try:
        (marker_root / CHAIN_MARKER_NAME).write_text(chain_id)
    except OSError:
        log("Warning: could not write chain marker")

    # Rebuild the manifest so the next incremental diffs against this state.
    files = build_file_manifest(target_dir, backup_dir, exclude_names)
    if manifest_path is not None:
        # Atomic: a restore on a nearly full disk must not leave a
        # half-written manifest (retention would pause on it).
        atomic_write_json(manifest_path,
                          {"chain_id": chain_id, "base_full": base_full_name,
                           "files": files})
    log(f"New chain {chain_id} established ({len(files)} files, "
        f"base {base_full_name})")
    return {"full": full_zip.name,
            "incrementals": [i["path"].name for i in incrementals],
            "chain_id": chain_id, "merged": merged_name,
            "new_full": new_full_name, "files": len(files)}
