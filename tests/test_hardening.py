"""Self-contained tests for the hardening pass: text a player controls must not
be read as server output, backups must not write outside the world, state
files must survive a bad read, and a handful of config edge cases.

Run with plain ``python tests/test_hardening.py`` -- no pytest. Needs the
bot's requirements installed (watchdog, mcrcon).
"""
import gzip
import json
import os
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backends import bedrock, mux
from backends.java import JavaBackend
from chat import slack
from core import auth, logparse, logwatch, state
from utils import backup_utils, bedrock_player, restore_core
from utils import config as cfg

_failures = []


def check(cond, label):
    if cond:
        print(f"  ok   {label}")
    else:
        print(f"  FAIL {label}")
        _failures.append(label)


def raises(exc, fn):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


# --- player text is not server output ------------------------------------------
class StubServer:
    def __init__(self, edition, **conf):
        self.config = SimpleNamespace(edition=edition, chat_relay=True,
                                      bedrock_script_events=True,
                                      log_path=Path("nowhere.log"), name="s",
                                      **conf)
        self.log = SimpleNamespace(info=lambda *a, **k: None,
                                   warning=lambda *a, **k: None)
        self.pending_uuids = {}
        self.pending_renames = {}
        self.names = {}
        self.online = set()
        self.registered = {}
        self.versions = []

    def player_join(self, name):
        self.online.add(name)

    def player_leave(self, name):
        self.online.discard(name)

    def record_observed_version(self, parsed):
        self.versions.append(parsed)


logparse.register_player = lambda server, pid, name: \
    server.registered.__setitem__(pid, name)


def _marker(msg, player="Griefer"):
    return ("[2026-12-01 10:00:00:000 INFO] [Scripting] DIAMONDSIGN "
            + json.dumps({"t": "chat", "player": player, "msg": msg}))


def test_bedrock_chat_is_not_a_connect_line():
    print("Bedrock: chat can't forge connect / disconnect lines")
    srv = StubServer("bedrock")
    ev = logparse.parse_line(
        _marker("Player connected: Notch, xuid: 2535400000000001"), srv)
    check(ev[0] == "chat", "the line is relayed as chat")
    check(not srv.online and not srv.registered,
          "nobody joined and the name registry is untouched")
    srv.online.add("Steve")
    logparse.parse_line(
        _marker("Player disconnected: Steve, xuid: 1, pfid: x"), srv)
    check(srv.online == {"Steve"}, "a forged disconnect removes nobody")
    ev = logparse.parse_line(
        "[2026-12-01 10:00:00:000 INFO] Player connected: Steve2, xuid: 42", srv)
    check(ev == ("join", "Steve2") and srv.registered.get("42") == "Steve2",
          "a real connect line still works")
    check(logparse.parse_line(
        "[x INFO] [Scripting] DIAMONDSIGN [1, 2]", srv) == (None, None),
        "a marker that isn't an object is ignored, not an error")


def _watcher(edition):
    return logwatch.LogWatcher(StubServer(edition), lambda *a, **k: None)


