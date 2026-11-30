"""Backup retention orchestration and low-disk monitoring.

The deletion rules themselves live in ``utils.restore_core.prune_backups`` and
the locking/manifest handling in ``Server.prune_backups``. This module decides
WHEN to prune and watches free disk space:

- after a scheduled full backup (``run_scheduled_full``);
- at start-up, only when the server's backup disk is low (``start_startup_prune``)
  -- otherwise a routine restart after a couple of /backup runs would delete the
  last scheduled chain;
- when a scheduled full is skipped because it wouldn't fit.

Two levels per disk (``DiskPlan``), each a multiple of the full backups of
every server backing up to that disk ("4x") or a number of GB:
- WARN (``low_disk_warn``, default "4x"): the admin is alerted, nothing is
  deleted;
- PRUNE (``low_disk_prune``, default "2x"): surplus
  backups -- those beyond ``keep_full``, which the next scheduled prune would
  delete anyway -- are pruned at start-up and by the disk monitor, and the
  admin is told urgently if that can't bring the disk back above it.
The warn level is never below the prune level, so a warning always comes
first.
"""

import logging
import os
import shutil
import threading
import time
from pathlib import Path

from utils import restore_core
from utils.backup_utils import RE_FULL, RE_INCR
from utils.config import backup_exclude_names, describe_disk_level
from utils.restore_core import format_size

logger = logging.getLogger("diamondsign")

GB = 1024 ** 3
NO_BACKUP_DISK_MIN = 2 * GB       # disks holding no backups (worlds, caches)
RECOVER_FACTOR = 1.1              # "OK again" only above need x 1.1 (hysteresis)
REALERT_SECONDS = 24 * 60 * 60
SCHEDULED_LOCK_WAIT = 30 * 60     # a scheduled full waits this long for a busy lock
STARTUP_PRUNE_WINDOW = 30 * 60    # start-up prune retries the locks this long
MONITOR_FIRST_DELAY = 5 * 60
MONITOR_INTERVAL = 10 * 60


# ---------------------------------------------------------------------------
# Sizes and devices
# ---------------------------------------------------------------------------
def full_backups(backup_dir: Path, prefix: str) -> list:
    """[(mtime, size, name)] of ``prefix``'s full backups, newest first. Quiet
    (unlike scan_backups, which logs every other server's zip it skips)."""
    out = []
    try:
        entries = list(backup_dir.iterdir())
    except OSError:
        return out
    for f in entries:
        if f.suffix != ".zip" or RE_INCR.match(f.name):
            continue
        m = RE_FULL.match(f.name)
        if not m or m.group(1) != prefix:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        out.append((st.st_mtime, st.st_size, f.name))
    out.sort(reverse=True)
    return out


def newest_full_bytes(backup_dir: Path, prefix: str) -> int | None:
    fulls = full_backups(backup_dir, prefix)
    return fulls[0][1] if fulls else None


def device_of(path: Path) -> int:
    """st_dev of ``path`` or its nearest existing ancestor."""
    p = Path(path).absolute()
    while True:
        try:
            return os.stat(p).st_dev
        except OSError:
            if p.parent == p:
                raise
            p = p.parent


def existing_ancestor(path: Path) -> Path:
    p = Path(path).absolute()
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def full_backup_room(cfg, world_bytes=None) -> tuple:
    """(free, need, basis) for writing one more full backup of ``cfg``.

    need = 1.1 x the newest full + 1 GB. With no full yet, the server
    folder's size (uncompressed, so it errs on the safe side) + 1 GB; basis
    says which ("full" / "folder") for messages."""
    free = shutil.disk_usage(existing_ancestor(cfg.backup_dir)).free
    staging = sidecar_staging_bytes(cfg)
    newest = newest_full_bytes(cfg.backup_dir, cfg.minecraft_dir.name)
    if newest is not None:
        return free, int(RECOVER_FACTOR * newest) + staging + GB, "full"
    world = (world_bytes or _world_bytes)(cfg)
    return free, world + staging + GB, "folder"


