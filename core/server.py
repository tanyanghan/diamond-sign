"""The per-server runtime object.

``Server`` owns a Minecraft server's config, backend, and mutable state (online
players, Bedrock session identities, backup chain state) and orchestrates its
backups and whole-world restore. The two module-private helpers at the bottom
(``_add_world_file_to_zip``, ``_diff_manifest``) are the backup file mechanics
used only by ``Server``.
"""

import json
import logging
import os
import shlex
import shutil
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

from watchdog.observers import Observer

from core.logutil import TagLogAdapter
from core.state import load_achievements, load_deaths, uuid_by_name
from core.presence import reconcile_online
from utils.backup_utils import (
    CHAIN_MARKER_NAME, META_FILES,
    atomic_write_json, backup_tmp_path, build_file_manifest, clean_stale_tmp,
    is_full_name,
    finalize_backup_zip, log_mem, new_chain_id, process_rss_mb, prune_lock,
    run_copy_command, trim_memory, walk_tree, zip_level,
    wait_for_settle,
)
from backends.base import free_space_problem
from utils.config import backup_exclude_names, EDITION_BEDROCK
from utils.mc_versions import describe_version
from utils import restore_core

logger = logging.getLogger("diamondsign")


# ---------------------------------------------------------------------------
# Server runtime object (per-server state)
# ---------------------------------------------------------------------------
class Server:
    """One Minecraft server's runtime: its config, backend, and per-server
    mutable state (online players, session xuids, pending UUID correlation, and
    — added in later sub-steps — backup state). main() builds one of these
    today and will loop over several once multi-server lands; the module-level
    aliases below keep existing call sites working in the meantime.
    """

    def __init__(self, config):
        self.config = config
        self.log = TagLogAdapter(logger, {"tag": config.name})
        self.backend = None  # set in main() after make_backend
        self.watcher = None  # LogWatcher, set when the server is brought up
        self.observer = None  # watchdog Observer, stopped on shutdown
        self.data_dir = config.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Set whenever the running server turns out to be a different build
        # from the one on record. A restore rewrites the binary from a backup,
        # so the answer to "is there a newer version?" changes at a moment the
        # six-hourly poll knows nothing about; the update check waits on this
        # instead of sleeping straight through it.
        self.version_changed = threading.Event()

        self.online_players: set = set()
        self.online_lock = threading.Lock()
        # Serializes reconcile_online passes for this server (an /online and an
        # on_server_start resync may race).
        self.reconcile_lock = threading.Lock()

        # Bedrock identity learning: xuids seen online since the last backup
        # (kept even after a player leaves, so a short session that only triggers
        # a post-leave backup is still attributable). Pruned to the still-online
        # set after each learn attempt. See _maybe_learn_player.
        self.session_xuids: set = set()
        self.session_lock = threading.Lock()

        # name -> uuid, populated by the UUID log line, consumed by the join line.
        self.pending_uuids: dict = {}
        # new name -> old name, from a join under a changed username until the
        # join announcement picks it up.
        self.pending_renames: dict = {}

        # Backup state (per-server). The manifest lives under data/<key>/; the
        # chain marker lives in the world dir (so an offline restore is
        # detectable). incr_timer is the self-rescheduling incremental cycle.
        self.backup_lock = threading.Lock()
        # Held by whatever is stopping/starting/replacing the server process or
        # its directory: /restore, /update_server, a Bedrock /restore_player,
        # /start. Separate from backup_lock so a slow /start can't make a
        # scheduled backup skip, and so /allowlist waits only on these.
        self.lifecycle_lock = threading.Lock()
        self.incr_lock = threading.Lock()      # protects incr_timer
        self.incr_timer: threading.Timer | None = None
        # Files excluded from backups and the change manifest in addition to the
        # chain marker: bot infrastructure that lives in the server directory but
        # isn't server data (e.g. the captured-stdout console.log the bot tails
        # on Bedrock). Matched by basename anywhere in the tree.
        self.backup_exclude_names = frozenset(backup_exclude_names(config))
        self.manifest_path = self._data_path("backup_manifest.json")
        self.version_path = self._data_path("installed_version.json")
        self.chain_marker_path = self.config.minecraft_dir / CHAIN_MARKER_NAME
        # Bedrock per-player restore reads player data from a sidecar embedded in
        # each backup zip (the live LevelDB is locked while the server runs).
        # Dedup state of {player_server_key: sha256} so incrementals only carry
        # players that changed.
        self.player_state_path = self._data_path("bedrock_player_state.json")

        # Admin alerts about this server's backups (bot.py points this at
        # bot.alert_admins). report() tracks failures per capability so a run
        # of failures alerts once, and a later success says so.
        self.alert = lambda msg: None
        self._report_lock = threading.Lock()
        self._report_state: dict = {}
        # Cleared by bot.py when another server shares this backup dir and
        # zip-name prefix: pruning would then see that server's zips as ours.
        self.retention_enabled = True
        # Set ONLY when the marker write after this process's own full
        # failed: that chain's world is the one just zipped, so the next
        # incremental repairs the marker instead of pausing. Cleared by a
        # successful marker write and whenever the world is replaced
        # (restore, update) -- a mismatch then still means "not our world".
        self._marker_repair_chain = ""
        self._marker_repair_world = None

        # Player-facing state (populated by load_state() once the backend is set):
        # the {player_id: name} registry (backend-sourced), plus recorded
        # achievements and deaths keyed by player id.
        self.achievements_path = self._data_path("player_achievements.json")
        self.deaths_path = self._data_path("player_deaths.json")
        self.names: dict = {}
        self.achievements: dict = {}
        self.deaths: dict = {}

    def _data_path(self, filename: str) -> Path:
        """Resolve a per-server state file under data/<key>/."""
        return self.data_dir / filename

    def load_state(self) -> None:
        """Load this server's player registry, achievements, and deaths. Called
        in main() once the backend exists (the name registry is backend-sourced)."""
        self.names = self.backend.load_names()
        self.achievements = load_achievements(self.achievements_path)
        self.deaths = load_deaths(self.deaths_path)

    def player_join(self, name: str) -> None:
        with self.online_lock:
            self.online_players.add(name)

    def player_leave(self, name: str) -> None:
        with self.online_lock:
            self.online_players.discard(name)

    def get_online_players(self) -> list:
        with self.online_lock:
            return sorted(self.online_players)

    def note_active_xuid(self, xuid: str) -> None:
        if xuid:
            with self.session_lock:
                self.session_xuids.add(xuid)

    # --- Backup manifest + chain marker -------------------------------------

    def load_manifest(self) -> tuple:
        """Load backup_manifest.json. Returns (chain_id, base_full, files_dict).

        Returns ("", "", {}) if the manifest is missing or corrupt, which
        effectively means "no chain established — skip incremental backups".
        """
        if self.manifest_path.exists():
            try:
                with open(self.manifest_path) as f:
                    data = json.load(f)
                return (data.get("chain_id", ""),
                        data.get("base_full", ""),
                        data.get("files", {}))
            except Exception:
                self.log.exception("Failed to load backup_manifest.json")
        return "", "", {}

    def read_manifest_base(self) -> str:
        """The current chain's base full, read strictly for retention: "" when
        there is no manifest or it names no chain (both normal), and an
        exception when it exists but can't be read -- pruning must then not
        guess what to protect. (load_manifest returns the same empty answer
        for missing, cleared and corrupt.)"""
        try:
            text = self.manifest_path.read_text()
        except FileNotFoundError:
            return ""
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("backup_manifest.json is not a JSON object")
        return data.get("base_full") or ""

    def load_installed_version(self) -> dict:
        """What server build is installed: ``{source, mc_version, build, ...}``.

        ``{}`` when unknown. /update_server writes this authoritatively (it knows
        exactly what it installed); the startup-log banner only ever fills it
        in for a server that predates the feature.
        """
        if self.version_path.exists():
            try:
                with open(self.version_path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                self.log.exception("Failed to load installed_version.json")
        return {}

    def save_installed_version(self, source: str, mc_version: str,
                               build=None, **extra) -> None:
        """Record what is installed. Called by /update_server after a successful
        swap, so the record is authoritative rather than inferred."""
        record = {"source": source, "mc_version": mc_version, "build": build,
                  "recorded": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "observed": False}
        record.update(extra)
        try:
            atomic_write_json(self.version_path, record, indent=2)
        except OSError:
            self.log.exception("Failed to write installed_version.json")

    def forget_installed_version(self) -> None:
        """Drop the installed-version record.

        Used after a world restore: the restore replaces the server directory
        from a backup, binary included, so whatever was recorded no longer
        describes what is on disk. Clearing it leaves the state honestly
        unknown until the restored server's own startup banner re-establishes
        it, rather than confidently wrong.
        """
        try:
            self.version_path.unlink(missing_ok=True)
        except OSError:
            self.log.warning("Could not clear installed_version.json")

    def record_observed_version(self, parsed: dict) -> None:
        """Record a version read from a startup-log banner.

        The banner is what the server that is ACTUALLY RUNNING printed about
        itself, so it wins over anything previously recorded — including
        what /update_server wrote. That record is only authoritative until
        something else changes the binary underneath it, and a world restore
        does exactly that: a Bedrock backup contains the whole server
        directory, ``bedrock_server`` included, so restoring an older one
        downgrades the server. Refusing to correct the record there left the
        bot certain it was running a version it had just replaced.

        An identical observation is still ignored, since the banner reappears
        on every restart and rewriting the file each time would be noise.
        """
        if not parsed:
            return
        current = self.load_installed_version()
        if (current.get("mc_version") == parsed.get("mc_version")
                and current.get("build") == parsed.get("build")):
            return      # unchanged since the last restart
        flavor = getattr(self.config, "java_flavor", "")
        if (parsed.get("build") is None and flavor
                and self.config.edition != EDITION_BEDROCK
                and parsed.get("source") != flavor):
            # The operator has DECLARED what this server runs, and a build-less
            # line cannot contradict it: "Starting minecraft server version X"
            # is printed by Paper as well as by vanilla, so it identifies the
            # Minecraft version and nothing else. available_update() already
            # treats edition.flavor as the authority over anything the record
            # says; letting the record disagree with it in the meantime only
            # creates a window in which the two answer differently.
            #
            # This is the guard that survives a world restore, which forgets
            # the record entirely -- leaving the check below nothing to
            # compare against just as the ambiguous line arrives.
            return
        if (parsed.get("build") is None and current.get("build") is not None
                and current.get("mc_version") == parsed.get("mc_version")):
            # Paper prints vanilla's "Starting minecraft server version X"
            # line BEFORE its own banner, and the tailer sees one line at a
            # time, so the generic line arrives first. Taking it would record
            # a Paper server as VANILLA for the few milliseconds until the
            # Paper banner corrects it — and a version check landing in
            # that window would poll Mojang instead of Paper, and offer a jar
            # that replaces Paper. A build-less observation is strictly less
            # specific, so it never displaces one carrying a build for the
            # same version. (recover_server_version solves this by reading
            # ahead; the live tailer cannot.)
            return
        if current.get("mc_version"):
            self.log.info("Installed version changed: %s -> %s (the running "
                          "server says so)", describe_version(current),
                          describe_version(parsed))
        record = {"source": parsed.get("source", ""),
                  "mc_version": parsed.get("mc_version", ""),
                  "build": parsed.get("build"),
                  "software": parsed.get("software", ""),
                  "recorded": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  "observed": True}
        try:
            atomic_write_json(self.version_path, record, indent=2)
            self.log.info("Detected server version: %s %s%s",
                          record["software"], record["mc_version"],
                          f" build {record['build']}" if record["build"] else "")
            # What is installed just changed, so whatever the last version
            # check concluded is now stale. Wake it rather than leave the
            # server sitting on a superseded build until the next poll.
            self.version_changed.set()
        except OSError:
            self.log.exception("Failed to write installed_version.json")

    def save_manifest(self, files: dict, chain_id: str, base_full: str) -> None:
        """Write the manifest with the current chain state and file mtimes.
        Atomic: a failed write (a full disk) leaves the previous file whole."""
        atomic_write_json(self.manifest_path, {"chain_id": chain_id,
                                               "base_full": base_full,
                                               "files": files})

    def _world_identity(self):
        """(device, inode) of the world directory: a directory swapped in
        by hand while the bot runs has a different one."""
        try:
            st = os.stat(self.config.minecraft_dir)
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def write_chain_marker(self, chain_id: str) -> bool:
        """Write chain ID to the chain marker (CHAIN_MARKER_NAME) in the world dir.

        This marker file lets the bot detect on startup if the server state
        was replaced while it was offline (e.g., manual restore). If the marker
        doesn't match the manifest's chain_id, the chain is considered invalid.
        Returns False (logged) if it couldn't be written.
        """
        tmp = self.chain_marker_path.with_name(
            self.chain_marker_path.name + ".tmp")
        try:
            tmp.write_text(chain_id)
            os.replace(tmp, self.chain_marker_path)
            self._marker_repair_chain = ""
            return True
        except Exception:
            self.log.exception("Failed to write chain marker")
            try:
                tmp.unlink(missing_ok=True)  # else it lands in the next backup
            except OSError:
                pass
            return False

    # --- Admin alerts about backups -------------------------------------------
    # Consecutive failures before an alert: one failed full or broken chain
    # matters at once; a single failed incremental or copy is often a blip
    # that the next run (minutes later) fixes.
    _REPORT_TRIGGER = {"full": 1, "incremental": 2, "copy": 2, "chain": 1}
    _REPORT_LABEL = {"full": "Full backup", "incremental": "Incremental backups",
                     "copy": "Off-server backup copy", "chain": "Backup chain"}
    _REALERT_SECONDS = 24 * 60 * 60

    def report(self, capability: str, ok: bool, detail: str = "",
               now: float | None = None) -> None:
        """Record a backup outcome. Failures alert once they reach the
        capability's trigger, then at most daily; the next success of the
        SAME capability after an alert sends a recovery message."""
        now = time.time() if now is None else now
        label = self._REPORT_LABEL.get(capability, capability)
        msg = None
        with self._report_lock:
            st = self._report_state.setdefault(
                capability, {"fails": 0, "alerted": False, "last": 0.0})
            if ok:
                if st["alerted"]:
                    msg = f"\u2705 {label} working again."
                st.update(fails=0, alerted=False)
            else:
                st["fails"] += 1
                due = not st["alerted"] or now - st["last"] >= self._REALERT_SECONDS
                if st["fails"] >= self._REPORT_TRIGGER.get(capability, 1) and due:
                    st.update(alerted=True, last=now)
                    msg = f"\u26a0\ufe0f {label} failed: {detail}"
        if msg:
            self.alert(msg)

    def alert_limited(self, key: str, msg: str, now: float | None = None) -> None:
        """Alert, but at most once a day per ``key`` (retention problems that
        recur on every prune)."""
        now = time.time() if now is None else now
        with self._report_lock:
            last = self._report_state.get(("limited", key), 0.0)
            if last and now - last < self._REALERT_SECONDS:
                return
            self._report_state[("limited", key)] = now
        self.alert(msg)

    # --- Retention ---------------------------------------------------------------

    def prune_backups(self, extra_protect=(), verified=(), blocking=False,
                      still_needed=None):
        """Delete full backups beyond ``backup.keep_full`` and the incrementals
        built on them (see restore_core.prune_backups for what is kept).

        Call with ``backup_lock`` held. Returns the prune result dict, or
        ``{"skipped": reason}``. The manifest is re-read here, under the lock:
        a /restore since the caller looked may have moved the current chain."""
        keep = self.config.keep_full
        if keep <= 0:
            return {"skipped": "disabled"}
        if not self.retention_enabled:
            return {"skipped": "name clash"}
        try:
            return self._prune_locked(keep, extra_protect, verified, blocking,
                                      still_needed)
        except Exception as e:
            self.log.exception("Retention failed")
            self.alert_limited("error", f"\u26a0\ufe0f {self.config.name}: old "
                               f"backups couldn't be pruned ({e}).")
            return {"skipped": "error"}

    def _prune_locked(self, keep, extra_protect, verified, blocking,
                      still_needed):
        backup_dir = self.config.backup_dir
        with prune_lock(backup_dir, blocking=blocking) as got:
            if not got:
                return {"skipped": "busy"}
            # Decided under the shared lock: another server's prune of the
            # same disk can't free the space between this check and ours.
            if still_needed is not None and not still_needed():
                return {"skipped": "not needed"}
            try:
                base = self.read_manifest_base()
            except Exception as e:
                self.log.warning("Retention paused: backup_manifest.json "
                                 "unreadable (%s)", e)
                self.alert_limited(
                    "manifest", "\u26a0\ufe0f Old backups are not being pruned: "
                    "backup_manifest.json is unreadable. Delete it and the next "
                    "full backup starts a new chain.")
                return {"skipped": "manifest unreadable"}
            protect = set(extra_protect)
            if base:
                protect.add(base)
            result = restore_core.prune_backups(
                backup_dir, self.config.minecraft_dir.name, keep,
                protect=protect, verified=set(verified),
                log=lambda m: self.log.info("Retention: %s", m))
        for problem in result["problems"]:
            self.log.warning("Retention: %s", problem)
        if result["problems"]:
            # Rate-limited per set of problem kinds, so a standing "corrupt
            # full" notice can't hide a new "couldn't delete".
            kinds = sorted({p.split(":", 1)[0] for p in result["problems"]})
            self.alert_limited("problems:" + ",".join(kinds),
                               f"\u26a0\ufe0f {self.config.name} backup pruning: "
                               + "; ".join(p.split(": ", 1)[-1]
                                           for p in result["problems"]))
        return result

    def read_chain_marker(self) -> str:
        """Read the chain ID from the chain marker; '' if it doesn't exist."""
        try:
            return self.chain_marker_path.read_text().strip()
        except FileNotFoundError:
            return ""
        except Exception:
            self.log.exception("Failed to read chain marker")
            return ""

    # --- Bedrock per-player sidecar / identity learning ---------------------

    def load_player_state(self) -> dict:
        try:
            return json.loads(self.player_state_path.read_text())
        except FileNotFoundError:
            return {}
        except Exception:
            self.log.exception("Failed to read bedrock_player_state.json")
            return {}

    def save_player_state(self, hashes: dict) -> None:
        try:
            atomic_write_json(self.player_state_path, hashes)
        except Exception:
            self.log.exception("Failed to write bedrock_player_state.json")

    def maybe_learn_player(self, sidecar: dict, log) -> None:
        """Bind a player's xuid to their (account-stable) identity uuids by
        process of elimination from a backup's changed-player sidecar.

        The xuid->identity link isn't in the world db, so it's inferred: the
        changed sidecar lists exactly the players whose data changed since the
        last backup, grouped into server keys (each with its MsaId+SelfSignedId).
        If exactly one of those keys is still unattributed AND exactly one xuid
        that was online since the last backup still has no identities, they must
        be the same player — bind them. Handles a lone player (even one who
        already left) and "N online, N-1 already known". Ambiguous cases are
        skipped and retried next backup.

        Lives here (not the backend) because it needs the server's session/online
        state and the name registry; the backend supplies the known-identity
        facts.
        """
        # Changed server keys -> their identity uuids.
        by_key: dict = {}
        for ident, key in sidecar.get("mappings", {}).items():
            by_key.setdefault(key, []).append(ident)
        if not by_key:
            return

        known = self.backend.known_identities()
        unattributed = [k for k, idents in by_key.items()
                        if not any(i in known for i in idents)]

        names = self.backend.load_names()
        with self.session_lock:
            session = list(self.session_xuids)
        unknown_active = [x for x in session if not self.backend.player_identities(x)]

        if len(unattributed) == 1 and len(unknown_active) == 1:
            key = unattributed[0]
            xuid = unknown_active[0]
            name = names.get(xuid, xuid)
            if self.backend.learn_player(name, xuid, by_key[key]):
                log(f"Learned Bedrock identity for {name}")

        # Drop players who have left; keep still-online ones for the next backup.
        online_xuids = {uuid_by_name(n, names) for n in self.get_online_players()}
        online_xuids.discard(None)
        with self.session_lock:
            self.session_xuids.intersection_update(online_xuids)

    def write_player_sidecar(self, zf, ready, full_backup: bool, log):
        """Embed the _players.json sidecar into an open Bedrock backup zip.

        No-op for Java or when there's no snapshot file set. Generates the
        sidecar from the snapshot db files, hash-dedups against the persisted
        state (full backup = baseline/everyone + reset state; incremental =
        changed-only), and never fails the backup — if the amulet libs are
        missing it just logs and skips, so per-player restore is unavailable for
        that zip but the backup is otherwise complete.

        Returns the dedup hashes to commit with ``save_player_state`` ONCE THE
        ZIP IS FINALIZED (None: leave the state alone). Committing earlier let
        a failed zip make later incrementals skip players whose only snapshot
        it held. A full whose sidecar fails returns {} -- reset, so the next
        incremental carries everyone rather than dedup against a baseline no
        kept zip has.
        """
        reset = {} if full_backup else None
        if self.config.edition != EDITION_BEDROCK:
            return None
        if not ready:
            return reset
        try:
            from utils import bedrock_player
        except Exception as e:
            log(f"Player sidecar skipped (amulet libs unavailable: {e})")
            return reset
        db_files = [(p, n) for (p, n) in ready
                    if "/db/" in str(p).replace("\\", "/")]
        if not db_files:
            return reset
        # The build stages a copy of these db files in the backup dir. The
        # sidecar is optional (per-player restore only): without room for the
        # copy, skip it rather than fill the disk mid-backup.
        problem = free_space_problem([self.config.backup_dir],
                                     sum(n for _, n in db_files))
        if problem:
            self.log.warning("Player sidecar skipped: %s", problem)
            log(f"Player sidecar skipped ({problem}): /restore_player can't "
                "use this backup")
            return reset
        try:
            # The build runs in a short-lived SUBPROCESS: the amulet/LevelDB
            # native layer retains memory across in-process open/close cycles
            # (~5.5 GB after 26h of 5-minute backups; three OOM kills landed
            # here), and a child returns its whole address space to the OS on
            # exit. Its temp db copy goes to the backup dir (real disk), not
            # the system tmp — a tmpfs on the deployment host, where staged
            # bytes are RAM taken at the peak-memory moment. RSS logged so
            # any residual growth in the main process stays visible.
            rss_before = process_rss_mb()
            sidecar = bedrock_player.build_sidecar_subprocess(
                db_files, tmp_dir=self.config.backup_dir)
            prev = {} if full_backup else self.load_player_state()
            filtered, new_hashes = bedrock_player.filter_sidecar_changed(sidecar, prev)
            zf.writestr(bedrock_player.SIDECAR_NAME, json.dumps(filtered))
            rss_after = process_rss_mb()
            rss_note = (f", RSS {rss_before:.0f}->{rss_after:.0f} MB"
                        if rss_before and rss_after else "")
            log(f"Player sidecar: {len(filtered['players'])} player(s) "
                f"({len(new_hashes)} total{rss_note})")
            self.maybe_learn_player(filtered, log)
            return new_hashes
        except Exception as e:
            self.log.exception("Player sidecar generation failed")
            log(f"Player sidecar generation failed: {e}")
            return reset

    # --- Full backup --------------------------------------------------------

    def run_backup(self, status_cb=None, offline: bool = False):
        """Run a full server backup.

        Full backup process:
          1. begin_save: freeze the world and flush pending writes
             (Java: save-off + save-all; Bedrock: save hold).
          2. Determine the consistent file set (files_ready):
             - Java returns None -> wait for the filesystem to settle, then zip
               the whole server directory.
             - Bedrock returns [(path, max_bytes), ...] -> zip each file
               truncated to its snapshot length.
          3. end_save: resume normal saving (always, even if zip fails).
          4. Run BACKUP_COPY_CMD if configured (e.g., rsync to remote storage).
          5. Start a new incremental chain: generate a fresh chain ID, rebuild
             the file manifest (mtime baseline), and write the chain marker.

        ``offline=True`` means the caller has CONFIRMED the server process is
        down (e.g. restore_world's probe): the files are quiescent, so the
        save freeze/flush is skipped entirely — its console commands would
        otherwise be typed into the shell prompt now owning the server's pane.

        Returns the published zip's path (its name may differ from the one
        picked at the start: finalize never overwrites a same-second name).
        Every outcome is reported (``report("full", ...)``) for admin alerts.
        """
        try:
            if not self.backend.is_available():
                raise RuntimeError(f"can't reach {self.config.name}'s console "
                                   "(server not running, or its RCON / tmux "
                                   "session isn't set up)")
            self._check_full_backup_room(status_cb)
            path = self._run_backup(status_cb, offline)
        except Exception as e:
            self.report("full", False, str(e))
            raise
        self.report("full", True)
        return path

    def _check_full_backup_room(self, status_cb) -> None:
        """Refuse a full backup that can't fit, BEFORE the world is frozen or
        anything written: filling the disk would make the backup fail anyway,
        and meanwhile the Minecraft server (same disk) couldn't save either.
        Every full goes through here -- /backup, scheduled, pre-restore,
        pre-/post-update -- and their callers already treat a failure as
        "don't go on" (no restore, no update)."""
        from core import retention
        try:
            free, need, basis = retention.full_backup_room(self.config)
        except OSError as e:
            self.log.warning("Backup: couldn't measure free disk space (%s); "
                             "going ahead", e)
            return
        if free < need:
            raise RuntimeError(retention.not_enough_room_message(
                self.config, free, need, basis))

    def _run_backup(self, status_cb, offline):
        backup_dir = self.config.backup_dir

        def status(msg):
            self.log.info("Backup: %s", msg)
            if status_cb:
                status_cb(msg)

        backup_dir.mkdir(parents=True, exist_ok=True)
        clean_stale_tmp(backup_dir, self.config.minecraft_dir.name, log_fn=status)
        log_mem("full:start", status)

        # Step 1: Freeze the world and flush pending writes (edition-specific).
        # A stopped server can't (and needn't) freeze: its files are quiescent.
        if not offline:
            self.backend.begin_save(status)

        mc_dir = self.config.minecraft_dir
        # Uses relative paths inside the zip so the restore tool can extract
        # directly into any target directory.
        dir_name = mc_dir.name
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        final_path = backup_dir / f"{dir_name}_{timestamp}.zip"
        # Built at a unique temp name, then CRC-verified and published — a
        # crash mid-write leaves invisible debris, never a bad .zip.
        tmp_path = backup_tmp_path(final_path)
        player_hashes = None

        try:
            # Step 2: Get the consistent file set to copy. Java returns None (copy
            # the whole settled directory); Bedrock returns snapshot byte-lengths
            # so the walk truncates listed files and skips stale, unlisted db/
            # files.
            if offline:
                # Down server: every file is already consistent at its full
                # length. Synthesize the Bedrock snapshot list from disk so the
                # player sidecar is still embedded; Java (None) zips everything.
                status("Server is stopped — copying the quiescent files directly")
                ready = None
                if self.config.edition == EDITION_BEDROCK:
                    worlds = mc_dir / "worlds"
                    if worlds.is_dir():
                        ready = [(p, p.stat().st_size)
                                 for p in worlds.rglob("*") if p.is_file()] or None
            else:
                ready = self.backend.files_ready(status)
            ready_map = None
            if ready is None:
                if offline:
                    baseline = build_file_manifest(mc_dir, backup_dir,
                                                   self.backup_exclude_names)
                else:
                    # Java: the server may still be flushing to disk after
                    # save-all, so wait for the filesystem to settle first.
                    baseline = wait_for_settle(
                        mc_dir, backup_dir, log_fn=status,
                        exclude_names=self.backup_exclude_names)
            else:
                ready_map = {str(p.relative_to(mc_dir)).replace("\\", "/"): n
                             for p, n in ready}
                baseline = _snapshot_manifest(
                    build_file_manifest(mc_dir, backup_dir,
                                        self.backup_exclude_names),
                    ready_map, mc_dir)

            status(f"Zipping {mc_dir} ...")
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                # (walk_tree leaves out the backup directory if it's inside
                # the server dir.)
                for dp, filenames in walk_tree(mc_dir, backup_dir):
                    for fn in filenames:
                        # Chain marker, backup-format entries (META_FILES — the
                        # sidecar/meta/deletions the bot writes into the zip
                        # itself), and bot infrastructure are not server data.
                        # Skipping META_FILES avoids a "Duplicate name" if a copy
                        # lingers in the world dir (e.g. from a restore extraction).
                        if fn == CHAIN_MARKER_NAME \
                                or fn in META_FILES \
                                or fn in self.backup_exclude_names:
                            continue
                        fp = dp / fn
                        rel = str(fp.relative_to(mc_dir)).replace("\\", "/")
                        _add_world_file_to_zip(zf, fp, rel, ready_map)
                # Bedrock: embed the full player-data sidecar (baseline).
                player_hashes = self.write_player_sidecar(
                    zf, ready, full_backup=True, log=status)
            # Isolates the raw file-write loop + sidecar from what follows
            # (CRC verify, offsite copy) — a jump here vs. later localizes
            # which phase grew.
            log_mem("full:zipped", status)
            # The published name may differ (same-second clash): use it.
            final_path = finalize_backup_zip(tmp_path, final_path, log_fn=status)
            # CRC-verifying a Bedrock zip (many small entries) was found to
            # leave native allocator memory behind that Python's GC can't
            # reach (log_mem's object count already returns to baseline —
            # this is glibc arena growth, not a reference leak). Ask for it
            # back right where it was created.
            trim_memory(status)
            log_mem("full:finalized", status)
            size_mb = final_path.stat().st_size / (1024 * 1024)
            status(f"Backup saved: {final_path.name} ({size_mb:.1f} MB)")
        except BaseException:
            tmp_path.unlink(missing_ok=True)  # don't leave GBs of debris
            raise
        finally:
            # Step 3: Always resume normal saving, even if zip fails (unless
            # nothing was frozen — offline skipped begin_save, and a `save
            # resume` would be typed into the pane's shell prompt).
            if not offline:
                self.backend.end_save(status)

        # Step 4: Copy off-server if configured (e.g., rsync to NAS/cloud).
        # Started here, finished in the background: see _copy_off_server.
        _copy_off_server(self, final_path, status)

        # Step 5: Start a new incremental chain
        # Every full backup starts a fresh chain. The manifest records the mtime
        # of every file, which becomes the baseline for detecting changes in
        # subsequent incremental backups. That baseline was taken in step 2,
        # while saving was still frozen and before zipping: building it here,
        # after save-on and the copy command, recorded writes the zip never
        # held as backed up, and the next incremental skipped them. The chain
        # marker is written to the
        # server directory so the bot can detect if the server state is replaced
        # while it's offline.
        # INVARIANT: chain state only advances after finalize_backup_zip
        # verified and renamed the zip. A crash before that leaves the old
        # chain intact, so nothing ever references a backup that doesn't
        # (verifiably) exist. Do not reorder.
        try:
            chain_id = new_chain_id(backup_dir)
            self.save_manifest(baseline, chain_id=chain_id,
                               base_full=final_path.name)
            # Dedup state only once the new chain is the live one: with the
            # manifest unsaved, incrementals continue the OLD chain and must
            # not skip players whose only copy is in this standalone full.
            if player_hashes is not None:
                self.save_player_state(player_hashes)
            if self.write_chain_marker(chain_id):
                self.log.info("Backup: new chain %s established (base: %s)",
                              chain_id, final_path.name)
                self.report("chain", True)
            else:
                self._marker_repair_chain = chain_id
                self._marker_repair_world = self._world_identity()
                self.report("chain", False, "couldn't write the chain marker "
                            "after a full backup (incrementals carry on; it is "
                            "rewritten on the next one)")
        except Exception as e:
            self.log.exception("Failed to reset incremental manifest after full backup")
            self.report("chain", False, f"couldn't record the new backup chain "
                        f"({e}) -- incrementals won't run until a full backup "
                        "succeeds")

        return str(final_path)

    def _report_copy(self, ok, path) -> None:
        """Report an off-server copy outcome (None: no copy configured)."""
        if ok is not None:
            self.report("copy", ok, f"backup.copy_cmd failed for {path.name} "
                        "(see the bot log)")

    # --- Incremental backup -------------------------------------------------

    def run_incremental_backup(self) -> str | None:
        """Run an incremental backup of changed files. Returns zip path or None.

        Incremental backup process:
          1. Load the manifest to get the current chain_id and file mtime
             baseline.
          2. Walk the server directory and compare mtimes to detect changes.
          3. If changes found: RCON save-off/save-all to flush world data, then
             re-scan to capture any newly flushed changes.
          4. Zip only the changed/added files, plus _deletions.json and
             _meta.json.
          5. Update the manifest with the new file mtimes (same chain_id).
          6. RCON save-on to re-enable auto-save.
          7. Run BACKUP_COPY_CMD if configured.

        Returns None if: no chain established, no changes detected, another
        backup is in progress, or the backup fails.
        """
        backup_dir = self.config.backup_dir

        if not self.backup_lock.acquire(blocking=False):
            self.log.info("Incremental backup skipped: another backup is in progress")
            return None

        tmp_path = None
        try:
            mc_dir = self.config.minecraft_dir
            marker_ok = True
            chain_id, base_full, old_files = self.load_manifest()

            # A chain must be established (by a full backup or restore) before
            # incremental backups can run. Without a chain, we don't know which
            # full backup these incrementals belong to.
            if not chain_id:
                self.log.warning("Incremental backup skipped: no chain established. "
                               "Run a full backup first.")
                self.report("chain", False, "incremental backups are skipped: no "
                            "backup chain established -- run /backup")
                return None
            # The world must still be the one this chain describes. Start-up
            # clears a mismatched manifest, but on a full disk that clear can
            # fail -- extending the old chain then would mix two worlds.
            marker = self.read_chain_marker()
            if marker != chain_id and chain_id == self._marker_repair_chain \
                    and self._world_identity() == self._marker_repair_world:
                self.log.info("Incremental backup: rewriting the chain marker "
                              "for chain %s", chain_id)
                # Our own world either way, so the incremental goes ahead; but
                # the chain only counts as recovered once the marker is down
                # (a restart would otherwise still see the stale one).
                marker_ok = self.write_chain_marker(chain_id)
                marker = chain_id
            if marker != chain_id:
                self.log.warning("Incremental backup skipped: chain marker %s "
                                 "doesn't match manifest chain %s",
                                 marker or "(missing)", chain_id)
                self.report("chain", False, "incremental backups are skipped: the "
                            "world no longer matches the backup chain -- run /backup")
                return None
            if not is_full_name(base_full, mc_dir.name) \
                    or not (backup_dir / base_full).is_file():
                self.log.warning("Incremental backup skipped: the chain's full "
                                 "backup %s is missing", base_full or "(none)")
                self.report("chain", False, "incremental backups are skipped: the "
                            f"chain's full backup {base_full or '(none)'} is missing "
                            "-- run /backup")
                return None
            if marker_ok:
                self.report("chain", True)
            else:
                self.report("chain", False, "couldn't rewrite the chain marker "
                            "(incremental backups carry on)")

            # First pass: quick scan to see if anything changed at all
            new_manifest = build_file_manifest(mc_dir, backup_dir,
                                               self.backup_exclude_names)

            changed, deleted = _diff_manifest(old_files, new_manifest)
            if not changed and not deleted:
                self.log.info("Incremental backup: no changes detected, skipping")
                return None

            self.log.info("Incremental backup: %d changed/added, %d deleted",
                         len(changed), len(deleted))

            if not self.backend.is_available():
                self.log.warning("Incremental backup skipped: server backend not available")
                return None

            # Room for it? The changed files' full (uncompressed) sizes are an
            # upper bound on the zip. Checked before the world is frozen.
            est = 0
            for rel in changed:
                try:
                    est += (mc_dir / rel).stat().st_size
                except OSError:
                    pass
            problem = free_space_problem([backup_dir], int(1.1 * est))
            if problem:
                self.log.warning("Incremental backup skipped: %s", problem)
                self.report("incremental", False, f"skipped: {problem} "
                            f"(~{est / 1024 ** 2:.0f} MB of changes to back up)")
                return None

            backup_dir.mkdir(parents=True, exist_ok=True)
            inc_log = lambda msg: self.log.info("Incremental backup: %s", msg)
            clean_stale_tmp(backup_dir, mc_dir.name, log_fn=inc_log)

            # Freeze the world state and flush pending writes (edition-specific)
            # — ensures we zip consistent file state, not partially-written files.
            self.backend.begin_save(inc_log)

            try:
                # Determine the consistent file set, then re-scan to capture any
                # changes flushed by the save before computing the final diff.
                ready = self.backend.files_ready(inc_log)
                if ready is None:
                    # Java: the server may still be flushing after the save, so
                    # wait for the filesystem to settle before diffing.
                    new_manifest = wait_for_settle(mc_dir, backup_dir, log_fn=inc_log,
                                                   exclude_names=self.backup_exclude_names)
                    ready_map = None
                else:
                    # Bedrock: snapshot lengths are authoritative; no settle needed.
                    ready_map = {str(p.relative_to(mc_dir)).replace("\\", "/"): n
                                 for p, n in ready}
                    new_manifest = _snapshot_manifest(
                        build_file_manifest(mc_dir, backup_dir,
                                            self.backup_exclude_names),
                        ready_map, mc_dir)
                changed, deleted = _diff_manifest(old_files, new_manifest)

                # Build the incremental zip with chain ID in the filename.
                # Built at a temp name, then CRC-verified and published:
                # the 20260711_181302 incident was a bot killed mid-write here
                # (during the sidecar), leaving a truncated .zip that silently
                # poisoned the chain until a restore hit it days later.
                dir_name = mc_dir.name
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                zip_name = f"{dir_name}_incr_{chain_id}_{timestamp}"
                zip_path = backup_dir / f"{zip_name}.zip"
                tmp_path = backup_tmp_path(zip_path)

                with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                    # Add changed/added files. On Bedrock, listed files are
                    # truncated to their snapshot length and stale unlisted db/
                    # files skipped.
                    for rel_path in changed:
                        full_path = mc_dir / rel_path
                        if not full_path.exists():
                            continue
                        _add_world_file_to_zip(zf, full_path, rel_path, ready_map)
                    # Record deleted files so restore can remove them too
                    if deleted:
                        zf.writestr("_deletions.json", json.dumps(deleted, indent=2))
                    # Embed chain metadata so restore.py can discover this
                    # incremental's chain membership without external state
                    zf.writestr("_meta.json", json.dumps({
                        "chain_id": chain_id, "base_full": base_full}))
                    # Bedrock: embed the changed-only player-data sidecar.
                    player_hashes = self.write_player_sidecar(
                        zf, ready, full_backup=False, log=inc_log)

                zip_path = finalize_backup_zip(tmp_path, zip_path, log_fn=inc_log)
                tmp_path = None
                # Same trim as the full-backup path, for consistency — the
                # incremental zips verified here were small in the
                # investigation and showed little cost, but this keeps both
                # paths uniform rather than special-casing one of them.
                trim_memory(inc_log)
                size_mb = zip_path.stat().st_size / (1024 * 1024)
                self.log.info("Incremental backup saved: %s (%.1f MB, %d files)",
                            zip_path.name, size_mb, len(changed))

                # Update the manifest: same chain, but new mtime baseline.
                # INVARIANT: the manifest only advances after finalize verified
                # and renamed the zip. A crash/verification failure before this
                # line leaves the old baseline, so the NEXT incremental
                # re-captures everything this one held (a superset) — a lost or
                # discarded incremental self-heals instead of leaving a hole in
                # the chain. Do not reorder.
                try:
                    self.save_manifest(new_manifest, chain_id=chain_id,
                                       base_full=base_full)
                except BaseException:
                    # Withdraw the zip: the next incremental diffs against the
                    # old baseline, so it re-captures everything this one held.
                    # Kept, this zip would record a file the next one couldn't
                    # see deleted -- a restore past it would resurrect it.
                    zip_path.unlink(missing_ok=True)
                    raise
                # Dedup state only once the zip and its baseline are committed.
                if player_hashes is not None:
                    self.save_player_state(player_hashes)
                self.report("incremental", True)

            finally:
                # Always resume normal saving
                self.backend.end_save(inc_log)

            # Checkpoint online-time stats so a crash loses at most one interval
            # of in-progress playtime (no-op on Java).
            self.backend.checkpoint_open_sessions()

            # Copy off-server if configured (in the background, outside
            # backup_lock: see _copy_off_server).
            _copy_off_server(
                self, zip_path,
                lambda msg: self.log.info("Incremental backup: %s", msg))
            log_mem("incr:done", inc_log)

            return str(zip_path)

        except Exception as e:
            self.log.exception("Incremental backup failed")
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            self.report("incremental", False, str(e) or type(e).__name__)
            return None
        finally:
            self.backup_lock.release()

    # --- Incremental backup cycle (player-activity-driven) ------------------
    # Uses a threading.Timer to run incremental backups at regular intervals
    # while players are online. The cycle starts when the first player joins
    # and stops when the last player leaves.

    def _incremental_cycle(self):
        """Run one incremental backup, then reschedule if the cycle is still
        active.

        The cycle is stopped by a parsed leave line, so a missed one (e.g. a
        server update changing the log format) would leave it running forever.
        Ask the server who is actually online first: reconcile_online stops the
        cycle itself (with a final backup) when nobody is. Java only — Bedrock's
        query types ``list`` into the console. A failed query (None) changes
        nothing."""
        try:
            if (self.config.edition != EDITION_BEDROCK
                    and reconcile_online(self, reason="incremental cycle") == []):
                return
            self.run_incremental_backup()
        finally:
            with self.incr_lock:
                if self.incr_timer is not None:  # cycle still active (not stopped)
                    self.incr_timer = threading.Timer(
                        self.config.incremental_interval_minutes * 60,
                        self._incremental_cycle)
                    self.incr_timer.daemon = True
                    self.incr_timer.start()

    def start_incremental_cycle(self):
        """Start the incremental backup cycle if not already running.

        Called when the first player joins the server.
        """
        if not self.config.incremental_enabled:
            return
        with self.incr_lock:
            if self.incr_timer is not None:
                return  # already running
            self.log.info("Incremental backup cycle started (every %d min)",
                        self.config.incremental_interval_minutes)
            self.incr_timer = threading.Timer(
                self.config.incremental_interval_minutes * 60,
                self._incremental_cycle)
            self.incr_timer.daemon = True
            self.incr_timer.start()

    def stop_incremental_cycle(self, final: bool = False):
        """Stop the incremental backup cycle.

        Called when the last player leaves the server.
        If final=True, runs one last incremental backup to capture any remaining
        changes from the play session.
        """
        if not self.config.incremental_enabled:
            return
        with self.incr_lock:
            if self.incr_timer is None:
                return
            self.incr_timer.cancel()
            self.incr_timer = None
        self.log.info("Incremental backup cycle stopped")
        if final:
            self.log.info("Running final incremental backup before stop")
            threading.Thread(target=self.run_incremental_backup, daemon=True).start()

    def reattach_log_watch(self,
                           why: str = "server dir was replaced") -> None:
        """Re-establish the log-directory watch after a restore replaced the
        server directory. A world restore wipes minecraft_dir, which for Java
        deletes the logs/ dir that inotify was watching — so the observer keeps
        watching the now-gone directory and never sees the new latest.log (join/
        leave, save-off/save-all confirmations, RCON readiness all go unseen).
        Point a fresh observer at the recreated log dir and re-seek the watcher.
        Bedrock tails console.log at the server root (not wiped), so this is a
        no-op there in practice, but it's safe to call for either edition."""
        if self.watcher is None:
            return
        log_dir = self.config.log_path.parent
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            self.watcher.reset()  # re-seek to the (new) latest.log
            observer = Observer()
            observer.schedule(self.watcher, path=str(log_dir), recursive=False)
            observer.start()
            old = self.observer
            self.observer = observer
            if old is not None:
                old.stop()
                old.join()
            self.log.info("Re-attached log watch on %s (%s)", log_dir, why)
        except Exception:
            self.log.exception("Failed to re-attach log watch after restore")

    # --- Whole-world restore (stop -> replace -> restart) -------------------

    def _prepare_relaunch_cwd(self, staged: bool) -> None:
        """Point the console pane's shell at the server dir before relaunch.

        Only needed after a staged swap. ``mux.start_cmd`` is a static config
        string: the generated Bedrock default and the documented Java example
        both begin ``cd <minecraft_dir> &&``, which re-resolves by PATH and so
        is unaffected by the swap. But a hand-written start_cmd WITHOUT a
        ``cd`` relies on the pane shell's working directory — and the swap
        replaced that directory's inode, so the shell is still sitting in the
        renamed-aside old world and would relaunch the PRE-RESTORE server,
        silently. An explicit ``cd`` costs nothing and is a no-op when
        start_cmd already does it.

        Safe to inject: the server is confirmed stopped by the time this runs,
        so a shell owns the pane, and ``mux.send`` refuses control characters.
        """
        if not staged:
            return
        mux = getattr(self.backend, "_mux", None)
        if mux is None:
            return
        try:
            mux.send(f"cd {shlex.quote(self.config.minecraft_dir.as_posix())}")
        except Exception:
            self.log.warning("Could not reset the console pane's working "
                             "directory before relaunch (continuing)")

    def _discard_old_world(self, old_world):
        """Delete the pre-restore world a staged swap kept aside.

        Only called once the server is confirmed back up: until then that
        directory is the way back from a restored world that won't boot.
        Returns None so the caller can clear its handle in one step.
        """
        if old_world is None:
            return None
        try:
            shutil.rmtree(old_world, ignore_errors=True)
            self.log.info("Removed the pre-restore world %s", old_world.name)
        except Exception:
            self.log.warning("Could not remove %s (harmless — delete by hand)",
                             old_world)
        return None

    def restore_world(self, chain: dict, point_idx: int, *, say) -> None:
        """Restore the whole world to a chosen backup point: warn players,
        (optionally) take a pre-restore backup, stop the server, replace its
        files with the restored chain, then relaunch. Assumes the caller holds
        ``backup_lock``. ``say`` reports progress to the chat.

        Fail-safes: every zip the restore needs is CRC-verified (and the disk
        space estimated) BEFORE the server is stopped or any world file
        touched. If the world was replaced but the restore still failed, the
        server is left STOPPED — the world on disk is incomplete, and bringing
        it up would let players onto (and BDS write into) a broken state — and
        the chain manifest is invalidated so no incrementals are taken against
        a world that doesn't match it. Only when the restore succeeded does
        the ``finally`` retry an unconfirmed relaunch. Nothing is relaunched
        unless we confirmed the server was fully down, so a stuck stop can't
        cause a double start.
        """
        backend = self.backend
        warn = self.config.restore_warning_seconds
        mc_dir = self.config.minecraft_dir
        down = safe_abort = restored = relaunched = False
        staging = old_world = summary = None

        # Prefer the STAGED path: extract into a sibling directory while the
        # server is still UP, then stop, swap it in with two renames, start.
        # Downtime becomes the swap rather than the extraction, and the live
        # world stays untouched until that swap. Fall back to the in-place
        # wipe+extract when the layout can't support a rename swap — that
        # only costs downtime, whereas a swap on an unsuitable layout can
        # orphan the backup dir or silently change directory permissions.
        stage, why = restore_core.can_stage_swap(mc_dir, self.config.backup_dir)
        if stage:
            staging = mc_dir.parent / f"{mc_dir.name}.restore-staging"
        else:
            self.log.info("World restore: staged swap unavailable (%s) — "
                          "using the in-place path", why)
        try:
            # 0. Pre-flight. check_disk_space is cheap (it reads zip central
            #    directories, no data) and runs either way, against whichever
            #    directory the world is actually written into.
            #
            #    The CRC pass is NOT cheap — ~50s for an 8.4 GB / 84-zip
            #    chain — and is only needed on the in-place path, where it
            #    must fail BEFORE the wipe. On the staged path the extraction
            #    itself CRC-verifies (zipfile raises BadZipFile: Bad CRC-32)
            #    and does so before anything is touched, so validating up
            #    front would decompress the whole chain a second time for no
            #    extra safety.
            restore_core.check_disk_space(
                chain, point_idx, staging or mc_dir,
                self.config.backup_dir, True, say)
            if not stage:
                n_files = 1 + (0 if point_idx == -1 else point_idx + 1)
                say(f"Validating {n_files} backup file(s)...")
                problems = restore_core.validate_chain_files(chain, point_idx)
                if problems:
                    say("Restore aborted — corrupt backup file(s), the "
                        "server and world were not touched:\n  "
                        + "\n  ".join(problems))
                    return

            # 0.5. Establish whether the server process is actually running
            #    BEFORE any console injection. If a previous stop hung and the
            #    admin killed the server by hand, its mux pane is a shell
            #    prompt — `say`/`stop`/`save` lines injected now would run as
            #    SHELL commands. Confirmed down means: skip the warning and the
            #    stop, take any pre-restore backup offline, and restore
            #    directly. False/None (running/unknown) keeps the normal path.
            already_down = backend.probe_stopped(timeout=10) is True
            if already_down:
                say("Server is already stopped — restoring directly.")

            # 1. Optional pre-restore backup of the CURRENT world. This runs
            #    BEFORE the staged extraction on purpose: both it and
            #    restore_chain write the shared backup_manifest.json, and the
            #    restore's write has to land last or the manifest would
            #    describe the pre-restore chain while the world on disk is the
            #    restored one.
            if self.config.pre_restore_backup:
                say("Taking a pre-restore backup of the current world...")
                try:
                    self.run_backup(status_cb=say, offline=already_down)
                except Exception as e:
                    say(f"Pre-restore backup failed, aborting restore: {e}")
                    return
                # That backup used disk space the pre-flight counted as free.
                restore_core.check_disk_space(
                    chain, point_idx, staging or mc_dir,
                    self.config.backup_dir, True, say)

            # 2. Staged extraction, with the server still serving players.
            #    A failure here cannot hurt the live world: nothing has been
            #    stopped or touched, so the handlers below just report it and
            #    leave everything running.
            if stage:
                say("Preparing the restored world (server still running)...")
                shutil.rmtree(staging, ignore_errors=True)
                staging.mkdir(parents=True)
                summary = restore_core.restore_chain(
                    chain, point_idx, staging,
                    backup_dir=self.config.backup_dir,
                    exclude_names=self.backup_exclude_names,
                    copy_cmd=self.config.backup_copy_cmd,
                    manifest_path=self.manifest_path,
                    preserve_names=self.backup_exclude_names,
                    log_fn=say, preflight_done=True)

            # 3. In-game warning + countdown — best-effort, and only when the
            #    server is actually running (is_online, not is_available: a
            #    down server can't be broadcast to, and a failed broadcast must
            #    never abort the restore). Deliberately immediately before the
            #    stop so the countdown means what it says — it used to run
            #    before a pre-restore backup that can take minutes.
            if warn > 0 and not already_down and backend.is_online():
                try:
                    backend.broadcast(f"Server restoring in {warn}s — you will "
                                      "be disconnected. Reconnect shortly.")
                    self.log.info("World restore: warned players, %ds countdown",
                                  warn)
                    time.sleep(warn)
                    backend.broadcast("Restoring now — disconnecting...")
                except Exception:
                    self.log.warning("World restore: in-game warning failed "
                                     "(continuing)")

            # 4. Stop and confirm the server is fully down.
            if already_down:
                down = True
            else:
                say("Stopping the server...")
                backend.stop_server(say)
                if not backend.wait_until_stopped(timeout=120):
                    # BDS is known to occasionally hang during shutdown: it
                    # acknowledges `stop` ("Stopping server...") and never
                    # exits. The world is about to be replaced anyway, so
                    # escalate the way an admin would — Ctrl-C on its
                    # console — instead of leaving a wedged process behind.
                    say("Server did not shut down in time — interrupting it "
                        "(Ctrl-C)...")
                    if not backend.force_stop(say):
                        say("Server still did not shut down — aborting. It "
                            "was not relaunched (avoiding a double start); "
                            "check it manually.")
                        return
                    say("Server exited after interrupt")
                down = True

            # 5. Put the restored world in place. Staged: two renames, about
            #    as long as it takes to say it. In-place: the wipe+extract
            #    that used to define the outage.
            # A pending marker repair (e.g. the pre-restore backup's marker
            # write failed) describes the world being replaced right now.
            self._marker_repair_chain = ""
            if stage:
                say("Swapping in the restored world...")
                old_world = restore_core.swap_in_staging(
                    staging, mc_dir, self.backup_exclude_names, say)
                staging = None  # consumed by the rename
            else:
                say("Restoring world files...")
                summary = restore_core.restore_chain(
                    chain, point_idx, mc_dir,
                    backup_dir=self.config.backup_dir,
                    exclude_names=self.backup_exclude_names,
                    copy_cmd=self.config.backup_copy_cmd,
                    manifest_path=self.manifest_path,
                    preserve_names=self.backup_exclude_names,
                    log_fn=say, preflight_done=True)
            restored = True
            # Both paths replaced the server directory contents (the staged
            # path replaced the directory itself), so the log watcher is
            # still bound to the old inode. Rebind BEFORE relaunching:
            # Bedrock waits for "Server started." in console.log and Java
            # for "RCON running on" in latest.log, and a watcher pointing at
            # the replaced directory sees neither -- the server comes up and
            # the bot retries anyway, typing its start command into a live
            # console. It is rebound again after the relaunch, when Java has
            # rotated a fresh latest.log into place.
            self.reattach_log_watch()
            # The restore replaced the server directory from a backup,
            # binary included, so any recorded version now describes the
            # build that WAS installed. Forget it; the restored server's
            # own startup banner re-establishes it within seconds.
            self.forget_installed_version()

            # 6. Relaunch and confirm ready.
            say("Restarting the server...")
            self._prepare_relaunch_cwd(stage)
            if backend.relaunch(say):
                relaunched = True
                # The server dir was replaced (wiped in place, or swapped for
                # a new inode); rebind the log watcher before reconciling.
                self.reattach_log_watch()
                reconcile_online(self, reason="after world restore")
                old_world = self._discard_old_world(old_world)
                chain_note = (f" New chain {summary['chain_id']}."
                              if summary and summary.get("chain_id") else "")
                say(f"World restore complete.{chain_note}")
            else:
                say("Restore applied but relaunch was not confirmed. Start the "
                    f"server manually:\n  {self.config.mux_start_cmd}")
        except restore_core.PreflightError as e:
            # Refused before any world file was touched (corrupt zip, disk
            # space): the world is coherent, so the finally may bring the
            # server back up and the chain stays valid.
            safe_abort = True
            say(f"World restore aborted (world untouched): {e}")
        except restore_core.SwapError as e:
            self.log.exception("World restore swap failed")
            say(f"World restore failed during the swap: {e}")
            safe_abort = e.world_intact
            if e.world_intact:
                # The live world is the ORIGINAL one again, but the staged
                # extraction already advanced the shared manifest to the new
                # chain. Invalidate it so no incremental extends a chain the
                # world on disk doesn't match.
                self.save_manifest({}, chain_id="", base_full="")
                say("Incremental backups are suspended until the next full "
                    "backup (/backup) — the world no longer matches the "
                    "backup chain.")
        except Exception as e:
            self.log.exception("World restore failed")
            say(f"World restore failed: {e}")
            if down and not restored:
                # The wipe may have happened: the world on disk no longer
                # matches the chain manifest. Invalidate it (same mechanism as
                # the startup marker check) so no incremental extends a chain
                # that doesn't describe reality.
                self.save_manifest({}, chain_id="", base_full="")
                say("Incremental backups are suspended until the next full "
                    "backup (/backup) — the world no longer matches the "
                    "backup chain.")
        finally:
            # A half-built staging tree is never useful; drop it so a failed
            # restore doesn't leave a world-sized directory behind.
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            if down and not relaunched:
                if restored or safe_abort:
                    # The world is coherent (restore succeeded but the
                    # relaunch wasn't confirmed, or an abort never touched
                    # it) — try once more before leaving it to the admin.
                    say("Bringing the server back up...")
                    self._prepare_relaunch_cwd(stage)
                    if backend.relaunch(say):
                        self.reattach_log_watch()
                        reconcile_online(self, reason="after world restore")
                        old_world = self._discard_old_world(old_world)
                    else:
                        say("Could not relaunch. Start the server manually:\n  "
                            f"{self.config.mux_start_cmd}")
                else:
                    # Restore FAILED after the server came down: the world on
                    # disk is incomplete. Deliberately do NOT bring the server
                    # back up — players would join (and BDS write into) a
                    # broken world. The admin decides: fix and /restore again,
                    # or /start to accept the partial state.
                    say("⚠️ The server was left STOPPED: the world on disk "
                        "is incomplete. Fix the problem and run /restore "
                        "again, or /start to bring it up anyway.")
            if old_world is not None:
                # Kept on purpose: the swap happened but the server never
                # confirmed a restart, so the previous world is the way back.
                say(f"Previous world kept at {old_world.name} — delete it "
                    "once the restored world is confirmed good.")



# One off-server copy at a time, across all servers.
_copy_lock = threading.Lock()


def _copy_off_server(server, path: Path, log_fn) -> None:
    """Run ``backup.copy_cmd`` for a published backup, in the background.

    Callers hold ``backup_lock``, and the copy can take minutes (it is allowed
    ten): run inline, an upload of a full backup made every incremental due in
    that time skip, and held up whatever was waiting on the backup (a restore,
    an update). The zip is already published and verified, so nothing that
    follows depends on the copy. Copies are serialised (``_copy_lock``) so two
    never upload at once; the outcome is reported exactly as before
    (``report("copy", ...)``).
    """
    cmd = server.config.backup_copy_cmd
    if not cmd:
        return

    def work():
        try:
            with _copy_lock:
                ok = run_copy_command(path, cmd, log_fn=log_fn)
            server._report_copy(ok, path)
        except Exception:
            server.log.exception("Off-server copy of %s failed", path.name)
            server._report_copy(False, path)

    threading.Thread(target=work, daemon=True, name="backup-copy").start()


def _add_world_file_to_zip(zf, fp: Path, rel: str, ready_map: dict | None) -> None:
    """Add ``fp`` to the zip under ``rel``, honouring an optional snapshot map.

    ``ready_map`` is None for Java (copy the file whole). For Bedrock it maps a
    relative path to the byte length reported by ``save query``:
      - listed file  -> copied truncated to that length (the consistent snapshot;
        Bedrock keeps appending past it),
      - unlisted file under a world ``db/`` directory -> skipped (a stale LevelDB
        fragment not part of the snapshot),
      - anything else (server.properties, packs, level.dat, ...) -> copied whole.
    """
    if ready_map is not None:
        if rel in ready_map:
            # Truncate to the snapshot length. Build the entry from the file so
            # its mode/mtime are preserved (writestr with a bare name drops the
            # Unix mode, which restore needs e.g. for executables).
            zi = zipfile.ZipInfo.from_file(fp, rel)
            zi.compress_type = zipfile.ZIP_DEFLATED
            with open(fp, "rb") as src:
                zf.writestr(zi, src.read(ready_map[rel]),
                            compresslevel=zip_level(rel))
            return
        if "/db/" in rel:
            return
    # Already-compressed formats (region files, LevelDB tables, jars) get the
    # cheapest deflate level: see utils.backup_utils.zip_level.
    zf.write(fp, rel, compresslevel=zip_level(rel))


# ---------------------------------------------------------------------------
# 7e. Incremental Backup
# ---------------------------------------------------------------------------
# Incremental backups capture only files that changed since the last backup
# (full or incremental). They are triggered automatically while players are
# online, on a configurable interval (config.incremental_interval_minutes).
#
# How change detection works:
#   - The manifest (backup_manifest.json) stores {relative_path: mtime} for
#     every file in the server directory at the time of the last backup.
#   - Before each incremental, we walk the server directory again and compare
#     mtimes against the manifest. Files with different mtimes or new files
#     are "changed"; files in the manifest but missing from disk are "deleted".
#   - Only changed/added files are zipped. Deleted paths are recorded in a
#     _deletions.json file inside the zip.
#
# Each incremental zip also contains _meta.json with the chain_id and
# base_full filename, making it self-describing for the restore tool.
#
# The incremental cycle is player-activity-driven:
#   - Starts when the first player joins the server
#   - Runs every config.incremental_interval_minutes while players are online
#   - Stops when the last player leaves (with one final backup)
# ---------------------------------------------------------------------------

# Manifest value for a file whose zipped copy may not match what is on disk.
# Never equal to a real mtime, so the next backup copies the file again.
_RECOPY = -1.0


def _snapshot_manifest(files: dict, ready_map: dict | None, mc_dir: Path) -> dict:
    """Make a Bedrock manifest record what the zip holds, not what is on disk.

    The manifest is built from a directory walk after ``save query``, but BDS
    keeps writing past its snapshot: listed files are zipped truncated to their
    snapshot length, and unlisted db/ files (compaction output not yet in the
    snapshot) are not zipped at all. Recording their live mtimes marked data as
    backed up that never was: the next backup saw "unchanged" and skipped it,
    leaving restore points whose LevelDB MANIFEST names tables the chain never
    stored (the 2026-11-17 19:17:54 restore lost 5 of 7 players this way).

    - listed ``db/*.ldb`` at its full length: keep the mtime (tables are
      immutable once written, so the zipped copy is the whole file),
    - any other listed file (MANIFEST, .log, CURRENT, level.dat, ...):
      ``_RECOPY``, as later writes can't be detected from a post-snapshot mtime,
    - unlisted ``db/`` file: omitted, so it counts as new once it is listed,
    - everything else: unchanged.

    Java (``ready_map`` None) is returned unchanged.
    """
    if ready_map is None:
        return files
    out = {}
    for rel, mtime in files.items():
        if rel in ready_map:
            full = False
            if "/db/" in rel and rel.endswith(".ldb"):
                try:
                    full = (mc_dir / rel).stat().st_size == ready_map[rel]
                except OSError:
                    pass
            out[rel] = mtime if full else _RECOPY
        elif "/db/" not in rel:
            out[rel] = mtime
    return out


def _diff_manifest(old: dict, new: dict) -> tuple:
    """Compare two file manifests and return (changed_or_added, deleted).

    Each manifest is {relative_path: mtime}. A file is "changed" if its mtime
    differs, it's new, or it was marked ``_RECOPY`` last time. A file is
    "deleted" if it was in old but not in new.
    """
    changed = []
    for path, mtime in new.items():
        if path not in old or old[path] != mtime or old[path] == _RECOPY:
            changed.append(path)
    deleted = [path for path in old if path not in new]
    return changed, deleted