def test_waiters_ignore_player_text():
    print("log waiters only hear the server")
    w = _watcher("bedrock")
    for phrase in ("Quit correctly", "A previous save has not been completed",
                   "Server started", "Unknown command"):
        waiter = w.expect_line(phrase)
        w._check_waiters(_marker(f"{phrase} lol"))
        check(not waiter.wait(timeout=0), f"Bedrock chat '{phrase}' is ignored")
        w._check_waiters(f"[2026-12-01 10:00:00:000 INFO] {phrase}.")
        check(waiter.wait(timeout=0), f"Bedrock server line '{phrase}' fires")
    waiter = w.expect_line("are resumed")
    w._check_waiters("[2026-12-01 10:00:00:000 INFO] Changes to the world "
                     "are resumed.")
    check(waiter.wait(timeout=0), "Bedrock mid-line confirmation still fires")
    waiter = w.expect_line("are resumed")
    w._check_waiters("[2026-12-01 10:00:00:000 INFO] Player connected: "
                     "are resumed, xuid: 9")
    check(not waiter.wait(timeout=0), "a gamertag on a connect line is ignored")

    w = _watcher("java")
    for line, label in (
        ("[10:00:00] [Async Chat Thread - #1/INFO]: <Griefer> Saved the game",
         "chat"),
        ("[10:00:00] [Server thread/INFO]: [Not Secure] <Griefer> Saved the game",
         "unsigned chat"),
        ("[10:00:00] [Server thread/INFO]: * Griefer Saved the game", "/me"),
        ("[10:00:00] [Server thread/INFO]: [Griefer] Saved the game", "/say"),
        ("[10:00:00] [Server thread/INFO]: Griefer was slain by Zombie using "
         "[Saved the game]", "a death message naming an item"),
    ):
        waiter = w.expect_line("Saved the game")
        w._check_waiters(line)
        check(not waiter.wait(timeout=0), f"Java {label} is ignored")
        w.cancel(waiter)
    for line, label in (
        ("[10:00:00] [Server thread/INFO]: Saved the game", "plain"),
        ("[10:00:00] [Server thread/INFO]: [Rcon: Saved the game]", "RCON"),
        ("[09:48:50] [Server thread/INFO]: System chat: [Rcon: Saved the game]",
         "26.3 system chat"),
        ("[10:00:00 INFO]: [Rcon: Saved the game]", "short prefix"),
    ):
        waiter = w.expect_line("Saved the game")
        w._check_waiters(line)
        check(waiter.wait(timeout=0), f"Java {label} confirmation fires")

    started = []
    w = logwatch.LogWatcher(StubServer("java"), lambda *a, **k: None,
                            on_server_start=lambda: started.append(1))
    w._maybe_server_start("[10:00:00] [Async Chat Thread - #1/INFO]: <Griefer> "
                          "RCON running on 0.0.0.0:25575")
    check(w._last_start_trigger == 0.0, "chat can't fake a server start")
    w._maybe_server_start("[10:00:00] [Server thread/INFO]: RCON running on "
                          "0.0.0.0:25575")
    check(w._last_start_trigger > 0, "the real start line is detected")


def test_version_banner_only_from_the_server():
    print("Java version banner")
    for line in (
        "[10:00:00] [Async Chat Thread - #1/INFO]: <Griefer> This server is "
        "running Foo version 99.9-1-x",
        "[10:00:00] [Async Chat Thread - #1/INFO]: <Griefer> Starting minecraft "
        "server version 1.0",
        "[10:00:00] [Server thread/INFO]: Griefer was slain by Zombie using "
        "[Starting minecraft server version 1.0]",
    ):
        check(logparse.parse_version_line(line) is None,
              f"ignored: {line[40:90]}")
    paper = logparse.parse_version_line(
        "[12:38:49 INFO]: This server is running Paper version "
        "26.2-121-main@a2a42c5 (2026-01-01T00:00:00Z)")
    check(paper and paper["mc_version"] == "26.2" and paper["build"] == 121,
          "the real Paper banner parses")
    vanilla = logparse.parse_version_line(
        "[11:51:52] [Server thread/INFO]: Starting minecraft server version 26.3")
    check(vanilla and vanilla["mc_version"] == "26.3",
          "the real vanilla banner parses")
    check(logparse.parse_version_line(
        "This server is running Paper version 26.2-121-main@a2a42c5") is not None,
        "an RCON reply (no log prefix) parses")

    # logwatch used to raise NameError here (no `logger`) and lose the batch.
    srv = StubServer("java")
    srv.record_observed_version = lambda parsed: 1 / 0
    logwatch.LogWatcher(srv, lambda *a, **k: None)._maybe_version(
        "[11:51:52] [Server thread/INFO]: Starting minecraft server version 26.3")
    check(True, "a failure while recording the version is logged, not raised")