def sidecar_staging_bytes(cfg) -> int:
    """Bedrock only: the player sidecar copies the whole world db into the
    backup dir while the backup runs (full AND incremental), so a backup
    needs that much more room. 0 on Java."""
    if getattr(cfg, "edition", "") != "bedrock":
        return 0
    total = 0
    worlds = cfg.minecraft_dir / "worlds"
    try:
        for db in worlds.glob("*/db"):
            for f in db.iterdir():
                try:
                    if f.is_file():
                        total += f.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def not_enough_room_message(cfg, free, need, basis) -> str:
    based = ("the last full backup" if basis == "full"
             else "the server folder's size (no full backup yet)")
    return (f"not enough disk for a full backup of {cfg.name}: "
            f"{format_size(free)} free on {existing_ancestor(cfg.backup_dir)}, "
            f"~{format_size(need)} needed (estimated from {based}). Free some "
            "space, or lower backup.keep_full so more old backups are pruned.")


# ---------------------------------------------------------------------------
# One plan for every configured server
# ---------------------------------------------------------------------------
class DiskPlan:
    """Which servers back up to which disk, and when that disk is low.

    Built once from EVERY configured server (not just this process's --only
    bot: another process may share the disk). The grouping is fixed; backup
    sizes are re-read at every check so thresholds follow growing fulls.
    """

    def __init__(self, server_cfgs, warn=("x", 4.0), prune=("x", 2.0),
                 world_bytes=None):
        self.servers = list(server_cfgs)
        self.warn = warn or ("x", 4.0)
        self.prune = prune or ("x", 2.0)
        self._world_bytes = world_bytes or _world_bytes
        self._world_cache: dict = {}
        self.backup_dev: dict = {}     # server name -> device of its backup_dir
        self.devices: dict = {}        # dev -> {"path", "servers" (backing up here), "users"}
        for cfg in self.servers:
            paths = [cfg.backup_dir, cfg.minecraft_dir, cfg.minecraft_dir.parent,
                     _update_cache_dir()]
            for i, path in enumerate(paths):
                try:
                    dev = device_of(path)
                except OSError:
                    continue
                d = self.devices.setdefault(
                    dev, {"path": existing_ancestor(path), "servers": [],
                          "users": []})
                if cfg.name not in d["users"]:
                    d["users"].append(cfg.name)
                if i == 0:
                    self.backup_dev[cfg.name] = dev
                    d["servers"].append(cfg)
                    d["path"] = existing_ancestor(path)
        self.clashes = name_clashes(self.servers)

    def _server_bytes(self, cfg) -> int:
        """Size of one full backup of ``cfg``: the newest full, or (none yet)
        the world's size, cached only until the first full exists."""
        newest = newest_full_bytes(cfg.backup_dir, cfg.minecraft_dir.name)
        if newest is not None:
            self._world_cache.pop(cfg.name, None)
            return newest
        if cfg.name not in self._world_cache:
            try:
                self._world_cache[cfg.name] = self._world_bytes(cfg)
            except OSError:
                self._world_cache[cfg.name] = 0
        return self._world_cache[cfg.name]

    def full_bytes(self, dev):
        """[size of one full backup] per server backing up to ``dev``."""
        return [self._server_bytes(c) for c in self.devices[dev]["servers"]]

    def _level_bytes(self, dev, level):
        """A level in bytes: "Nx" = N x the full backups of every server
        backing up to ``dev`` (None if none does); a GB number as is."""
        kind, n = level
        if kind == "gb":
            return int(n * GB)
        sizes = self.full_bytes(dev)
        return int(n * sum(sizes)) if sizes else None

    def prune_need(self, dev):
        """Free bytes below which surplus backups on ``dev`` are pruned; None
        for a disk no server backs up to (nothing to prune there)."""
        if not self.devices[dev]["servers"]:
            return None
        return self._level_bytes(dev, self.prune)

    def warn_need(self, dev) -> int:
        """Free bytes below which the admin is warned (never below the prune
        level: the warning comes first)."""
        warn = self._level_bytes(dev, self.warn)
        if warn is None:
            warn = NO_BACKUP_DISK_MIN
        return max(warn, self.prune_need(dev) or 0)

    def prune_level_too_low(self, dev):
        """(prune level, biggest full) when the prune level is below the size
        of one full backup on ``dev``: the disk can then sit too full for a
        full backup without anything being pruned. None if fine."""
        need = self.prune_need(dev)
        sizes = self.full_bytes(dev)
        if need is None or not sizes or need >= max(sizes):
            return None
        return need, max(sizes)

    # Kept for callers that mean "the prune level".
    need = prune_need

    def free(self, dev) -> int:
        return shutil.disk_usage(self.devices[dev]["path"]).free

    def status(self, dev) -> tuple:
        """(below the prune level, free, prune level) for a device."""
        free, need = self.free(dev), self.prune_need(dev)
        if need is None:
            return False, free, 0
        return free < need, free, need

    def warn_status(self, dev) -> tuple:
        """(below the warn level, free, warn level) for a device."""
        free, need = self.free(dev), self.warn_need(dev)
        return free < need, free, need

    def describe(self) -> list:
        """One line per disk with backups: its levels right now."""
        lines = []
        for dev, d in self.devices.items():
            if not d["servers"]:
                continue
            try:
                lines.append(
                    f"Disk {d['path']}: warn below "
                    f"{format_size(self.warn_need(dev))} "
                    f"(low_disk_warn {describe_disk_level(self.warn)}), prune "
                    f"below {format_size(self.prune_need(dev))} (low_disk_prune "
                    f"{describe_disk_level(self.prune)}), "
                    f"{format_size(self.free(dev))} free")
            except OSError:
                pass
        return lines

    def server_status(self, cfg) -> tuple:
        """(below the prune level, free, level) for the disk ``cfg`` backs up
        to."""
        dev = self.backup_dev.get(cfg.name)
        if dev is None:
            dev = device_of(cfg.backup_dir)
            if dev not in self.devices:
                return False, 0, 0
        return self.status(dev)


