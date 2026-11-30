"""Backup retention orchestration and low-disk monitoring.

The deletion rules themselves live in ``utils.restore_core.prune_backups`` and
the locking/manifest handling in ``Server.prune_backups``. This module decides
WHEN to prune and watches free disk space:

- after a scheduled full backup (``run_scheduled_full``);
- at start-up, only when the server's backup disk is low (``start_startup_prune``)
  -- otherwise a routine restart after a couple of /backup runs would delete the
  last scheduled chain;
- when a scheduled full is skipped because it wouldn't fit.

"Low" has one definition everywhere (``DiskPlan.status``): free space is less
than room for two full backups of every server backing up to that disk.
"""

import logging
import os
import shutil
import threading
import time
from pathlib import Path

from utils import restore_core
from utils.backup_utils import RE_FULL, RE_INCR
from utils.config import backup_exclude_names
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


def full_backup_room(backup_dir: Path, prefix: str) -> tuple:
    """(free, need) for writing one more full backup: 1.1 x the newest full
    plus 1 GB. need is None when there is no full yet (nothing to go by)."""
    newest = newest_full_bytes(backup_dir, prefix)
    free = shutil.disk_usage(existing_ancestor(backup_dir)).free
    if newest is None:
        return free, None
    return free, int(RECOVER_FACTOR * newest) + GB


# ---------------------------------------------------------------------------
# One plan for every configured server
# ---------------------------------------------------------------------------
class DiskPlan:
    """Which servers back up to which disk, and when that disk is low.

    Built once from EVERY configured server (not just this process's --only
    bot: another process may share the disk). The grouping is fixed; backup
    sizes are re-read at every check so thresholds follow growing fulls.
    """

    def __init__(self, server_cfgs, warn_gb=None, world_bytes=None):
        self.servers = list(server_cfgs)
        self.warn_bytes = None if warn_gb is None else int(warn_gb * GB)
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

    def need(self, dev) -> int:
        """Free bytes below which ``dev`` is low."""
        if self.warn_bytes is not None:
            return self.warn_bytes
        cfgs = self.devices[dev]["servers"]
        if not cfgs:
            return NO_BACKUP_DISK_MIN
        sizes = [self._server_bytes(c) for c in cfgs]
        return max(sum(2 * s for s in sizes),
                   int(RECOVER_FACTOR * max(sizes)) + GB)

    def free(self, dev) -> int:
        return shutil.disk_usage(self.devices[dev]["path"]).free

    def status(self, dev) -> tuple:
        """(low, free, need) for a device."""
        free, need = self.free(dev), self.need(dev)
        return free < need, free, need

    def server_status(self, cfg) -> tuple:
        """(low, free, need) for the disk ``cfg`` backs up to."""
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


def check_disks(plan, bots, watch, now=None) -> None:
    """One monitor pass: per device, alert each bot whose servers use it."""
    for dev, d in plan.devices.items():
        try:
            low, free, need = plan.status(dev)
        except OSError as e:
            logger.warning("Disk check of %s failed: %s", d["path"], e)
            continue
        for bot in bots:
            names = [s.config.name for s in bot.servers
                     if s.config.name in d["users"]]
            if not names:
                continue
            verdict = watch.update((bot.config.name, dev), free, need, now)
            if verdict == "low":
                backing = [c.name for c in d["servers"] if c.name in names]
                why = (f"{', '.join(backing)} need ~{format_size(need)} for 2 full "
                       "backups" if backing and plan.warn_bytes is None
                       else f"warning below {format_size(need)}")
                msg = (f"⚠️ Low disk: {format_size(free)} free on "
                       f"{d['path']} ({why}). Used by: {', '.join(names)}.")
                logger.warning(msg)
                bot.alert_admins(msg)
            elif verdict == "ok":
                msg = (f"✅ Disk space OK again: {format_size(free)} free on "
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


def startup_prune(server, plan, base, *, window=STARTUP_PRUNE_WINDOW,
                  retry=60, sleep=time.sleep, clock=time.monotonic):
    """Prune at start-up, only if this server's backup disk is low. ``base``
    is the manifest's base full read BEFORE _validate_chain could clear it.
    Retries busy locks for ``window`` seconds. Returns the result or None."""
    cfg = server.config
    if cfg.keep_full <= 0 or not server.retention_enabled:
        return None
    if len(full_backups(cfg.backup_dir, cfg.minecraft_dir.name)) <= cfg.keep_full:
        return None
    try:
        low, free, need = plan.server_status(cfg)
    except OSError as e:
        server.log.warning("Start-up prune: disk check failed: %s", e)
        return None
    if not low:
        return None
    server.log.info("Start-up prune: backup disk low (%s free, ~%s wanted)",
                    format_size(free), format_size(need))
    deadline = clock() + window
    protect = {base} if base else set()
    while True:
        result = None
        if server.backup_lock.acquire(timeout=retry):
            try:
                # Re-checked under the lock: another server's prune may have
                # freed the space while we waited. Unknown -> don't delete.
                try:
                    still_low = plan.server_status(cfg)[0]
                except OSError:
                    still_low = False
                if not still_low:
                    server.log.info("Start-up prune: disk no longer low, "
                                    "nothing to do")
                    return None
                result = server.prune_backups(extra_protect=protect)
            finally:
                server.backup_lock.release()
            if result.get("skipped") != "busy":
                break
        if clock() >= deadline:
            server.log.warning("Start-up prune gave up: backups stayed busy for "
                               "%d min", window // 60)
            return None
        if result is not None:
            sleep(retry)
    if result.get("deleted"):
        server.alert(_pruned_message(server, result))
    return result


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
                      f"{cfg.name} isn't running")
        return None
    if not server.backup_lock.acquire(timeout=lock_wait):
        server.log.warning("Scheduled backup skipped: another backup held the "
                           "lock for %d min", lock_wait // 60)
        server.report("full", False, "the scheduled full backup was skipped: "
                      f"another backup was still running after {lock_wait // 60} min")
        return None
    try:
        free, need = full_backup_room(cfg.backup_dir, cfg.minecraft_dir.name)
        if need is not None and free < need:
            pruned = server.prune_backups()
            if pruned.get("deleted"):
                progress(_pruned_message(server, pruned))
            free, need = full_backup_room(cfg.backup_dir, cfg.minecraft_dir.name)
            if free < need:
                server.log.warning("Scheduled backup skipped: %s free, ~%s needed",
                                   format_size(free), format_size(need))
                server.report(
                    "full", False,
                    f"not enough disk for a full backup: {format_size(free)} "
                    f"free, ~{format_size(need)} needed. Free some space, or set "
                    "backup.keep_full to 1 and restart the bot (it prunes on "
                    "start-up when the disk is low).")
                return None
        try:
            base_before = server.read_manifest_base()
        except Exception:
            base_before = ""      # the prune re-reads, and pauses on it
        server.log.info("Scheduled %s backup starting", cfg.backup_schedule)
        try:
            path = Path(server.run_backup(status_cb=progress))
        except Exception:
            server.log.exception("Scheduled backup failed")
            if not server.backend.is_available():
                # run_backup refuses before its own reporting in this case.
                server.report("full", False, "the scheduled full backup was "
                              f"skipped: {cfg.name} isn't running")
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