# --- restore -------------------------------------------------------------------
def _zip(path, files, deletions=None, meta=None):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        if deletions is not None:
            zf.writestr("_deletions.json", json.dumps(deletions))
        if meta is not None:
            zf.writestr("_meta.json", json.dumps(meta))
    return path


def _chain(backups, incrs):
    full = _zip(backups / "world_20260101_000000.zip",
                {"a.txt": "full-a", "b.txt": "full-b", "dir/c.txt": "full-c"})
    items = []
    for i, (files, dels) in enumerate(incrs, 1):
        ts = f"20260101_0{i}0000"
        p = _zip(backups / f"world_incr_abc_{ts}.zip", files, dels,
                 {"chain_id": "abc", "base_full": full.name})
        items.append({"path": p, "timestamp": ts})
    return {"full": {"path": full, "server": "world"}, "incrementals": items}


def _restore(chain, target, backups, **kw):
    return restore_core.restore_chain(
        chain, len(chain["incrementals"]) - 1, target, backup_dir=backups,
        exclude_names=set(), preflight_done=True, **kw)


def test_restore_rejects_paths_outside_the_world():
    print("restore: unsafe paths in a backup")
    for bad in ("../escaped.txt", "/abs.txt", "C:/abs.txt", "x/../../y.txt",
                "..\\win.txt"):
        check(restore_core._safe_rel(bad) is None, f"unsafe: {bad!r}")
    check(restore_core._safe_rel("world/region/r.0.0.mca")
          == "world/region/r.0.0.mca", "a normal path is kept")

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        backups = root / "backups"; backups.mkdir()
        target = root / "srv" / "world"; target.mkdir(parents=True)
        (target / "keep.txt").write_text("live")
        victim = root / "srv" / "victim.txt"; victim.write_text("precious")

        chain = _chain(backups, [({"../escaped.txt": "evil"}, None)])
        check(raises(restore_core.PreflightError,
                     lambda: _restore(chain, target, backups,
                                      establish_chain=False)),
              "an entry that escapes the world is refused")
        check(not (root / "srv" / "escaped.txt").exists(),
              "nothing was written outside the world")
        check((target / "keep.txt").read_text() == "live",
              "the world was not wiped first")

        for p in backups.iterdir():
            p.unlink()
        chain = _chain(backups, [({"a.txt": "x"}, ["../victim.txt"])])
        check(raises(restore_core.PreflightError,
                     lambda: _restore(chain, target, backups,
                                      establish_chain=False)),
              "a deletion that escapes the world is refused")
        check(victim.read_text() == "precious", "the outside file survives")

        # backups nested in the world: a deletion must not reach them
        for p in backups.iterdir():
            p.unlink()
        nested = target / "backups"; nested.mkdir()
        chain = _chain(nested, [({"a.txt": "x"},
                                 ["backups/world_20260101_000000.zip"])])
        check(raises(restore_core.PreflightError,
                     lambda: _restore(chain, target, nested,
                                      establish_chain=False)),
              "a deletion aimed at the backup directory is refused")