def _world_bytes(cfg) -> int:
    return restore_core._world_bytes(cfg.minecraft_dir, cfg.backup_dir,
                                     backup_exclude_names(cfg))


def _update_cache_dir() -> Path:
    from utils import mc_versions
    return mc_versions.CACHE_DIR


def name_clashes(server_cfgs) -> dict:
    """{server name: [other names]} for servers whose backups are named alike
    in the same directory: retention would take each other's zips for theirs."""
    groups: dict = {}
    for cfg in server_cfgs:
        try:
            st = os.stat(cfg.backup_dir)
            d = ("inode", st.st_dev, st.st_ino)  # bind mounts / symlinks alike
        except OSError:
            try:
                d = ("path", str(cfg.backup_dir.resolve()))
            except OSError:
                d = ("path", str(cfg.backup_dir.absolute()))
        groups.setdefault((d, cfg.minecraft_dir.name), []).append(cfg.name)
    out = {}
    for names in groups.values():
        if len(names) > 1:
            for n in names:
                out[n] = [o for o in names if o != n]
    return out


def apply_name_clash(server, plan, alert) -> None:
    """Disable retention for a server whose backup names clash, and say why."""
    others = plan.clashes.get(server.config.name)
    if not others:
        return
    server.retention_enabled = False
    msg = (f"⚠️ {server.config.name}: old backups will NOT be pruned. "
           f"Its backups are named like {', '.join(others)}'s in the same folder "
           f"({server.config.backup_dir}), so their files can't be told apart. "
           "Give one of them its own backup.dir.")
    logger.warning(msg)
    alert(msg)


# ---------------------------------------------------------------------------
# Low-disk alerts
# ---------------------------------------------------------------------------
class DiskWatch:
    """Alert state per key (bot, device): alert when low, again at most daily
    while it stays low, and once when it recovers above need x 1.1."""

    def __init__(self):
        self.state: dict = {}

    def update(self, key, free, need, now=None):
        """Returns "low", "ok" or None (nothing to say)."""
        now = time.time() if now is None else now
        st = self.state.setdefault(key, {"low": False, "last": 0.0})
        if free < need:
            if not st["low"] or now - st["last"] >= REALERT_SECONDS:
                st.update(low=True, last=now)
                return "low"
            return None
        if st["low"] and free > need * RECOVER_FACTOR:
            st.update(low=False, last=0.0)
            return "ok"
        return None


