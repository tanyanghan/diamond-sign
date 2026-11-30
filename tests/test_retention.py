"""Self-contained tests for backup retention, low-disk alerts and backup-failure
alerts.

Run with plain ``python tests/test_retention.py`` (needs the bot's
requirements: one test imports bot.py, which loads a config -- a throwaway one
is generated from diamondsign.example.json, so nothing in the repo is touched).
"""
import json
import os
import sys
import tempfile
import threading
import time
import types
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from utils import backup_utils, restore_core  # noqa: E402
from utils.backup_utils import (  # noqa: E402
    atomic_write_json, backup_tmp_path, clean_stale_tmp, finalize_backup_zip,
    prune_lock, run_copy_command,
)
from core import retention  # noqa: E402
from core.server import Server  # noqa: E402

_failures = []


def check(cond, label):
    if cond:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}")
        _failures.append(label)


T0 = 1_780_000_000  # a fixed epoch base for mtimes


def make_zip(path: Path, entries=None, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in (entries or {"level.dat": "x"}).items():
            zf.writestr(name, data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def full(d, prefix, ts, mtime):
    return make_zip(d / f"{prefix}_{ts}.zip", mtime=mtime)


def incr(d, prefix, chain, ts, base, mtime, meta=True):
    entries = {"world/r.mca": "y"}
    if meta is True:
        entries["_meta.json"] = json.dumps({"chain_id": chain, "base_full": base})
    elif isinstance(meta, str):
        entries["_meta.json"] = meta
    return make_zip(d / f"{prefix}_incr_{chain}_{ts}.zip", entries, mtime=mtime)


def names(d):
    return sorted(p.name for p in d.iterdir())


def corrupt(path, mtime):
    path.write_bytes(b"not a zip at all")
    os.utime(path, (mtime, mtime))


def four_weeks(d, prefix="mc"):
    """Four weekly fulls, each with a two-member chain."""
    out = []
    for i, day in enumerate(["01", "08", "15", "22"]):
        ts = f"202611{day}_040000"
        base = f"{prefix}_{ts}.zip"
        full(d, prefix, ts, T0 + i * 1000)
        chain = f"0000000{i}"
        incr(d, prefix, chain, f"202611{day}_050000", base, T0 + i * 1000 + 100)
        incr(d, prefix, chain, f"202611{day}_060000", base, T0 + i * 1000 + 200)
        out.append((base, chain))
    return out


def prune(d, keep=2, prefix="mc", **kw):
    return restore_core.prune_backups(d, prefix, keep, **kw)


# ---------------------------------------------------------------------------
# restore_core.prune_backups
# ---------------------------------------------------------------------------
def test_plain_prune():
    print("plain prune")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        r = prune(d, protect={weeks[3][0]})
        left = names(d)
        check([n for n in left if "_incr_" not in n] ==
              [weeks[2][0], weeks[3][0]], f"two newest fulls kept ({left})")
        check(not any(weeks[0][1] in n or weeks[1][1] in n for n in left),
              "their dead chains went with them")
        check(sum(weeks[2][1] in n for n in left) == 2
              and sum(weeks[3][1] in n for n in left) == 2,
              "kept chains intact")
        check(len(r["deleted"]) == 6 and r["freed"] > 0 and not r["problems"],
              f"result reports 6 deletions ({r})")


def test_few_fulls_no_reads():
    print("<= keep_full fulls: nothing read")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        full(d, "mc", "20261101_040000", T0)
        full(d, "mc", "20261108_040000", T0 + 10)
        reads = []
        real = restore_core.validate_backup_zip
        restore_core.validate_backup_zip = lambda p: reads.append(p) or real(p)
        try:
            r = prune(d)
        finally:
            restore_core.validate_backup_zip = real
        check(not reads and not r["deleted"], "no CRC reads, nothing deleted")


def test_verified_not_reread():
    print("just-finalized full isn't re-verified")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        reads = []
        real = restore_core.validate_backup_zip
        restore_core.validate_backup_zip = lambda p: reads.append(p.name) or real(p)
        try:
            prune(d, protect={weeks[3][0]}, verified={weeks[3][0]})
        finally:
            restore_core.validate_backup_zip = real
        check(weeks[3][0] not in reads and weeks[2][0] in reads,
              f"only the unverified kept full was CRC-read ({reads})")


def test_rebased_full_ranks_by_use():
    print("re-based restore full (old name, new file) is kept")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        full(d, "mc", "20261101_040000", T0)
        full(d, "mc", "20261108_040000", T0 + 1000)
        # /restore to 3 Nov re-based on a new full NAMED after the point,
        # written later than everything else.
        rebased = full(d, "mc", "20261103_120000", T0 + 5000).name
        newest = full(d, "mc", "20261115_040000", T0 + 6000).name
        prune(d, protect={newest})
        left = names(d)
        check(left == sorted([rebased, newest]), f"kept {left}")


def test_merged_chain_keeps_old_full():
    print("merged restore chain riding on an old full is kept")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        old = full(d, "mc", "20261101_040000", T0).name
        full(d, "mc", "20261108_040000", T0 + 1000)
        full(d, "mc", "20261115_040000", T0 + 2000)
        # The merged incremental is named after the restore point but written
        # now, and the current chain grows on it.
        incr(d, "mc", "abcdef01", "20261102_100000", old, T0 + 5000)
        incr(d, "mc", "abcdef01", "20261120_100000", old, T0 + 5100)
        newest = full(d, "mc", "20261122_040000", T0 + 6000).name
        prune(d, protect={newest})
        left = names(d)
        check(old in left and sum("abcdef01" in n for n in left) == 2,
              f"old full + its live chain kept ({left})")
        check(len([n for n in left if "_incr_" not in n]) == 2, "two fulls total")


def test_corrupt_fulls():
    print("corrupt fulls: kept, not counted")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        a = full(d, "mc", "20261101_040000", T0).name
        b = full(d, "mc", "20261108_040000", T0 + 1000).name
        c = full(d, "mc", "20261115_040000", T0 + 2000)
        corrupt(c, T0 + 2000)
        e = full(d, "mc", "20261122_040000", T0 + 3000).name
        r = prune(d, protect={e})
        left = names(d)
        check(left == sorted([b, c.name, e]), f"corrupt kept, oldest pruned ({left})")
        check(any("corrupt" in p for p in r["problems"]), "corrupt full reported")
        check(a not in left, "the one surplus valid full went")

    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        a = full(d, "mc", "20261101_040000", T0).name
        b = full(d, "mc", "20261108_040000", T0 + 1000)
        c = full(d, "mc", "20261115_040000", T0 + 2000)
        corrupt(b, T0 + 1000)
        corrupt(c, T0 + 2000)
        r = prune(d, protect={c.name})
        check(a in names(d) and len(names(d)) == 3,
              "corrupt protected full doesn't count: the last good full survives")
        check(any("only 1 valid" in p for p in r["problems"]),
              f"fewer valid than wanted -> nothing deleted ({r['problems']})")


def test_chains_unknown_or_orphaned():
    print("orphaned / undeterminable chains")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        # Orphan: its base was deleted long ago.
        incr(d, "mc", "deadbeef", "20261020_050000", "mc_20261015_040000.zip", T0 - 500)
        prune(d, protect={weeks[3][0]})
        check(sum("deadbeef" in n for n in names(d)) == 1, "orphan chain kept")

    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        incr(d, "mc", weeks[0][1], "20261101_070000", "", T0 + 300, meta="{broken")
        before = names(d)
        r = prune(d, protect={weeks[3][0]})
        check(names(d) == before, "undeterminable chain base -> nothing deleted")
        check(any("can't tell" in p for p in r["problems"]), "and it is reported")

    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        incr(d, "mc", weeks[0][1], "20261101_070000", weeks[1][0], T0 + 300)
        before = names(d)
        prune(d, protect={weeks[3][0]})
        check(names(d) == before, "members disagreeing on the base -> nothing deleted")


def test_interrupted_deletion_contiguous():
    print("interrupted prune leaves a gap-free chain")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        base = full(d, "mc", "20261101_040000", T0).name
        for h in range(5, 9):
            incr(d, "mc", "11111111", f"20261101_0{h}0000", base, T0 + h)
        full(d, "mc", "20261108_040000", T0 + 1000)
        newest = full(d, "mc", "20261115_040000", T0 + 2000).name
        stuck = "mc_incr_11111111_20261101_060000.zip"
        real = Path.unlink

        def unlink(self, *a, **k):
            if self.name == stuck:
                raise PermissionError("in use")
            return real(self, *a, **k)
        Path.unlink = unlink
        try:
            r = prune(d, protect={newest})
        finally:
            Path.unlink = real
        left = [n for n in names(d) if "11111111" in n]
        check(left == ["mc_incr_11111111_20261101_050000.zip", stuck],
              f"newest members went first, oldest remain ({left})")
        check(base in names(d), "its full is kept")
        check(any("stopped" in p for p in r["problems"]), "failure reported")


def test_other_files_untouched():
    print("other servers' zips and non-backup files untouched")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d, "mc")
        other = four_weeks(d, "mc_creative")
        extras = ["mc_20261101_040000.zip.123.ab.tmp", "mc_20261101_040000.zip.tmp",
                  ".restore_merge_x", "player.nbt"]
        for n in extras:
            (d / n).write_text("x")
        (d / "mcn_sidecar_abc").mkdir()
        prune(d, protect={weeks[3][0]})
        left = names(d)
        check(all(n in left for n in extras) and "mcn_sidecar_abc" in left,
              "temps, merge scratch, sidecar dir and .nbt kept")
        check(sum(n.startswith("mc_creative_") for n in left) == 12,
              "mc_creative's backups all kept")
        check(prune(d, keep=0, prefix="mc_creative")["deleted"] == [],
              "keep_full 0 is a no-op")


# ---------------------------------------------------------------------------
# Publishing and temp files
# ---------------------------------------------------------------------------
def test_finalize_never_overwrites():
    print("finalize: same-second names never overwrite")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        existing = make_zip(d / "mc_20261130_040000.zip", {"a": "ORIGINAL"})
        tmp = backup_tmp_path(existing)
        make_zip(tmp, {"a": "new"})
        got = finalize_backup_zip(tmp, existing)
        check(got.name == "mc_20261130_040001.zip", f"next second used ({got.name})")
        with zipfile.ZipFile(existing) as zf:
            check(zf.read("a") == b"ORIGINAL", "existing zip untouched")
        check(not tmp.exists(), "temp removed")

        # No hard links: O_EXCL reservation fallback.
        real_link = os.link

        def nolink(*a, **k):
            raise OSError(1, "hard links not supported")
        os.link = nolink
        try:
            tmp2 = backup_tmp_path(existing)
            make_zip(tmp2, {"a": "newer"})
            got2 = finalize_backup_zip(tmp2, existing)
        finally:
            os.link = real_link
        check(got2.name == "mc_20261130_040002.zip", f"fallback skips both ({got2.name})")
        with zipfile.ZipFile(got2) as zf:
            check(zf.read("a") == b"newer", "fallback published the right bytes")

        for s in range(3, 10):
            make_zip(d / f"mc_20261130_04000{s}.zip")
        tmp3 = backup_tmp_path(existing)
        make_zip(tmp3)
        try:
            finalize_backup_zip(tmp3, existing)
            check(False, "retries are capped")
        except RuntimeError as e:
            check("no free backup name" in str(e), "retries are capped")
        check(not tmp3.exists(), "temp cleaned after giving up")


def test_temp_names_and_cleanup():
    print("temp names and clean_stale_tmp")
    tmp = backup_tmp_path(Path("mc_20261130_040000.zip"))
    check(not tmp.name.endswith(".zip") and str(os.getpid()) in tmp.name,
          f"temp name carries the PID, no .zip suffix ({tmp.name})")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        now = time.time()
        live_other = d / "mc_creative_20261130_040000.zip.999999.aa.tmp"
        mine_dead = d / "mc_20261130_040000.zip.999999.bb.tmp"
        mine_live = d / "mc_incr_deadbeef_20261130_040000.zip.888888.cc.tmp"
        legacy_fresh = d / "mc_20261130_050000.zip.tmp"
        legacy_old = d / "mc_20261129_050000.zip.tmp"
        legacy_other_old = d / "mc_creative_20261129_050000.zip.tmp"
        for f in (live_other, mine_dead, mine_live, legacy_fresh, legacy_old,
                  legacy_other_old):
            f.write_text("x")
        for f in (legacy_old, legacy_other_old):
            os.utime(f, (now - 7200, now - 7200))
        fresh_dir, old_dir = d / "mcn_sidecar_new", d / "mcn_sidecar_old"
        fresh_dir.mkdir()
        old_dir.mkdir()
        os.utime(old_dir, (now - 7200, now - 7200))
        real = backup_utils._pid_running
        backup_utils._pid_running = lambda pid: pid != 999999
        try:
            clean_stale_tmp(d, "mc", now=now)
        finally:
            backup_utils._pid_running = real
        check(live_other.exists() and legacy_other_old.exists(),
              "mc_creative's files left alone by mc")
        check(not mine_dead.exists(), "own temp of a dead writer removed")
        check(mine_live.exists(), "own temp of a live writer kept")
        check(legacy_fresh.exists() and not legacy_old.exists(),
              "legacy temp removed only when idle > 1 h")
        check(fresh_dir.exists() and not old_dir.exists(),
              "sidecar scratch removed only when idle > 1 h")
        os.utime(mine_live, (now - 2 * 86400, now - 2 * 86400))
        clean_stale_tmp(d, "mc", now=now)
        check(not mine_live.exists(), "a temp over a day old goes regardless")


def test_atomic_write_json():
    print("atomic_write_json")
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "backup_manifest.json"
        atomic_write_json(p, {"base_full": "a.zip"})
        try:
            atomic_write_json(p, {"bad": object()})
        except TypeError:
            pass
        check(json.loads(p.read_text()) == {"base_full": "a.zip"},
              "failed write leaves the old file whole")
        check(names(Path(t)) == ["backup_manifest.json"], "no temp left behind")


def test_prune_lock():
    print("prune_lock")
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        with prune_lock(d) as a:
            with prune_lock(d) as b:
                check(a is True and b is False, "second non-blocking taker is refused")
        with prune_lock(d) as c:
            check(c is True, "released afterwards")


def test_copy_command_result():
    print("run_copy_command result")
    check(run_copy_command(Path("x.zip"), "") is None, "no command -> None")
    py = sys.executable.replace("\\", "/")
    check(run_copy_command(Path("x.zip"), f'"{py}" -c "pass"') is True, "rc 0 -> True")
    check(run_copy_command(Path("x.zip"), f'"{py}" -c "raise SystemExit(3)"') is False,
          "rc 3 -> False")
    import subprocess
    real = subprocess.run

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("cmd", 600)
    subprocess.run = timeout
    try:
        check(run_copy_command(Path("x.zip"), "anything") is False, "timeout -> False")
    finally:
        subprocess.run = real


# ---------------------------------------------------------------------------
# Server: alerts, manifest, prune entry point
# ---------------------------------------------------------------------------
def make_server(root: Path, name="mc", keep=2, prefix=None):
    mc = root / (prefix or name)
    mc.mkdir(parents=True, exist_ok=True)
    cfg = types.SimpleNamespace(
        name=name, key=name, edition="java", console_log=None,
        minecraft_dir=mc, backup_dir=root / "backups", data_dir=root / f"data_{name}",
        keep_full=keep, backup_copy_cmd="", backup_schedule="weekly")
    srv = Server(cfg)
    srv.backend = types.SimpleNamespace(is_available=lambda: True)
    alerts = []
    srv.alert = alerts.append
    return srv, alerts


def test_report():
    print("Server.report")
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        srv.report("incremental", False, "disk full", now=100)
        check(alerts == [], "one failed incremental: no alert")
        srv.report("incremental", False, "disk full", now=200)
        check(len(alerts) == 1 and "Incremental backups failed: disk full" in alerts[0],
              f"second one alerts ({alerts})")
        srv.report("incremental", False, "disk full", now=300)
        check(len(alerts) == 1, "no repeat within a day")
        srv.report("incremental", False, "disk full", now=200 + 86400)
        check(len(alerts) == 2, "repeats after a day")
        srv.report("full", True)
        check(len(alerts) == 2, "a full success doesn't clear the incremental alert")
        srv.report("incremental", True)
        check(len(alerts) == 3 and "working again" in alerts[-1], "recovery message")
        srv.report("incremental", True)
        check(len(alerts) == 3, "only once")
        srv.report("full", False, "boom")
        check(len(alerts) == 4 and "Full backup failed" in alerts[-1], "full alerts at once")
        srv.report("chain", False, "no chain")
        srv.report("chain", True)
        check("Backup chain failed" in alerts[-2] and "working again" in alerts[-1],
              "chain fail/recover")


def test_manifest_strict_and_atomic():
    print("manifest: strict read, atomic save")
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        check(srv.read_manifest_base() == "", "missing manifest -> ''")
        srv.save_manifest({"a": 1}, chain_id="c1", base_full="mc_x.zip")
        check(srv.read_manifest_base() == "mc_x.zip", "base read back")
        srv.save_manifest({}, chain_id="", base_full="")
        check(srv.read_manifest_base() == "", "cleared manifest -> ''")
        srv.manifest_path.write_text('{"chain_id": "c1", "base_fu')
        try:
            srv.read_manifest_base()
            check(False, "corrupt manifest raises")
        except ValueError:
            check(True, "corrupt manifest raises")
        weeks = four_weeks(srv.config.backup_dir)
        before = names(srv.config.backup_dir)
        r = srv.prune_backups()
        check(r == {"skipped": "manifest unreadable"} and names(srv.config.backup_dir) == before,
              "unreadable manifest pauses retention")
        check(any("backup_manifest.json is unreadable" in a for a in alerts), "and alerts")
        # Current chain's base is protected by the under-lock read.
        srv.save_manifest({}, chain_id="c1", base_full=weeks[0][0])
        srv.prune_backups(extra_protect={weeks[3][0]})
        left = names(srv.config.backup_dir)
        check(weeks[0][0] in left and weeks[3][0] in left
              and weeks[1][0] not in left and weeks[2][0] not in left,
              f"manifest base + new full kept, and they count as the two ({left})")


def test_name_clash():
    print("name clash")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, alerts = make_server(root / "one", name="A", prefix="world")
        b, _ = make_server(root / "two", name="B", prefix="world")
        b.config.backup_dir = a.config.backup_dir
        c, _ = make_server(root / "three", name="C", prefix="world")
        clashes = retention.name_clashes([a.config, b.config, c.config])
        check(set(clashes) == {"A", "B"}, f"A and B clash, C doesn't ({clashes})")
        plan = types.SimpleNamespace(clashes=clashes)
        retention.apply_name_clash(a, plan, alerts.append)
        check(not a.retention_enabled and alerts, "retention disabled + alert")
        check(a.prune_backups() == {"skipped": "name clash"}, "prune refuses")


# ---------------------------------------------------------------------------
# Disk plan, monitor, start-up prune, scheduled full
# ---------------------------------------------------------------------------
GB = retention.GB


def fake_plan(cfgs, free, sizes, warn=("x", 4.0), prune=("x", 2.0)):
    """DiskPlan over real dirs, with sizes and free space faked."""
    plan = retention.DiskPlan(cfgs, warn=warn, prune=prune,
                              world_bytes=lambda c: 0)
    plan.free = lambda dev: free[0]
    plan._server_bytes = lambda cfg: sizes[cfg.name]
    return plan


def test_disk_plan():
    print("DiskPlan thresholds")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, _ = make_server(root, name="A")
        b, _ = make_server(root, name="B")
        free = [0]
        plan = fake_plan([a.config, b.config], free, {"A": 3 * GB, "B": 1 * GB})
        dev = plan.backup_dev["A"]
        check(plan.backup_dev["B"] == dev, "same disk grouped")
        check(plan.need(dev) == 8 * GB, f"summed: 2x(3+1) GB ({plan.need(dev) / GB})")
        free[0] = 7 * GB
        check(plan.server_status(a.config)[0] is True, "7 GB free is low")
        free[0] = 9 * GB
        check(plan.server_status(a.config)[0] is False, "9 GB free is fine")
        small = fake_plan([a.config], free, {"A": int(0.2 * GB)})
        dev_a = small.backup_dev["A"]
        check(small.prune_need(dev_a) == int(2 * int(0.2 * GB)),
              "small fulls: 2x is exactly twice the full")
        fixed = fake_plan([a.config], free, {"A": GB}, warn=("gb", 20.0),
                          prune=("gb", 5.0))
        check(fixed.warn_need(dev_a) == 20 * GB and fixed.prune_need(dev_a) == 5 * GB,
              "GB numbers for both levels")
        two = fake_plan([a.config, b.config], free, {"A": 3 * GB, "B": 1 * GB})
        check(two.warn_need(dev) == 16 * GB and two.prune_need(dev) == 8 * GB,
              "defaults: warn 4x, prune 2x of the fulls on that disk")
        mixed = fake_plan([a.config], free, {"A": 3 * GB}, warn=("x", 3.0),
                          prune=("gb", 4.0))
        check(mixed.warn_need(dev_a) == 9 * GB and mixed.prune_need(dev_a) == 4 * GB,
              "mixed: 3x warn, 4 GB prune")
        low_warn = fake_plan([a.config], free, {"A": 3 * GB}, warn=("gb", 1.0))
        check(low_warn.warn_need(dev_a) == low_warn.prune_need(dev_a),
              "warn level never below the prune level")
        check(two.prune_level_too_low(dev) is None, "2x: prune level fine")
        half = fake_plan([a.config], free, {"A": 3 * GB}, prune=("x", 0.5))
        check(half.prune_level_too_low(dev_a) == (int(1.5 * GB), 3 * GB),
              "0.5x: below one full backup")
        gb2 = fake_plan([a.config], free, {"A": 3 * GB}, prune=("gb", 2.0))
        check(gb2.prune_level_too_low(dev_a) == (2 * GB, 3 * GB),
              "2 GB with 3 GB fulls: below one full backup")

        # Real sizes: the newest full counts, re-read each time.
        real = retention.DiskPlan([a.config], world_bytes=lambda c: 5)
        d = real.backup_dev["A"]
        check(real.need(d) == 10, "no full yet: 2x the world size")
        make_zip(a.config.backup_dir / "A_20261101_040000.zip", {"a": "x" * 5000})
        check(real.need(d) > 10000, "a new full is picked up")


def test_disk_watch():
    print("DiskWatch")
    w = retention.DiskWatch()
    check(w.update("k", 5, 10, now=0) == "low", "alerts when low")
    check(w.update("k", 5, 10, now=3600) is None, "no repeat within a day")
    check(w.update("k", 5, 10, now=86400) == "low", "repeats after a day")
    check(w.update("k", 10.5, 10, now=86500) is None, "not recovered inside hysteresis")
    check(w.update("k", 11.5, 10, now=86600) == "ok", "recovered above x1.1")
    check(w.update("k", 11.5, 10, now=86700) is None, "recovery said once")


def test_check_disks_one_alert_per_bot():
    print("check_disks: one alert per device per bot")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, _ = make_server(root, name="A")
        b, _ = make_server(root, name="B")
        # 6 GB free: below the warn level (8), above the prune level (4).
        free = [6 * GB]
        plan = fake_plan([a.config, b.config], free, {"A": GB, "B": GB})
        sent, pruned = [], []
        bot = types.SimpleNamespace(config=types.SimpleNamespace(name="bot"),
                                    servers=[a, b], alert_admins=sent.append)
        watch = retention.DiskWatch()
        retention.check_disks(plan, [bot], watch, now=0, prune=pruned.append)
        check(len(sent) == 1 and "Low disk" in sent[0] and "A, B" in sent[0]
              and "pruned below 4.0 GB" in sent[0],
              f"warn level: one alert naming both ({sent})")
        check(pruned == [], "warn level: nothing pruned")

        # Below the prune level: both servers pruned; the prune frees enough.
        free[0] = 3 * GB

        def prune(server):
            pruned.append(server.config.name)
            free[0] = 5 * GB
        sent.clear()
        retention.check_disks(plan, [bot], watch, now=3600, prune=prune)
        check(pruned == ["A", "B"], f"prune level: both servers pruned ({pruned})")
        check(not any("critically" in m for m in sent), "freed enough: no urgent alert")

        # Below the prune level and pruning can't help: urgent alert, daily.
        free[0] = GB
        pruned.clear()
        sent.clear()
        retention.check_disks(plan, [bot], watch, now=7200, prune=pruned.append)
        check(any("critically low" in m for m in sent), f"urgent alert ({sent})")
        sent.clear()
        retention.check_disks(plan, [bot], watch, now=9000, prune=pruned.append)
        check(not any("critically" in m for m in sent), "urgent alert not repeated")


def test_startup_prune():
    print("start-up prune")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        srv, alerts = make_server(root)
        weeks = four_weeks(srv.config.backup_dir)
        free = [100 * GB]
        plan = fake_plan([srv.config], free, {"mc": GB})
        check(retention.startup_prune(srv, plan, weeks[0][0]) is None
              and len(names(srv.config.backup_dir)) == 12, "disk not low: nothing")
        free[0] = GB
        # The manifest was cleared by _validate_chain after the base was read.
        srv.save_manifest({}, chain_id="", base_full="")
        r = retention.startup_prune(srv, plan, weeks[0][0])
        left = names(srv.config.backup_dir)
        check(weeks[0][0] in left and weeks[3][0] in left and weeks[1][0] not in left,
              f"low: pruned, base read before the clear protected ({left})")
        check(r and alerts and "pruned" in alerts[-1], f"admin told ({alerts})")
        n = len(alerts)
        retention.startup_prune(srv, plan, weeks[0][0])
        check(len(alerts) == n, "nothing to delete -> no message")

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, _ = make_server(root, name="A", prefix="mc")
        b, _ = make_server(root, name="B", prefix="mc_creative")
        four_weeks(a.config.backup_dir, "mc")
        four_weeks(b.config.backup_dir, "mc_creative")
        plan = fake_plan([a.config, b.config], [GB], {"A": GB, "B": GB})
        results = []
        threads = [threading.Thread(target=lambda s=s: results.append(
            retention.startup_prune(s, plan, "", retry=0.05, sleep=time.sleep)))
            for s in (a, b)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        left = names(a.config.backup_dir)
        check(sum(not n.startswith("mc_creative") and "_incr_" not in n for n in left) == 2
              and sum(n.startswith("mc_creative") and "_incr_" not in n for n in left) == 2,
              f"two servers sharing a backup dir both pruned ({left})")


def test_scheduled_full():
    print("scheduled full")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        srv, alerts = make_server(root)
        weeks = four_weeks(srv.config.backup_dir)
        progress = []
        real_room = retention.full_backup_room
        retention.full_backup_room = lambda cfg, world_bytes=None: (GB, 5 * GB, "full")
        try:
            check(retention.run_scheduled_full(srv, progress.append) is None,
                  "not enough disk: skipped")
        finally:
            retention.full_backup_room = real_room
        check(any("not enough disk for a full backup" in a for a in alerts),
              f"and alerted ({alerts})")
        check(len([n for n in names(srv.config.backup_dir) if "_incr_" not in n]) == 2,
              "skipping for space ran the prune")

        srv._report_state.clear()   # the disk-space alert above is still active
        srv.backup_lock.acquire()
        try:
            check(retention.run_scheduled_full(srv, progress.append, lock_wait=0.1)
                  is None, "lock busy past the wait: skipped")
        finally:
            srv.backup_lock.release()
        check("still running" in alerts[-1], "and alerted")

        # Lock freed while waiting -> runs; prune keeps new full + prior base.
        srv.save_manifest({}, chain_id="c", base_full=weeks[2][0])
        made = []

        def fake_backup(status_cb=None, offline=False):
            p = full(srv.config.backup_dir, "mc", "20261129_040000", time.time())
            made.append(p)
            # Like the real one: the new full becomes the chain's base, so only
            # the base read BEFORE the backup can protect weeks[2].
            srv.save_manifest({}, chain_id="new", base_full=p.name)
            return str(p)
        srv.run_backup = fake_backup
        srv.backup_lock.acquire()
        threading.Timer(0.3, srv.backup_lock.release).start()
        path = retention.run_scheduled_full(srv, progress.append, lock_wait=5)
        left = [n for n in names(srv.config.backup_dir) if "_incr_" not in n]
        check(path is not None and path.name == made[0].name, "waited, then ran")
        check(left == sorted([weeks[2][0], made[0].name]),
              f"new full + the base read before run_backup kept, the more "
              f"recently used weeks[3] goes ({left})")

        srv._report_state.clear()
        srv.backend = types.SimpleNamespace(is_available=lambda: False)
        check(retention.run_scheduled_full(srv, progress.append) is None
              and "can't reach" in alerts[-1],
              "server down: skipped and reported")


def test_round1_fixes():
    print("review round 1")
    # Corrupt full below the cut-off: kept and reported, not deleted.
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        a = full(d, "mc", "20261101_040000", T0)
        corrupt(a, T0)
        full(d, "mc", "20261108_040000", T0 + 1000)
        c = full(d, "mc", "20261115_040000", T0 + 2000).name
        r = prune(d, protect={c})
        check(a.name in names(d) and not r["deleted"]
              and any("corrupt" in x for x in r["problems"]),
              f"corrupt old full kept + reported ({r})")

    # Damaged deflate data counts as corrupt instead of crashing.
    with tempfile.TemporaryDirectory() as t:
        z = Path(t) / "mc_20261101_040000.zip"
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big", "abc" * 50000)
        raw = bytearray(z.read_bytes())
        for i in range(60, len(raw) // 2):   # inside the deflate stream
            raw[i] ^= 0xFF
        z.write_bytes(bytes(raw))
        check(backup_utils.validate_backup_zip(z) is not None,
              "damaged compressed data -> reported, not raised")

    # Non-object / non-name metadata makes the base undeterminable.
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        incr(d, "mc", weeks[0][1], "20261101_070000", "", T0 + 300,
             meta='{"base_full": []}')
        before = names(d)
        prune(d, protect={weeks[3][0]})
        check(names(d) == before, "odd _meta.json -> nothing deleted")

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        srv, alerts = make_server(root)
        mc = srv.config.minecraft_dir
        (mc / "level.dat").write_text("v1")
        base = make_zip(srv.config.backup_dir / "mc_20261101_040000.zip")
        srv.save_manifest({}, chain_id="c1", base_full=base.name)
        srv.write_chain_marker("c2")
        seen = []
        srv.report = lambda cap, ok, detail="", now=None: seen.append((cap, ok))
        check(srv.run_incremental_backup() is None and ("chain", False) in seen
              and names(srv.config.backup_dir) == [base.name],
              "marker != manifest chain: incremental skipped, chain reported")

        # A manifest that can't advance withdraws the zip it just published.
        srv.write_chain_marker("c1")
        seen.clear()
        srv.backend = types.SimpleNamespace(
            is_available=lambda: True, begin_save=lambda l: None,
            files_ready=lambda l: [], end_save=lambda l: None,
            checkpoint_open_sessions=lambda: None)

        def full_disk(*a, **k):
            raise OSError(28, "No space left on device")
        srv.save_manifest = full_disk
        srv.run_incremental_backup()
        left = names(srv.config.backup_dir)
        check(left == [base.name] and ("incremental", False) in seen
              and ("chain", True) in seen,
              f"zip withdrawn when its manifest can't be saved ({left}, {seen})")

    # Bedrock full without db files resets the dedup hashes.
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        srv.config.edition = "bedrock"
        check(srv.write_player_sidecar(None, [], True, print) == {},
              "Bedrock full, empty snapshot -> reset")
        check(srv.write_player_sidecar(None, [(Path("w/level.dat"), 1)], True,
                                       print) == {},
              "Bedrock full, no db files -> reset")
        check(srv.write_player_sidecar(None, [], False, print) is None,
              "incremental leaves the state alone")

    # Same backup dir reached through two spellings still clashes.
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, _ = make_server(root / "x", name="A", prefix="world")
        b, _ = make_server(root / "y", name="B", prefix="world")
        a.config.backup_dir.mkdir(parents=True)
        b.config.backup_dir = root / "y" / ".." / "x" / "backups"
        check(set(retention.name_clashes([a.config, b.config])) == {"A", "B"},
              "same directory, different path -> clash")

    # Start-up prune re-checks the disk before deleting.
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        four_weeks(srv.config.backup_dir)
        calls = [0]

        def status(cfg):
            calls[0] += 1
            return (calls[0] == 1, GB, 2 * GB)   # low once, then recovered
        plan = types.SimpleNamespace(server_status=status)
        check(retention.startup_prune(srv, plan, "") is None
              and len(names(srv.config.backup_dir)) == 12,
              "disk recovered before the prune -> nothing deleted")

    # A prune that raises (e.g. flock on a NAS) alerts and doesn't propagate.
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        four_weeks(srv.config.backup_dir)
        import core.server as server_mod
        real = server_mod.prune_lock

        def broken(*a, **k):
            raise OSError(37, "No locks available")
        server_mod.prune_lock = broken
        try:
            r = srv.prune_backups()
        finally:
            server_mod.prune_lock = real
        check(r == {"skipped": "error"} and "couldn't be pruned" in alerts[-1],
              f"prune error -> alert, no exception ({r})")


def test_round2_fixes():
    print("review round 2")
    # A base that isn't an exact full name of this server is undeterminable.
    for bad in ("./mc_20261101_040000.zip", "mc_creative_20261101_040000.zip",
                "mc_incr_00000000_20261101_050000.zip"):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            weeks = four_weeks(d)
            incr(d, "mc", "99999999", "20261101_090000", bad, T0 + 50)
            before = names(d)
            prune(d, protect={weeks[3][0]})
            check(names(d) == before, f"base {bad!r} -> nothing deleted")

    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        mc = srv.config.minecraft_dir
        (mc / "level.dat").write_text("v1")
        seen = []
        srv.report = lambda cap, ok, detail="", now=None: seen.append((cap, ok))
        srv.backend = types.SimpleNamespace(
            is_available=lambda: True, begin_save=lambda l: None,
            files_ready=lambda l: [], end_save=lambda l: None,
            checkpoint_open_sessions=lambda: None)
        # Chain whose base full is gone: not extended.
        srv.save_manifest({}, chain_id="c1", base_full="mc_20261101_040000.zip")
        srv.write_chain_marker("c1")
        check(srv.run_incremental_backup() is None and ("chain", False) in seen,
              "base full missing -> incremental skipped + reported")
        # A chain this process made repairs a marker that failed to write.
        make_zip(srv.config.backup_dir / "mc_20261101_040000.zip")
        srv.write_chain_marker("stale")
        srv._marker_repair_chain = "c1"
        srv._marker_repair_world = ("another", "world")   # swapped by hand
        seen.clear()
        check(srv.run_incremental_backup() is None
              and srv.read_chain_marker() == "stale",
              "different world directory -> no repair, incremental skipped")
        srv._marker_repair_world = srv._world_identity()
        seen.clear()
        out = srv.run_incremental_backup()
        check(out is not None and srv.read_chain_marker() == "c1"
              and ("incremental", True) in seen,
              f"trusted chain: marker rewritten, incremental saved ({seen})")

    # Start-up prune re-checks after getting the lock; unknown -> no prune.
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        four_weeks(srv.config.backup_dir)
        calls = [0]

        def status(cfg):
            calls[0] += 1
            if calls[0] == 1:
                return (True, GB, 2 * GB)
            raise OSError("statvfs failed")
        plan = types.SimpleNamespace(server_status=status)
        check(retention.startup_prune(srv, plan, "") is None
              and len(names(srv.config.backup_dir)) == 12,
              "disk state unknown under the lock -> nothing deleted")

    # Bedrock full: hashes only once the new chain is saved.
    import core.server as server_mod

    class Backend:
        def is_available(self):
            return True

        def begin_save(self, log):
            pass

        def files_ready(self, log):
            return None

        def end_save(self, log):
            pass
    for manifest_ok in (False, True):
        with tempfile.TemporaryDirectory() as t:
            srv, _ = make_server(Path(t))
            srv.backend = Backend()
            (srv.config.minecraft_dir / "level.dat").write_text("x")
            committed = []
            srv.write_player_sidecar = lambda *a, **k: {"p": "h"}
            srv.save_player_state = committed.append
            if not manifest_ok:
                def full_disk(*a, **k):
                    raise OSError(28, "No space left on device")
                srv.save_manifest = full_disk
            real = server_mod.wait_for_settle
            server_mod.wait_for_settle = lambda *a, **k: {}
            try:
                srv.run_backup()
            finally:
                server_mod.wait_for_settle = real
            check(committed == ([{"p": "h"}] if manifest_ok else []),
                  f"manifest saved={manifest_ok}: hashes committed={committed}")


def test_round3_fixes():
    print("review round 3")
    check(not backup_utils.is_full_name("mc_20261101_040000.zip\n", "mc"),
          "trailing newline is not a full name")
    check(backup_utils.is_full_name("mc_20261101_040000.zip", "mc")
          and not backup_utils.is_full_name("./mc_20261101_040000.zip", "mc")
          and not backup_utils.is_full_name("mc_incr_00000000_20261101_040000.zip", "mc"),
          "exact names only")

    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        mc = srv.config.minecraft_dir
        (mc / "level.dat").write_text("x")
        srv.backend = types.SimpleNamespace(
            is_available=lambda: True, begin_save=lambda l: None,
            files_ready=lambda l: None, end_save=lambda l: None,
            checkpoint_open_sessions=lambda: None)
        import core.server as server_mod
        real = server_mod.wait_for_settle
        server_mod.wait_for_settle = lambda *a, **k: {}
        try:
            srv.run_backup()                       # marker written fine
            chain = json.loads(srv.manifest_path.read_text())["chain_id"]
            check(srv.read_chain_marker() == chain and not srv._marker_repair_chain,
                  "successful marker write: no repair flag")
            # The world is replaced while the bot keeps running.
            srv.chain_marker_path.unlink()
            (mc / "level.dat").write_text("another world")
            check(srv.run_incremental_backup() is None
                  and srv.read_chain_marker() == "",
                  "replaced world is NOT attached to the old chain")

            # A failed marker write sets the flag and leaves no temp behind.
            real_replace = os.replace

            def no_replace(a, b):
                if str(b).endswith(".diamondsign_chain"):
                    raise OSError(28, "No space left on device")
                return real_replace(a, b)
            os.replace = no_replace
            try:
                srv.run_backup()
            finally:
                os.replace = real_replace
            chain = json.loads(srv.manifest_path.read_text())["chain_id"]
            check(srv._marker_repair_chain == chain
                  and not (mc / ".diamondsign_chain.tmp").exists(),
                  "failed marker write: repair flag set, temp removed")
        finally:
            server_mod.wait_for_settle = real

        # Server down: run_backup itself reports.
        srv._report_state.clear()
        srv.backend = types.SimpleNamespace(is_available=lambda: False)
        try:
            srv.run_backup()
        except RuntimeError:
            pass
        check(alerts and "can't reach" in alerts[-1],
              f"run_backup reports a down server ({alerts[-1:]})")


def test_round4_lock_release():
    print("review round 4: a failed flock never leaks the process lock")
    real = backup_utils._flock_backup_dir

    def broken(d, blocking):
        raise OSError(28, "No space left on device")
    backup_utils._flock_backup_dir = broken
    try:
        try:
            with prune_lock(Path(".")):
                pass
        except OSError:
            pass
    finally:
        backup_utils._flock_backup_dir = real
    with tempfile.TemporaryDirectory() as t:
        with prune_lock(Path(t)) as got:
            check(got is True, "the next prune can still take the lock")


def test_disk_level_config():
    print("disk level config")
    from utils import config as c
    parse = lambda **kw: c._app_from_dict({"bots": [], **kw})
    app = parse()
    check(app.low_disk_warn == ("x", 4.0) and app.low_disk_prune == ("x", 2.0),
          "defaults: 4x and 2x")
    app = parse(low_disk_warn="3X", low_disk_prune=" 1.5x ")
    check(app.low_disk_warn == ("x", 3.0) and app.low_disk_prune == ("x", 1.5),
          "multiples parsed")
    app = parse(low_disk_warn=50, low_disk_prune="20")
    check(app.low_disk_warn == ("gb", 50.0) and app.low_disk_prune == ("gb", 20.0),
          "GB numbers parsed (number or numeric string)")
    app = parse(low_disk_warn_gb=30)
    check(app.low_disk_warn == ("gb", 30.0), "old _gb key still read")
    check(any("below" in p for p in c.validate_config(
        parse(low_disk_warn=5, low_disk_prune=10))), "warn below prune (GB) rejected")
    check(any("below" in p for p in c.validate_config(
        parse(low_disk_warn="1x", low_disk_prune="2x"))), "warn below prune (x) rejected")
    check(not any("low_disk" in p for p in c.validate_config(
        parse(low_disk_warn="4x", low_disk_prune=10))), "mixed units not compared")
    for bad in ("lots", "x2", True, -1, "-2x"):
        check(any("low_disk_prune must be" in p for p in c.validate_config(
            parse(low_disk_prune=bad))), f"{bad!r} rejected")


def test_monitor_prune_end_to_end():
    print("monitor prunes below the prune level")
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        weeks = four_weeks(srv.config.backup_dir)
        free = [GB]
        plan = fake_plan([srv.config], free, {"mc": GB})
        bot = types.SimpleNamespace(config=types.SimpleNamespace(name="bot"),
                                    servers=[srv], alert_admins=alerts.append)
        retention.check_disks(plan, [bot], retention.DiskWatch(), now=0)
        left = [n for n in names(srv.config.backup_dir) if "_incr_" not in n]
        check(left == sorted([weeks[2][0], weeks[3][0]]),
              f"surplus fulls pruned by the monitor ({left})")
        check(any("pruned" in a for a in alerts), f"admin told ({alerts})")


def test_prune_setting_alert():
    print("prune level below one full -> daily alert")
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        plan = fake_plan([srv.config], [100 * GB], {"mc": 3 * GB},
                         prune=("x", 0.5))
        sent = []
        bot = types.SimpleNamespace(config=types.SimpleNamespace(name="bot"),
                                    servers=[srv], alert_admins=sent.append)
        watch = retention.DiskWatch()
        retention.check_disks(plan, [bot], watch, now=0, prune=lambda s: None)
        check(len(sent) == 1 and "below the size of one full backup" in sent[0]
              and "0.5x" in sent[0], f"alerted ({sent})")
        retention.check_disks(plan, [bot], watch, now=3600, prune=lambda s: None)
        check(len(sent) == 1, "not repeated within a day")
        ok = fake_plan([srv.config], [100 * GB], {"mc": 3 * GB})
        sent.clear()
        retention.check_disks(ok, [bot], retention.DiskWatch(), now=0,
                              prune=lambda s: None)
        check(sent == [], "2x: no alert")


def test_full_backup_room_check():
    print("every full backup checks for room first")
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        mc = srv.config.minecraft_dir
        (mc / "world").mkdir()
        (mc / "world" / "r.mca").write_bytes(b"x" * 300_000)
        free, need, basis = retention.full_backup_room(srv.config)
        check(basis == "folder" and need >= GB + 300_000,
              f"no full yet: estimated from the server folder ({need - GB} bytes + 1 GB)")
        make_zip(srv.config.backup_dir / "mc_20261101_040000.zip",
                 {"a": "y" * 100_000})
        free, need, basis = retention.full_backup_room(srv.config)
        check(basis == "full" and GB < need < GB + 200_000,
              "with a full: 1.1 x its size + 1 GB")

        srv.backend = types.SimpleNamespace(
            is_available=lambda: True,
            begin_save=lambda l: check(False, "world not frozen when refused"))
        real = retention.full_backup_room
        retention.full_backup_room = lambda cfg, world_bytes=None: (
            GB, 5 * GB, "folder")
        try:
            try:
                srv.run_backup()
                check(False, "refused")
            except RuntimeError as e:
                check("not enough disk for a full backup" in str(e)
                      and "server folder" in str(e), f"refused: {e}")
        finally:
            retention.full_backup_room = real
        check(alerts and "not enough disk" in alerts[-1], "and reported to the admin")
        check(names(srv.config.backup_dir) == ["mc_20261101_040000.zip"],
              "nothing written")


def test_small_write_checks():
    print("incremental and /restore_player check for room first")
    import shutil as _shutil
    import backends.base as bbase
    real_usage = _shutil.disk_usage
    tiny = types.SimpleNamespace(total=GB, used=GB, free=10 * 1024 * 1024)

    with tempfile.TemporaryDirectory() as t:
        check(bbase.free_space_problem([Path(t)]) is None, "plenty of room -> None")
        _shutil.disk_usage = lambda p: tiny
        try:
            msg = bbase.free_space_problem([Path(t) / "missing" / "dir"])
        finally:
            _shutil.disk_usage = real_usage
        check(msg and "10 MB free" in msg, f"short disk named ({msg})")

    # Incremental: refused before the world is frozen.
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        base = make_zip(srv.config.backup_dir / "mc_20261101_040000.zip")
        srv.save_manifest({}, chain_id="c1", base_full=base.name)
        srv.write_chain_marker("c1")
        (srv.config.minecraft_dir / "level.dat").write_text("changed")
        seen = []
        srv.report = lambda cap, ok, detail="", now=None: seen.append((cap, ok, detail))
        srv.backend = types.SimpleNamespace(
            is_available=lambda: True,
            begin_save=lambda l: check(False, "world frozen despite no room"))
        _shutil.disk_usage = lambda p: tiny
        try:
            out = srv.run_incremental_backup()
        finally:
            _shutil.disk_usage = real_usage
        fails = [x for x in seen if x[0] == "incremental"]
        check(out is None and fails and not fails[0][1]
              and "not enough disk space" in fails[0][2],
              f"incremental skipped + reported ({fails})")

    # Java /restore_player: refused before save-off; a failed write leaves no .tmp.
    import backends.java as bjava
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        pdir = root / "world" / "playerdata"
        pdir.mkdir(parents=True)
        (pdir / "u1.dat").write_bytes(b"old")
        msgs = []
        fake = types.SimpleNamespace(
            config=types.SimpleNamespace(name="mc", minecraft_dir=root,
                                         backup_dir=root / "b", edition="java",
                                         console_log=None),
            is_player_online=lambda u: False,
            begin_save=lambda log: msgs.append("save-off"),
            end_save=lambda log: msgs.append("save-on"),
            _live_playerdata_dir=lambda: pdir)
        version = {"kind": "file", "path": pdir / "u1.dat", "source": "x",
                   "timestamp": "t"}
        _shutil.disk_usage = lambda p: tiny
        try:
            bjava.JavaBackend.restore_player(fake, "Steve", "u1", version,
                                             status_cb=msgs.append)
        finally:
            _shutil.disk_usage = real_usage
        check("save-off" not in msgs and any("Restore refused" in m for m in msgs),
              f"Java: refused before save-off ({msgs})")

        msgs.clear()
        real_settle = bjava.wait_for_settle
        bjava.wait_for_settle = lambda *a, **k: {}
        real_write = Path.write_bytes

        def full_disk(self, data):
            if self.name.endswith(".tmp"):
                real_write(self, data[:1])
                raise OSError(28, "No space left on device")
            return real_write(self, data)
        Path.write_bytes = full_disk
        try:
            bjava.JavaBackend.restore_player(fake, "Steve", "u1", version,
                                             status_cb=msgs.append)
        finally:
            Path.write_bytes = real_write
            bjava.wait_for_settle = real_settle
        check(not (pdir / "u1.dat.tmp").exists() and (pdir / "u1.dat").read_bytes() == b"old"
              and "save-on" in msgs,
              f"Java: failed write leaves the .dat and no .tmp ({sorted(p.name for p in pdir.iterdir())})")

    # Bedrock /restore_player: refused before the server is stopped.
    import backends.bedrock as bbed
    from utils import bedrock_player
    msgs = []
    fake = types.SimpleNamespace(
        config=types.SimpleNamespace(name="bed", minecraft_dir=Path("."),
                                     backup_dir=Path("."), mux_start_cmd=""),
        probe_stopped=lambda timeout=10: check(False, "server probed/stopped") or False,
        stop_server=lambda s: check(False, "server stopped despite no room"))
    real_read, real_resolve = bedrock_player.read_sidecar, bedrock_player.resolve_from_sidecar
    bedrock_player.read_sidecar = lambda p: {}
    bedrock_player.resolve_from_sidecar = lambda sc, ident: ("key", b"v" * 1000)
    _shutil.disk_usage = lambda p: tiny
    try:
        bbed.BedrockBackend.restore_player(
            fake, "Alex", "x1", {"idents": ["i"], "path": Path("z.zip"),
                                 "timestamp": "t"}, status_cb=msgs.append)
    finally:
        _shutil.disk_usage = real_usage
        bedrock_player.read_sidecar, bedrock_player.resolve_from_sidecar = \
            real_read, real_resolve
    check(any("was not stopped" in m for m in msgs),
          f"Bedrock: refused before stopping the server ({msgs})")


def _world_size(cfg):
    return retention._world_bytes(cfg)


def test_disk_levels_review():
    print("disk levels review round")
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        a, _ = make_server(root, name="A")
        free = [GB]
        plan = fake_plan([a.config], free, {"A": GB})    # prune 2 GB, warn 4 GB
        sent = []
        bot = types.SimpleNamespace(config=types.SimpleNamespace(name="bot"),
                                    servers=[a], alert_admins=sent.append)
        watch = retention.DiskWatch()
        calls = []

        # A backup in progress on that disk: no prune, no alerts this pass.
        a.backup_lock.acquire()
        try:
            retention.check_disks(plan, [bot], watch, now=0, prune=calls.append)
        finally:
            a.backup_lock.release()
        check(calls == [] and sent == [], "disk skipped while a backup runs")

        # The prune couldn't run (busy): warning yes, urgent alert no.
        retention.check_disks(plan, [bot], watch, now=10,
                              prune=lambda s: {"skipped": "busy"})
        check(not any("critically" in m for m in sent)
              and any("Low disk" in m for m in sent),
              f"busy prune: no urgent alert ({sent})")

        # A prune ran and it's still low: urgent; then flicker above/below
        # the level doesn't re-alert (hysteresis on the real level).
        sent.clear()
        retention.check_disks(plan, [bot], watch, now=20, prune=lambda s: None)
        check(sum("critically" in m for m in sent) == 1, "urgent once a prune ran")
        for i, f in enumerate([2.05 * GB, 1.9 * GB, 2.1 * GB, 1.95 * GB]):
            free[0] = int(f)
            retention.check_disks(plan, [bot], watch, now=30 + i,
                                  prune=lambda s: None)
        check(sum("critically" in m for m in sent) == 1,
              "no repeat when free flickers around the prune level")

    # Bedrock: no room for the sidecar's db copy -> sidecar skipped, backup goes on.
    import shutil as _shutil
    with tempfile.TemporaryDirectory() as t:
        srv, _ = make_server(Path(t))
        srv.config.edition = "bedrock"
        db = srv.config.minecraft_dir / "worlds" / "w" / "db"
        db.mkdir(parents=True)
        (db / "000001.ldb").write_bytes(b"x" * 1000)
        msgs = []
        real_usage = _shutil.disk_usage
        _shutil.disk_usage = lambda p: types.SimpleNamespace(
            total=GB, used=GB, free=50 * 1024 * 1024)
        try:
            out = srv.write_player_sidecar(None, [(db / "000001.ldb", 1000)],
                                           True, msgs.append)
        finally:
            _shutil.disk_usage = real_usage
        check(out == {} and any("sidecar skipped" in m for m in msgs),
              f"sidecar skipped for lack of room, hashes reset ({msgs})")
        _, need, _ = retention.full_backup_room(srv.config)
        check(need == GB + _world_size(srv.config),
              "full room doesn't count the optional db copy")

    # Non-finite / absurd levels are rejected.
    from utils import config as c
    for bad in ("nan", "inf", "1e308", "infx", 1e308, 10 ** 400):
        check(any("low_disk_warn must be" in p for p in c.validate_config(
            c._app_from_dict({"bots": [], "low_disk_warn": bad}))),
            f"{bad!r} rejected")

    # CRC verdicts are reused for unchanged zips.
    with tempfile.TemporaryDirectory() as t:
        d = Path(t)
        weeks = four_weeks(d)
        a_corrupt = d / weeks[0][0]
        corrupt(a_corrupt, T0)
        reads = []
        real = restore_core.validate_backup_zip
        restore_core.validate_backup_zip = lambda path: reads.append(path.name) or real(path)
        try:
            prune(d, protect={weeks[3][0]})
            first = list(reads)
            prune(d, protect={weeks[3][0]})
        finally:
            restore_core.validate_backup_zip = real
        check(first and reads == first, f"second prune re-read nothing ({reads})")

    # A replaced zip (same size, mtime preserved) is re-verified.
    with tempfile.TemporaryDirectory() as t:
        z = make_zip(Path(t) / "mc_20261101_040000.zip", {"a": "x" * 1000}, mtime=T0)
        check(restore_core._cached_validation(z) is None, "valid at first")
        size = z.stat().st_size
        z.unlink()
        z.write_bytes(bytes(size))
        os.utime(z, (T0, T0))
        check(restore_core._cached_validation(z) is not None,
              "replaced copy with the same size and mtime is checked again")

    # No local server backs up to the disk: no urgent alert from this process.
    with tempfile.TemporaryDirectory() as t:
        a, _ = make_server(Path(t), name="A")
        plan = fake_plan([a.config], [GB], {"A": GB})
        sent = []
        bot = types.SimpleNamespace(config=types.SimpleNamespace(name="bot"),
                                    servers=[], alert_admins=sent.append)
        retention.check_disks(plan, [bot], retention.DiskWatch(), now=0,
                              prune=lambda s: None)
        check(not any("critically" in m for m in sent),
              "another process's backups: no urgent alert here")

    # Java /restore_player: a source pruned since listing -> refused before save-off.
    import backends.java as bjava
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        msgs = []
        fake = types.SimpleNamespace(
            config=types.SimpleNamespace(name="mc", minecraft_dir=root,
                                         backup_dir=root / "b"),
            is_player_online=lambda u: False,
            begin_save=lambda log: msgs.append("save-off"),
            end_save=lambda log: msgs.append("save-on"),
            _live_playerdata_dir=lambda: root)
        bjava.JavaBackend.restore_player(
            fake, "Steve", "u1", {"kind": "zip", "path": root / "gone.zip",
                                  "entry": "x", "source": "s", "timestamp": "t"},
            status_cb=msgs.append)
        check("save-off" not in msgs and any("is gone" in m for m in msgs),
              f"missing source refused before save-off ({msgs})")


def test_validate_chain_full_disk():
    print("_validate_chain on a full disk")
    import importlib
    tmp = Path(tempfile.mkdtemp(prefix="ret_test_"))
    import utils.config as cfg
    example = json.loads((ROOT / "diamondsign.example.json").read_text())

    def fix(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("minecraft_dir", "dir") and isinstance(v, str):
                    d = tmp / k
                    d.mkdir(exist_ok=True)
                    o[k] = str(d)
                else:
                    fix(v)
        elif isinstance(o, list):
            for x in o:
                fix(x)
    fix(example)
    conf = tmp / "diamondsign.json"
    conf.write_text(json.dumps(example))
    cfg._CONFIG_PATH = conf
    cfg._EXAMPLE_PATH = tmp / "example.json"
    botmod = importlib.import_module("bot")
    srv, alerts = make_server(tmp / "srv")
    srv.save_manifest({}, chain_id="c1", base_full="mc_x.zip")
    srv.write_chain_marker("other")

    def full_disk(*a, **k):
        raise OSError(28, "No space left on device")
    srv.save_manifest = full_disk
    try:
        botmod._validate_chain(srv)
        check(True, "doesn't raise (bring-up continues)")
    except Exception as e:
        check(False, f"doesn't raise (bring-up continues): {e}")
    check(alerts and "couldn't clear" in alerts[-1], f"admin alerted ({alerts})")


def test_failed_full_leaves_nothing():
    print("failed full: temp removed, dedup hashes not committed")
    import core.server as server_mod

    class Backend:
        def is_available(self):
            return True

        def begin_save(self, log):
            pass

        def files_ready(self, log):
            return None

        def end_save(self, log):
            pass

    for fail in (True, False):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            mc, backups = root / "mc", root / "backups"
            (mc / "world").mkdir(parents=True)
            (mc / "world" / "level.dat").write_text("x")
            committed, reports = [], []
            srv = types.SimpleNamespace(
                backend=Backend(), backup_exclude_names=set(),
                config=types.SimpleNamespace(minecraft_dir=mc, backup_dir=backups,
                                             edition="java", backup_copy_cmd=""),
                log=types.SimpleNamespace(info=lambda *a, **k: None,
                                          exception=lambda *a, **k: None),
                write_player_sidecar=lambda *a, **k: {"player": "hash"},
                save_player_state=committed.append,
                write_chain_marker=lambda c: True,
                report=lambda *a, **k: reports.append(a),
                _report_copy=lambda *a, **k: None,
                save_manifest=lambda *a, **k: None)
            real_settle, real_fin = server_mod.wait_for_settle, server_mod.finalize_backup_zip
            server_mod.wait_for_settle = lambda *a, **k: {}
            if fail:
                def boom(*a, **k):
                    raise OSError(28, "No space left on device")
                server_mod.finalize_backup_zip = boom
            try:
                try:
                    server_mod.Server._run_backup(srv, None, False)
                    ok = True
                except OSError:
                    ok = False
            finally:
                server_mod.wait_for_settle = real_settle
                server_mod.finalize_backup_zip = real_fin
            left = names(backups)
            if fail:
                check(not ok and left == [], f"no temp zip left ({left})")
                check(committed == [], "dedup hashes not committed")
            else:
                check(ok and len(left) == 1 and left[0].endswith(".zip"),
                      f"success publishes the zip ({left})")
                check(committed == [{"player": "hash"}], "hashes committed after publish")


def test_incremental_skips_not_failures():
    print("incremental: skips are neither failure nor success")
    with tempfile.TemporaryDirectory() as t:
        srv, alerts = make_server(Path(t))
        seen = []
        real = Server.report
        srv.report = lambda cap, ok, detail="", now=None: (
            cap == "incremental" and seen.append((cap, ok)))
        make_zip(srv.config.backup_dir / "mc_20261101_040000.zip")
        srv.save_manifest({}, chain_id="c1", base_full="mc_20261101_040000.zip")
        srv.write_chain_marker("c1")
        srv.backend = types.SimpleNamespace(is_available=lambda: True)
        check(srv.run_incremental_backup() is None and seen == [],
              "no changes: nothing reported")
        srv.backup_lock.acquire()
        try:
            check(srv.run_incremental_backup() is None and seen == [],
                  "lock busy: nothing reported")
        finally:
            srv.backup_lock.release()
        (srv.config.minecraft_dir / "level.dat").write_text("changed")

        def boom(log):
            raise OSError(28, "No space left on device")
        srv.backend = types.SimpleNamespace(is_available=lambda: True,
                                            begin_save=boom, end_save=lambda l: None)
        srv.run_incremental_backup()
        check(seen == [("incremental", False)], f"an exception is a failure ({seen})")
        srv.report = types.MethodType(real, srv)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print()
    if _failures:
        print(f"{len(_failures)} FAILED")
        sys.exit(1)
    print("all passed")