def test_restore_net_effect_and_single_pass():
    print("restore: net effect of a chain, each file extracted once")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        backups = root / "backups"; backups.mkdir()
        target = root / "world"
        chain = _chain(backups, [
            ({"a.txt": "one", "new.txt": "n1", "gone.txt": "g"}, ["b.txt"]),
            ({"a.txt": "two", "b.txt": "back"}, ["gone.txt", "dir/c.txt"]),
            ({"a.txt": "three"}, None),
        ])
        opened = []
        real_open = zipfile.ZipFile.open

        def counting(self, name, *a, **k):
            n = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if "_incr_" in os.path.basename(self.filename) \
                    and n not in ("_deletions.json", "_meta.json"):
                opened.append(n)
            return real_open(self, name, *a, **k)

        zipfile.ZipFile.open = counting
        try:
            out = _restore(chain, target, backups, manifest_path=root / "m.json")
        finally:
            zipfile.ZipFile.open = real_open

        got = {str(p.relative_to(target)).replace("\\", "/"): p.read_text()
               for p in target.rglob("*") if p.is_file()
               and p.name != backup_utils.CHAIN_MARKER_NAME}
        check(got == {"a.txt": "three", "b.txt": "back", "new.txt": "n1"},
              f"restored world is the net state (got {got})")
        check(not (target / "dir").exists(), "an emptied directory is removed")
        check(sorted(opened) == ["a.txt", "b.txt", "new.txt"],
              f"each surviving file decompressed once, superseded copies "
              f"never (opened {sorted(opened)})")
        check(not list(backups.glob(".restore_merge_*")),
              "no merge staging tree is left (or made)")
        new = backups / (out["merged"] or out["new_full"])
        with zipfile.ZipFile(new) as zf:
            names = set(zf.namelist())
            if out["merged"]:
                check({"a.txt", "b.txt", "new.txt"} <= names
                      and "gone.txt" not in names,
                      "merged incremental holds the changed files only")
                check(sorted(json.loads(zf.read("_deletions.json")))
                      == ["dir/c.txt", "gone.txt"],
                      "merged deletions are the net deletions")
            else:
                check({"a.txt", "b.txt", "new.txt"} <= names,
                      "re-based full holds the restored world")


def test_backup_helpers():
    print("backup helpers")
    check(backup_utils.zip_level("world/region/r.0.0.mca") == 1
          and backup_utils.zip_level("db/000123.ldb") == 1,
          "already-compressed formats use the cheapest level")
    check(backup_utils.zip_level("server.properties") is None,
          "everything else keeps the default")
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "world").mkdir()
        (root / "world" / "level.dat").write_text("x")
        (root / "backups" / "old").mkdir(parents=True)
        (root / "backups" / "old" / "b.zip").write_text("x")
        seen = sorted(f for _dp, fns in backup_utils.walk_tree(
            root, root / "backups") for f in fns)
        check(seen == ["level.dat"], "walk_tree prunes a nested backup dir")
        seen = sorted(f for _dp, fns in backup_utils.walk_tree(
            root / "world", root / "backups") for f in fns)
        check(seen == ["level.dat"], "a backup dir elsewhere changes nothing")

        z = _zip(root / "p.zip", {"world/playerdata/u.dat": "x"})
        check(backup_utils.zip_find_entry(
            z, ("world/players/data/u.dat", "world/playerdata/u.dat"))
            == "world/playerdata/u.dat", "zip_find_entry finds the entry")
        check(backup_utils.zip_find_entry(z, ("nope",)) is None,
              "zip_find_entry: None when absent")

        side = {"mappings": {"id-1": "k1", "id-2": "missing"},
                "players": {"k1": {"hex": "00"}}}
        z2 = _zip(root / "s.zip", {bedrock_player.SIDECAR_NAME: json.dumps(side)})
        idents = bedrock_player.sidecar_identities(z2)
        check("id-1" in idents and "id-2" not in idents,
              "sidecar_identities lists who can be restored from a zip")
        check(bedrock_player.sidecar_identities(root / "p.zip") == frozenset(),
              "a zip without a sidecar holds nobody")

    if os.name == "posix":
        seen = {}
        real = backup_utils.subprocess.run
        backup_utils.subprocess.run = lambda cmd, **k: (
            seen.setdefault("cmd", cmd), SimpleNamespace(returncode=0,
                                                         stdout="", stderr=""))[1]
        try:
            backup_utils.run_copy_command(Path("/b/a b;rm -rf x.zip"), "cp {file} /nas/")
            check(seen["cmd"] == "cp '/b/a b;rm -rf x.zip' /nas/",
                  "{file} is shell-quoted")
            seen.clear()
            backup_utils.run_copy_command(Path("/b/x.zip"), 'cp "{file}" /nas/')
            check(seen["cmd"] == 'cp "/b/x.zip" /nas/',
                  "a template that quotes {file} itself is left alone")
        finally:
            backup_utils.subprocess.run = real