def check_disks(plan, bots, watch, now=None, prune=None) -> None:
    """One monitor pass, per device: below the PRUNE level, prune the running
    servers that back up there (and alert urgently if a prune that actually
    ran couldn't get back above it); below the WARN level, alert each bot
    whose servers use the disk.

    A disk is skipped for the pass while a local server backing up to it
    holds its backup lock: a backup's temp zip dips free space for minutes
    (and its scheduled prune follows), so judging the disk then would send
    false alarms."""
    prune = prune or (lambda server: low_disk_prune(
        server, plan, None, window=0, retry=0, label="Low-disk prune"))
    for dev, d in plan.devices.items():
        backing = {c.name for c in d["servers"]}
        local = [s for bot in bots for s in bot.servers
                 if s.config.name in backing]
        if any(s.backup_lock.locked() for s in local):
            continue
        pruned_ok = True
        try:
            low, free, need = plan.status(dev)
            if low:
                for server in local:
                    try:
                        result = prune(server)
                    except Exception:
                        server.log.exception("Low-disk prune failed")
                        result = {"skipped": "error"}
                    if isinstance(result, dict) and \
                            result.get("skipped") in ("busy", "error"):
                        pruned_ok = False
                low, free, need = plan.status(dev)
            too_low = plan.prune_level_too_low(dev)
            wlow, wfree, wneed = plan.warn_status(dev)
        except OSError as e:
            logger.warning("Disk check of %s failed: %s", d["path"], e)
            continue
        pneed = plan.prune_need(dev)
        for bot in bots:
            users = [s.config.name for s in bot.servers
                     if s.config.name in d["users"]]
            if not users:
                continue
            # Urgent: a prune ran and the disk is still below the prune
            # level. (A prune that couldn't run says nothing; the real level
            # gives hysteresis, so a flicker around it doesn't re-alert.)
            if pruned_ok and watch.update(("prune", bot.config.name, dev),
                                          free, need or 0, now) == "low":
                msg = (f"\U0001f6a8 Disk critically low: {format_size(free)} "
                       f"free on {d['path']}, below the prune level "
                       f"({format_size(need)}), and no more old backups can be "
                       "deleted automatically (each server keeps its "
                       "backup.keep_full newest full backups). Free some space, "
                       f"or lower backup.keep_full. Used by: {', '.join(users)}.")
                logger.warning(msg)
                bot.alert_admins(msg)
            backs_up_here = [n for n in users if n in backing]
            if backs_up_here and watch.update(
                    ("setting", bot.config.name, dev),
                    0 if too_low else 2, 1, now) == "low":
                level, full = too_low
                msg = (f"\u26a0\ufe0f low_disk_prune "
                       f"({describe_disk_level(plan.prune)} = "
                       f"{format_size(level)} on {d['path']}) is below the "
                       f"size of one full backup ({format_size(full)}). "
                       "Old backups are only pruned once free space drops "
                       "below it, so a full backup may not fit before that "
                       "-- raise low_disk_prune (e.g. \"2x\").")
                logger.warning(msg)
                bot.alert_admins(msg)
            verdict = watch.update((bot.config.name, dev), wfree, wneed, now)
            if verdict == "low":
                prune_note = (f"; old backups are pruned below "
                              f"{format_size(pneed)}" if pneed else "")
                msg = (f"\u26a0\ufe0f Low disk: {format_size(wfree)} free on "
                       f"{d['path']} (warning below {format_size(wneed)}"
                       f"{prune_note}). Used by: {', '.join(users)}.")
                logger.warning(msg)
                bot.alert_admins(msg)
            elif verdict == "ok":
                msg = (f"\u2705 Disk space OK again: {format_size(wfree)} free on "
                       f"{d['path']}.")
                logger.info(msg)
                bot.alert_admins(msg)


def start_disk_monitor(plan, bots) -> threading.Thread:
    watch = DiskWatch()

    def loop():
        time.sleep(MONITOR_FIRST_DELAY)
        while True:
            try:
                check_disks(plan, bots, watch)
            except Exception:
                logger.exception("Disk monitor pass failed")
            time.sleep(MONITOR_INTERVAL)

    t = threading.Thread(target=loop, daemon=True, name="disk-monitor")
    t.start()
    return t


# ---------------------------------------------------------------------------
# When to prune
# ---------------------------------------------------------------------------
def _pruned_message(server, result) -> str:
    n = len(result["deleted"])
    return (f"\U0001f9f9 {server.config.name}: pruned {n} old backup file(s), "
            f"freed {format_size(result['freed'])}.")