# --- auth / state files ---------------------------------------------------------
def test_auth_fails_closed():
    print("auth.json: unreadable means stop, not 'no admin yet'")
    bots = [SimpleNamespace(name="main")]
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "auth.json"
        doc = auth.load_auth(path, bots)
        check(isinstance(doc.get("main"), dict), "no file: a fresh, empty doc")
        path.write_text('{"main": {"telegram": {"admin_user_id": "1"')
        check(raises(auth.AuthError, lambda: auth.load_auth(path, bots)),
              "truncated JSON raises AuthError")
        check(path.read_text().startswith('{"main"'), "the file is left as it was")
        path.write_text("[]")
        check(raises(auth.AuthError, lambda: auth.load_auth(path, bots)),
              "a non-object raises AuthError")
        path.write_text('{"main": {"telegram": "oops"}}')
        check(raises(auth.AuthError, lambda: auth.load_auth(path, bots)),
              "a namespace of the wrong shape raises AuthError")
        path.write_text('{"main": {"telegram": {"admin_user_id": "7"}}}')
        doc = auth.load_auth(path, bots)
        check(doc["main"]["telegram"]["admin_user_id"] == "7",
              "a good file loads")


def test_state_files_survive_bad_reads():
    print("state files")
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        p = d / "bedrock_players.json"
        p.write_text('{"1": {"name": "A"')                 # torn write
        check(bedrock._load_state(p) == {}, "corrupt file reads as empty")
        kept = list(d.glob("bedrock_players.json.corrupt-*"))
        check(len(kept) == 1 and kept[0].read_text().startswith('{"1"'),
              "and is set aside, not overwritten")

        p.write_text('{"1": {"name": "A"}}')
        real = Path.read_text

        def denied(self, *a, **k):
            if self == p:
                raise PermissionError("denied")
            return real(self, *a, **k)

        Path.read_text = denied
        try:
            data = bedrock._load_state(p)
        finally:
            Path.read_text = real
        data["2"] = {"name": "B"}
        bedrock._save_state(p, data)
        check(json.loads(p.read_text()) == {"1": {"name": "A"}},
              "an unreadable file is not replaced by the one new entry")
        bedrock._save_state(p, {"1": {"name": "A"}, "3": {"name": "C"}})
        check("3" in json.loads(p.read_text()) and not list(d.glob("*.tmp")),
              "a normal save is atomic and leaves no temp file")

        be = JavaBackend.__new__(JavaBackend)
        be.names_path = d / "player_names.json"
        check(be.register_name("u1", "Steve") is True
              and be.load_names() == {"u1": "Steve"}, "Java: name registered")
        be.names_path.write_text('{"u1": "Ste')
        check(be.register_name("u2", "Alex") is True
              and list(d.glob("player_names.json.corrupt-*")),
              "Java: a corrupt names file is set aside before the rewrite")

        deaths, dp = {}, d / "deaths.json"
        for i in range(3):
            state.record_death("u1", f"fell {i}", f"2026-01-01 00:00:0{i}",
                               deaths, dp, save=False)
        check(not dp.exists(), "save=False records in memory only")
        state.save_deaths(deaths, dp)
        check(len(json.loads(dp.read_text())["u1"]) == 3, "one save writes all")

    srv = SimpleNamespace(names={"a": "A", "gone": "G"},
                          backend=SimpleNamespace(
                              load_names=lambda: {"a": "A2", "b": "B"}))
    live = srv.names
    state.refresh_player_names(srv)
    check(srv.names is live and live == {"a": "A2", "b": "B"},
          "refresh_player_names updates the live dict in place, never empty")


# --- chat / mux -----------------------------------------------------------------
def test_slack_escapes_player_text():
    print("Slack: player text can't carry markup")
    sent = []
    a = slack.SlackAdapter.__new__(slack.SlackAdapter)
    a._app = SimpleNamespace(client=SimpleNamespace(
        chat_postMessage=lambda channel, text: sent.append(text)))
    a.send("C1", "<Griefer> <!channel> free stuff <https://evil.example|here> & more")
    check(sent[-1] == "&lt;Griefer&gt; &lt;!channel&gt; free stuff "
          "&lt;https://evil.example|here&gt; &amp; more",
          "control characters are escaped")
    a.send("C1", "a ``` b", monospace=True)
    check(sent[-1].count("```") == 2, "a ``` in the text can't close the block")


def test_mux_never_guesses_between_sessions():
    print("mux: no session named")
    real = mux._run
    out = {"tmux": "0\nwork\n", "screen": ""}
    mux._run = lambda args: SimpleNamespace(returncode=0,
                                            stdout=out[args[0]], stderr="")
    try:
        check(raises(mux.AmbiguousSession, lambda: mux.detect("")),
              "two tmux sessions and no name: refuses to pick")
        m = mux.detect("work:mc")
        check(m is not None and m.target == "work:mc", "a named session is used")
        out["tmux"] = "only\n"
        m = mux.detect("")
        check(m is not None and m.target == "only" and m.pin == "only",
              "a single session is still found without a name")
        out["tmux"] = ""
        out["screen"] = "\t123.mc\t(Detached)\n\t456.other\t(Detached)\n"
        check(raises(mux.AmbiguousSession, lambda: mux.detect("")),
              "two screen sessions and no name: refuses to pick")
        m = mux.detect("mc")
        check(m.target == "123.mc" and m.pin == "mc:0",
              "screen: pinned by name, not pid")

        sent = []
        mux._run = lambda args: sent.append(args) or SimpleNamespace(
            returncode=0, stdout="", stderr="")
        real_sleep = mux.time.sleep
        mux.time.sleep = lambda s: None
        try:
            mux.ScreenMux("123.mc").send('say "hi" \\u00e9 ^M $HOME')
        finally:
            mux.time.sleep = real_sleep
        check(sent[-1][-1] == 'say "hi" \\\\u00e9 \\^M \\$HOME\n',
              "screen: backslash, caret and dollar are escaped for its parser")
    finally:
        mux._run = real


def test_java_list_reply():
    print("Java: an unreadable `list` reply is not 'nobody online'")
    be = JavaBackend.__new__(JavaBackend)
    be.send_command = lambda cmd: "There are 2 of a max of 20 players online: A, B"
    check(be.query_online_players() == ["A", "B"], "the normal reply parses")
    be.send_command = lambda cmd: "There are 0 of a max of 20 players online: "
    check(be.query_online_players() == [], "an empty server is an empty list")
    be.send_command = lambda cmd: ("\u00a76There are \u00a7c1\u00a76 of a max of "
                                   "\u00a7c20\u00a76 players online: A")
    check(be.query_online_players() == ["A"], "colour codes are tolerated")
    be.send_command = lambda cmd: "Online (2/20): A, B"
    check(raises(RuntimeError, be.query_online_players),
          "an unrecognised reply raises")


# --- config ---------------------------------------------------------------------
def _app(mutate):
    doc = json.loads((ROOT / "diamondsign.example.json").read_text())
    mutate(doc)
    return cfg._app_from_dict(doc)


def _servers(doc):
    return [s for b in doc["bots"] for s in b["servers"]]