def low_disk_prune(server, plan, base, *, window=STARTUP_PRUNE_WINDOW,
                   retry=60, sleep=time.sleep, clock=time.monotonic,
                   label="Start-up prune"):
    """Prune surplus backups, only if this server's backup disk is below the
    prune level. At start-up ``base`` is the manifest's base full read BEFORE
    _validate_chain could clear it (the prune also protects the manifest's
    current base). Retries busy locks for ``window`` seconds (the monitor
    passes 0: one try, the next check retries). Returns the result or None."""
    cfg = server.config
    if cfg.keep_full <= 0 or not server.retention_enabled:
        return None
    if len(full_backups(cfg.backup_dir, cfg.minecraft_dir.name)) <= cfg.keep_full:
        return None
    try:
        low, free, need = plan.server_status(cfg)
    except OSError as e:
        server.log.warning("%s: disk check failed: %s", label, e)
        return None
    if not low:
        return None
    server.log.info("%s: backup disk below the prune level (%s free, ~%s "
                    "wanted)", label, format_size(free), format_size(need))
    deadline = clock() + window
    protect = {base} if base else set()

    def still_low():
        # Re-checked under the prune lock: another server's prune may have
        # freed the space while we waited. Unknown -> don't delete.
        try:
            return plan.server_status(cfg)[0]
        except OSError:
            return False
    while True:
        result = None
        if server.backup_lock.acquire(timeout=retry):
            try:
                result = server.prune_backups(extra_protect=protect,
                                              still_needed=still_low)
            finally:
                server.backup_lock.release()
            if result.get("skipped") == "not needed":
                server.log.info("%s: disk no longer low, nothing to do", label)
                return None
            if result.get("skipped") != "busy":
                break
        if clock() >= deadline:
            server.log.warning("%s gave up: backups stayed busy for %d min",
                               label, window // 60)
            return {"skipped": "busy"}
        if result is not None:
            sleep(retry)
    if result.get("deleted"):
        server.alert(_pruned_message(server, result))
    return result


startup_prune = low_disk_prune


def start_startup_prune(server, plan, base) -> None:
    def run():
        try:
            startup_prune(server, plan, base)
        except Exception:
            server.log.exception("Start-up prune failed")

    threading.Thread(target=run, daemon=True,
                     name=f"prune-{server.config.key}").start()


def read_base_for_startup(server):
    """The manifest's base full, read before _validate_chain may clear it.
    None if unreadable (the prune itself then re-reads, and pauses + alerts)."""
    try:
        return server.read_manifest_base()
    except Exception as e:
        server.log.warning("backup_manifest.json unreadable at start-up: %s", e)
        return None


def run_scheduled_full(server, progress, *, lock_wait=SCHEDULED_LOCK_WAIT):
    """One scheduled full backup, then retention. ``progress(msg)`` goes to
    the admins. Returns the new zip's path, or None."""
    cfg = server.config
    if not server.backend.is_available():
        server.log.warning("Scheduled backup skipped: backend not available")
        server.report("full", False, "the scheduled full backup was skipped: "
                      f"can't reach {cfg.name}'s console (server not running, "
                      "or its RCON / tmux session isn't set up)")
        return None
    if not server.backup_lock.acquire(timeout=lock_wait):
        server.log.warning("Scheduled backup skipped: another backup held the "
                           "lock for %d min", lock_wait // 60)
        server.report("full", False, "the scheduled full backup was skipped: "
                      f"another backup was still running after {lock_wait // 60} min")
        return None
    try:
        free, need, basis = full_backup_room(cfg)
        if free < need:
            # Unlike the other fulls, the scheduled one may make room first:
            # it prunes afterwards anyway.
            pruned = server.prune_backups()
            if pruned.get("deleted"):
                progress(_pruned_message(server, pruned))
            free, need, basis = full_backup_room(cfg)
            if free < need:
                server.log.warning("Scheduled backup skipped: %s free, ~%s needed",
                                   format_size(free), format_size(need))
                server.report("full", False, "the scheduled full backup was "
                              "skipped: " + not_enough_room_message(
                                  cfg, free, need, basis))
                return None
        try:
            base_before = server.read_manifest_base()
        except Exception:
            base_before = ""      # the prune re-reads, and pauses on it
        server.log.info("Scheduled %s backup starting", cfg.backup_schedule)
        try:
            path = Path(server.run_backup(status_cb=progress))
        except Exception:
            # run_backup reported it (admin alert).
            server.log.exception("Scheduled backup failed")
            return None
        progress(f"Complete: {path.name}")
        protect = {path.name} | ({base_before} if base_before else set())
        result = server.prune_backups(extra_protect=protect, verified={path.name})
        if result.get("skipped") == "busy":
            server.log.warning("Retention skipped: another prune is running")
            server.alert_limited("busy", f"⚠️ {cfg.name}: old backups "
                                 "weren't pruned this time (another prune was "
                                 "running). They will be at the next scheduled "
                                 "backup.")
        elif result.get("deleted"):
            progress(_pruned_message(server, result))
        return path
    finally:
        server.backup_lock.release()