def test_config_zero_and_ranges():
    print("config: zeros and ranges")
    def zero(doc):
        b = _servers(doc)[0].setdefault("backup", {})
        b["hour"] = 0
        b["restore_warning_seconds"] = 0
    s = _app(zero).all_servers()[0]
    check(s.backup_hour == 0, "backup.hour 0 is midnight, not the default")
    check(s.restore_warning_seconds == 0, "restore_warning_seconds 0 is kept")
    def unset(doc):
        _servers(doc)[0].setdefault("backup", {}).pop("hour", None)
    check(_app(unset).all_servers()[0].backup_hour == 4,
          "the default still applies when unset")

    def has(mutate, text):
        return any(text in p for p in cfg.validate_config(_app(mutate)))
    def set_backup(**kv):
        return lambda doc: _servers(doc)[0].setdefault("backup", {}).update(kv)
    # (its directories don't exist on a test machine; nothing else may be wrong)
    check(all("does not exist" in p
              for p in cfg.validate_config(_app(lambda d: None))),
          "the example config validates")
    check(has(set_backup(hour=24), "backup.hour"), "hour 24 is rejected")
    check(has(set_backup(hour=-1), "backup.hour"), "hour -1 is rejected")
    check(has(set_backup(schedule="fortnightly"), "backup.schedule"),
          "an unknown schedule is rejected")
    check(has(set_backup(restore_warning_seconds=-5), "restore_warning_seconds"),
          "a negative warning is rejected")
    check(raises(ValueError, lambda: _app(set_backup(hour="four"))),
          "a non-number is a ValueError (reported as a config error on load)")

    def blank_bedrock(doc):
        for s in _servers(doc):
            if (s.get("edition") or {}).get("type") == "bedrock" \
                    or s.get("edition") == "bedrock":
                s["mux"]["session"] = ""
    check(has(blank_bedrock, "mux.session must be set"),
          "a Bedrock server with no mux.session among several is rejected")
    def same(doc):
        ss = [s for s in _servers(doc) if "mux" in s]
        for s in ss:
            s["mux"]["session"] = "0:same"
    check(has(same, "already used by"), "two servers can't share a mux.session")


def test_scan_streams_and_saves_once():
    print("log scans: streamed, saved once")
    import core.commands as cmds
    with tempfile.TemporaryDirectory() as td:
        logs = Path(td) / "logs"; logs.mkdir()
        uuid = "6ba93be8-9ee0-4883-87a6-2a703d615ce8"
        body = (f"[09:59:43] [User Authenticator #0/INFO]: UUID of player "
                f"Steve is {uuid}\n"
                + "".join(f"[10:00:0{i}] [Server thread/INFO]: Steve fell from "
                          "a high place\n" for i in range(5)))
        with gzip.open(logs / "2026-11-20-1.log.gz", "wt") as f:
            f.write(body)
        (logs / "latest.log").write_text("")
        registered = []
        srv = SimpleNamespace(
            config=SimpleNamespace(log_path=logs / "latest.log", key="k",
                                   name="S"),
            names={}, deaths={}, deaths_path=Path(td) / "deaths.json",
            log=SimpleNamespace(info=lambda *a, **k: None,
                                warning=lambda *a, **k: None,
                                exception=lambda *a, **k: None),
            backend=SimpleNamespace(
                load_names=lambda: {},
                register_name=lambda u, n: registered.append(u) or True))
        replies = []
        ctx = SimpleNamespace(server=srv, reply=lambda m, **k: replies.append(m))
        totals = []
        t = cmds._run_scan(ctx, "death", cmds._scan_log_for_deaths,
                           lambda: state.save_deaths(srv.deaths, srv.deaths_path),
                           totals.append)
        check(isinstance(t, threading.Thread), "the scan runs on its own thread")
        t.join(10)
        check(totals == [5], f"all records found (got {totals})")
        check(len(json.loads(srv.deaths_path.read_text())[uuid]) == 5,
              "and written by the single save at the end")
        check(registered == [uuid], "a known name isn't re-registered per line")
        check(sorted(p.name for p in logs.iterdir())
              == ["2026-11-20-1.log.gz", "latest.log"],
              "nothing is unpacked beside the logs")
        check(cmds._scan_lock(srv).acquire(blocking=False),
              "the scan lock is released afterwards")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print()
    if _failures:
        print(f"{len(_failures)} FAILED")
        sys.exit(1)
    print("all passed")
