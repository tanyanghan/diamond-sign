<p align="center">
  <img width="384" height="384" alt="Diamond Sign" src="assets/diamond_sign_384x384.png" />
</p>

# Diamond Sign

A chat bot that watches your Minecraft server(s) and keeps you in the loop from
**Telegram** and/or **Slack** — player join/leave, deaths, in-game chat, stats,
and automated backups with point-in-time restore. Works with **Java** and
**Bedrock** dedicated servers, and one process can front **multiple servers** and
run **multiple bots** at once.

**Highlights**

- **Notifications** to Telegram and/or Slack (both at once): join/leave, deaths,
  achievements, and a one-way in-game **chat relay**.
- **Player stats & playtime** leaderboards, and a known-player list.
- **Backups** — scheduled full backups plus space-efficient incrementals while
  players are online, with optional off-server copy.
- **Restore** — roll back the whole world to any backup point (the bot stops and
  restarts the server for you), or restore a **single player** without touching
  anyone else.
- **`/allowlist`** — manage the server's whitelist/allowlist from chat.
- **Multi-tenant** — one process serves any mix of bots × servers; commands are
  answered where they're sent, announcements go to the chats bound to each server.

### What works on each edition

| Feature | Java | Bedrock |
|---|:---:|:---:|
| Join / leave notifications | ✓ | ✓ |
| Player stats & `/playtime` | ✓ | ✓ |
| Full + incremental backups | ✓ | ✓ |
| Whole-world restore | ✓ — needs `mux` set (below) | ✓ |
| Per-player restore | ✓ | ✓ |
| `/allowlist` | ✓ | ✓ |
| Version monitoring + `/update_server` | ✓ — Paper or vanilla | ✓ — Bedrock Dedicated Server |
| World seed (`/seed`) | ✓ — `seed` over RCON | ✓ — read from `level.dat` (BDS has no `seed` command) |
| Death notifications | ✓ | ✓ — needs the [behavior pack](#bedrock-chat--death-events) |
| In-game chat relay | ✓ | ✓ — needs the [behavior pack](#bedrock-chat--death-events) |
| Achievements | ✓ | ✗ — Xbox-bound, not exposed to servers |

> **Host requirement:** the Minecraft **server** must run on **Linux** (Windows
> file locking breaks backup zips, e.g. `session.lock`, and buffered log writes
> make command confirmations unreliable). The bot is developed and run on Linux
> too; it drives servers via tmux/screen, RCON, and POSIX signals.

---

## Quick start

1. **Install**
   ```bash
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

2. **Configure** — the bot reads a single JSON file, **`diamondsign.json`**, next
   to `bot.py`. The fastest way to get a template:
   ```bash
   cp diamondsign.example.json diamondsign.json    # then edit it
   ```
   A minimal single-bot / single-server config:
   ```json
   {
     "version": 1,
     "bots": [
       {
         "name": "default",
         "platforms": ["telegram"],
         "telegram": { "bot_token": "123456:your-telegram-token" },
         "servers": [
           {
             "name": "survival",
             "edition": { "type": "java", "rcon": { "password": "your_rcon_password" } },
             "minecraft_dir": "/srv/survival",
             "backup": { "dir": "~/backup/survival",
                         "incremental": { "enabled": true } }
           }
         ]
       }
     ]
   }
   ```
   See [Configuration](#configuration) for every field, and
   [Multiple servers & bots](#multiple-servers--bots) for multi-server setups.

3. **Run**
   ```bash
   python bot.py                # run every configured bot
   python bot.py --only default # run just one bot (per-process isolation)
   ```

4. **Claim & authorise** — DM the bot to become its admin, then whitelist a group
   to receive notifications. See [Authorising chats](#authorising-chats).

Then set up your [chat platform](#connecting-a-chat-platform) and
[Minecraft server](#connecting-your-minecraft-server) (next two sections).

---

## Configuration

Everything lives in **`diamondsign.json`**: a list of **bots**, each a chat
identity (one Telegram bot and/or one Slack app) fronting a list of **servers**.

```jsonc
{
  "version": 1,
  "low_disk_warn": "4x",              // warn the admin below this much free
                                         // space: "4x" = 4 x the full backup
                                         // size, or a number of GB (e.g. 50)
  "low_disk_prune": "2x",             // prune surplus old backups below this
                                         // ("2x", or GB); keep it >= "1x"
  "bots": [
    {
      "name": "default",                 // unique; namespaces this bot's auth
      "platforms": ["telegram", "slack"],// which adapters to run
      "telegram": { "bot_token": "123:ABC" },
      "slack":    { "bot_token": "xoxb-…", "app_token": "xapp-…" },
      "servers": [
        {
          "name": "survival",            // UNIQUE across the whole file, and used
                                         // verbatim as the data-dir key and the
                                         // /use & /chats authorize argument — so it must
                                         // be filesystem-safe: letters, digits,
                                         // '.', '_', '-' (NO spaces). Defaults to
                                         // the world's level-name (slugified).
          "edition": {                   // edition-specific settings, nested here:
            "type": "java",              //   "java" (default) or "bedrock"
            "rcon": { "password": "…", "host": "localhost", "port": 25575 },
                                         //   Java only — RCON command transport
            "server_jar": "server.jar",  //   Java only — the jar /update_server
                                         //   overwrites, relative to minecraft_dir.
                                         //   Keep it fixed and mux.start_cmd never
                                         //   changes when the version does.
            "flavor": "paper"            //   Java only — "paper" | "vanilla",
                                         //   which upstream to follow. Omit to
                                         //   auto-detect from the running server.
            // Bedrock uses these two instead of rcon:
            //   "type": "bedrock",
            //   "bedrock_script_events": false,// deaths/chat via the behavior pack
            //   "console_log": null            // captured-stdout path (null → <dir>/console.log)
          },
          "minecraft_dir": "/srv/survival",
          "mux": { "session": "", "start_cmd": "" },  // shared: Bedrock's console
                                         // transport, and Java's optional /restore restart
          "chat_relay": false,           // shared: relay in-game chat to the chats
                                         // (on Bedrock also needs bedrock_script_events)
          "updates": {
            "enabled": true,             // watch for new server releases
            "pin_mc_version": false      // true = only newer BUILDS of the
                                         // Minecraft version you already run,
                                         // never a version jump (which migrates
                                         // the world irreversibly)
          },
          "backup": {
            "dir": "~/backup/survival",
            "schedule": "daily",         // daily | weekly (Mon) | monthly (1st)
            "hour": 4,                   // 0–23, scheduled-backup hour
            "copy_cmd": "",              // off-server copy; "{file}" → zip path
            "keep_full": 2,              // full backups kept (+ their incrementals);
                                         // 0 = never delete old backups
            "pre_restore_backup": false, // /restore: back up current world first
            "restore_warning_seconds": 15,
            "incremental": { "enabled": true, "interval_minutes": 15 }
          }
        }
      ]
    }
  ]
}
```

The config is validated on start; it stops with a clear list of problems if
anything required is missing or a server `name` isn't filesystem-safe. Secrets
(`diamondsign.json`, `auth.json`) are git-ignored.

---

## Connecting a chat platform

A bot's `platforms` selects which adapters run; the bot serves them **all at
once** from one process. Commands are answered on the platform they arrive on;
announcements go to the chats bound to the relevant server. A `/backup` (or
restore) started while one is already running on that server replies "already in
progress" — per-server backups are serialised.

### Telegram

Long-polling — no public URL needed. Create a bot with
[@BotFather](https://t.me/BotFather) and put the token in the bot's
`telegram.bot_token`, with `"telegram"` in `platforms`.

To get the `/` command menu in Telegram, send `/setcommands` to @BotFather,
pick your bot, and paste this list (keep it in sync with the Slack manifest
below when commands change):

```
online - Show server status and who's online
list - List known players
seed - Show the world seed
update_server - Check for and install a new server version
stats - Player statistics
playtime - Playtime leaderboard
achievements - Player achievements
deaths - Death history
death_summary - Deaths grouped by cause
say - Send a message to players in game
scan_achievements - Scan logs for achievements
scan_deaths - Scan logs for deaths
backup - Trigger a backup now
allowlist - Manage the allow/whitelist
restore_player - Restore one player
restore - Restore the whole world (stops + restarts the server)
start - Start the server if it's offline
chat_id - Show this chat's ID and your user ID
use - Pick the server your commands act on
chats - List/authorize/revoke/pause chats
mods - List/add/remove moderators
commands - Show commands
```

(The names match the Slack manifest below exactly: every command is the same
on both platforms.)

### Slack

Uses **Socket Mode** (an outbound websocket), so no public URL or webhook is
needed — it works behind NAT like Telegram. Add `"slack"` to `platforms` and set
both `slack.bot_token` (`xoxb-…`) and `slack.app_token` (`xapp-…`).

1. Create an app at <https://api.slack.com/apps> → **From an app manifest**,
   select your workspace, choose the **JSON** tab, and paste the manifest below
   (it declares every slash command and the scopes).
2. **Basic Information → App-Level Tokens →** generate a token with the
   `connections:write` scope → that's `slack.app_token` (`xapp-…`).
3. **Install App** to your workspace → **Bot User OAuth Token** is
   `slack.bot_token` (`xoxb-…`).
4. Invite the bot to each channel you want notifications in (`/invite @yourbot`).
   `chat:write.public` lets it also post to public channels it hasn't joined.

```json
{
  "display_information": {
    "name": "Diamond Sign"
  },
  "features": {
    "bot_user": {
      "display_name": "Diamond Sign",
      "always_online": true
    },
    "slash_commands": [
      { "command": "/online", "description": "Show online players", "should_escape": false },
      { "command": "/list", "description": "List known players", "should_escape": false },
      { "command": "/seed", "description": "Show the world seed", "should_escape": false },
      { "command": "/update_server", "description": "Check for and install a new server version", "should_escape": false },
      { "command": "/stats", "description": "Player statistics", "should_escape": false },
      { "command": "/playtime", "description": "Playtime leaderboard", "should_escape": false },
      { "command": "/achievements", "description": "Player achievements", "should_escape": false },
      { "command": "/deaths", "description": "Death history", "should_escape": false },
      { "command": "/death_summary", "description": "Deaths grouped by cause", "should_escape": false },
      { "command": "/say", "description": "Send a message to players in game", "should_escape": false },
      { "command": "/scan_achievements", "description": "Scan logs for achievements", "should_escape": false },
      { "command": "/scan_deaths", "description": "Scan logs for deaths", "should_escape": false },
      { "command": "/backup", "description": "Trigger a backup now", "should_escape": false },
      { "command": "/allowlist", "description": "Manage the allow/whitelist", "should_escape": false },
      { "command": "/restore_player", "description": "Restore one player", "should_escape": false },
      { "command": "/restore", "description": "Restore the whole world (stops + restarts the server)", "should_escape": false },
      { "command": "/start", "description": "Start the server if it's offline", "should_escape": false },
      { "command": "/chat_id", "description": "Show this chat's ID", "should_escape": false },
      { "command": "/use", "description": "Pick the server your commands act on", "should_escape": false },
      { "command": "/chats", "description": "List/authorize/revoke/pause chats", "should_escape": false },
      { "command": "/mods", "description": "List/add/remove moderators", "should_escape": false },
      { "command": "/commands", "description": "Show commands", "should_escape": false }
    ]
  },
  "oauth_config": {
    "scopes": {
      "bot": ["commands", "chat:write", "chat:write.public"]
    }
  },
  "settings": {
    "socket_mode_enabled": true,
    "org_deploy_enabled": false
  }
}
```

> **Why `/online`, `/commands` and `/say` instead of `/status`, `/help` and
> `/msg`?** Slack reserves those names for its own built-in commands and rejects
> an app manifest that tries to register them ("invalid name"). So the bot uses
> the Slack-safe names on every platform, and every command is identical across
> Telegram and Slack.

Slack uses string IDs (`U…` users, `C…`/`D…` channels), which `/chats authorize`
and `auth.json` handle automatically.

---

## Connecting your Minecraft server

Each server's `edition` is a nested object whose `type` is `java` or `bedrock`,
holding that edition's settings (Java: `rcon`; Bedrock: `bedrock_script_events`,
`console_log`). The two editions differ in how the bot sends commands to the
server. Settings that apply to both — `mux` and `chat_relay` — sit at the server
top level, alongside `edition`.

### Java (RCON)

The bot drives a Java server over **RCON** (used for backups, `/list`,
`/allowlist`, …). Enable it:

1. In `server.properties`:
   ```
   enable-rcon=true
   rcon.port=25575
   rcon.password=your_password
   ```
2. Restart the server.
3. Set the same password in the server's `edition.rcon.password` (and
   `edition.rcon.port`/`edition.rcon.host` if not the defaults).
   With more than one Java server, set `edition.rcon.port` on **each**:
   they all default to `25575`, and two servers sharing an RCON endpoint
   makes each answer for the other's liveness and sends each one's
   commands to the other. Diamond Sign refuses to start on that.

To also use **`/restore` and `/start`** (whole-world restore / bring-up), Java
needs a way to *restart* the JVM — RCON can stop it but can't relaunch it. Run the
server under tmux/screen and set the server's `mux`:

```jsonc
"mux": { "session": "0:survival",
         "start_cmd": "cd /srv/survival && java -Xmx4G -jar server.jar nogui" }
```

The bot stops it via RCON `stop` and restarts it by typing `start_cmd` into that
session. Without `mux`, everything else works and `/restore`/`/start` are refused
with a clear message.

#### Securing the RCON port

RCON transmits passwords and commands in plaintext. If your server is
network-accessible, block the RCON port from outside so only the local bot can
use it.

```bash
# Allow RCON on localhost only, drop all other connections to the port
sudo iptables -A INPUT -i lo -p tcp --dport 25575 -j ACCEPT
sudo iptables -A INPUT -p tcp --dport 25575 -j DROP

# Persist across reboots
sudo apt install iptables-persistent
sudo netfilter-persistent save
```

To remove the block later:
```bash
sudo iptables -D INPUT -p tcp --dport 25575 -j DROP
sudo iptables -D INPUT -i lo -p tcp --dport 25575 -j ACCEPT
sudo netfilter-persistent save        # update saved rules
```
Verify with `sudo iptables -L INPUT -n --line-numbers`.

### Bedrock

Bedrock Dedicated Server (BDS) has **no RCON**, and its console is terser than
Java's. Run the server inside a terminal multiplexer (tmux or screen — byobu
wraps either) so the bot can type commands on its stdin.

**Command injection.** The bot sends commands via the tmux/screen session hosting
the server. Name it with the server's `mux.session`. Left blank, the bot uses the
session only if it is the **only** tmux/screen session running and this is the only
server in the config; it never picks one of several, because what it types there
includes `stop`, Ctrl-C and the start command. If no session is found, the bot logs
a clear message and skips that server. The bot must run as the **same user** that owns the session (it can only
see that user's sessions).

**Setting `mux.session`.** This is the session **name**, not the multiplexer type
— `"tmux"` is wrong. Set:

- `"session": "<session>"` — e.g. `"1"`
- `"session": "<session>:<window>"` — pin a specific window (recommended)
- `"session": "<session>:<window>.<pane>"` — pin a window and pane

Pinning the window is recommended because byobu uses **grouped tmux sessions**
(e.g. `1` and `1-8` sharing windows), where the active-window pointer shifts as
you navigate — so a bare session target can send a command to whatever window
you're viewing. Find the session and window with:

```bash
tmux list-sessions                 # session names, e.g. "1"
tmux list-windows -t 1             # window index + name, e.g. "0: bedrock"
```

If BDS runs in the window named `bedrock` of session `1`, set
`"session": "1:bedrock"` (the **name** is more robust than the index `1:0`, which
shifts if windows are reordered). On startup the log shows
`Detected tmux session for command injection: 1:bedrock`. For `screen`, the form
is `"<session>:<window-number>"`.

**Capturing output.** BDS writes to stdout, not `logs/latest.log`. Launch it so
its output is captured to a file the bot tails (default
`minecraft_dir/console.log`, override with `edition.console_log`), e.g. inside
your tmux/screen window:
```bash
./bedrock_server 2>&1 | tee -a console.log
```
The server's `mux.start_cmd` defaults to exactly this launch (used to relaunch BDS
after a restore); override only for a non-standard launch.

Bedrock also has a few edition-specific features and limitations — see
[Bedrock specifics](#bedrock-specifics).

---

## Multiple servers & bots

One process runs **any mix of bots × servers** from `diamondsign.json`:

- **One bot, many servers** — add more entries to a bot's `servers`. The bot
  routes each server's events to the chats **bound** to that server, and
  server-scoped commands (`/backup`, `/restore`, …) target a server you pick with
  **`/use <server>`** (or the channel's binding). `/chats authorize <chat_id>
  <server>` binds a chat to a server. (`/online` is the exception: in a DM it lists
  every server you can act on — all of them for the admin, a moderator's granted
  ones — so it never needs `/use`.)
- **Many bots** — add more entries to `bots` (e.g. a separate Telegram bot per
  community). Each bot has its own tokens, its own admin, and its own slice of
  `auth.json`. All run in one process with independent pollers (N tokens = N
  pollers, no conflict).
- **Per-process isolation** — `python bot.py --only <bot>` runs a single bot, for
  a systemd-unit-per-bot deployment.

On a **single-server bot** none of this is visible: commands act on the only
server implicitly and announcements fan out to every authorised chat.

Per-server state never collides: each server's files live under
`data/<name>/` (see [Runtime state](#runtime-state)).

---

## Authorising chats

Authorisation is **per bot, per platform** (each has its own admin and whitelist,
stored namespaced in `auth.json`). On each platform you use:

1. Send the bot a private message / DM — the first sender becomes that bot's
   **admin** on that platform (on Telegram, any message; on Slack, any slash
   command such as `/online`).
2. In the group/channel you want notifications in, send `/chat_id` to get its ID
   (works even before the chat is authorised; on Slack, invite the bot first).
3. In a DM to the bot, send `/chats authorize <chat_id>` to whitelist it. On a
   **multi-server** bot, add the target server: `/chats authorize <chat_id>
   <server>` — that binds the chat so it receives *that* server's announcements.

The bot then broadcasts each server's announcements (join/leave, deaths, …) to the
chats bound to it, and answers commands in whichever chat they're sent. All chat
administration lives under one command: `/chats` shows the authorised chats as a
numbered list (with names and their bound server); `/chats revoke <chat_id>`
removes one. `/chats pause <N>` mutes the bot's announcements to chat number `N`
without revoking it — commands sent from the chat still work — and
`/chats resume <N>` unmutes it. Paused chats show `[PAUSED]` in the listing, the
state survives bot restarts (stored in `auth.json`), and revoking a chat clears
its pause state.

### Moderators

The admin can let other people run the server-operation commands — `/backup`,
`/allowlist`, `/restore_player`, `/restore`, `/start`, `/scan_achievements`,
`/scan_deaths` and `/use` — on the servers they choose. `/update_server`, `/chats`
and `/mods` stay admin-only, and operational alerts still go only to the admin.

1. The would-be moderator sends `/chat_id` in an authorised group/channel; the
   reply includes **their user ID**. (They can also DM it to the bot, but only once
   that platform already has an admin — until then the first DM claims admin.)
2. In a DM to the bot, the admin sends `/mods add <user_id>` — on a multi-server
   bot, `/mods add <user_id> <server>`, once per server to grant.
3. The moderator runs the commands **in a DM with the bot**, like the admin. They
   only ever reach their granted servers: `/use` and `/online` list just those, a
   single granted server is picked automatically, and any command aimed at another
   server is refused. In that DM they also get the read-only commands anyone can
   use in an authorised group (`/list`, `/stats`, `/deaths`, …), for their
   servers only.

`/mods` lists moderators (with their names once they've used the bot) and their
servers; `/mods remove <user_id> [<server>]` revokes one server, or all of them
when no server is given. Grants are per platform — `/mods` edits the platform you
send it from, so a Slack moderator is added from Slack — and are stored in
`auth.json`. On an existing Slack app, re-apply the manifest above (or add the
`/mods` slash command by hand) before using it.

---

## Commands

| Command | Description |
|---------|-------------|
| `/online` | Show whether the server is online, and who's playing. In a DM it lists every server you can act on (all of them for the admin); in an authorized group/channel it reports just that chat's bound server |
| `/list` | List all known players |
| `/update_server [confirm]` | *(Admin)* Show the installed vs available server version; `confirm` backs up, stops, updates and restarts |
| `/seed` | Show the world seed — Java runs the server's `seed` command (needs the server up); Bedrock reads `RandomSeed` from the world's `level.dat` (works either way) |
| `/stats [player]` | Full stats for one or all players |
| `/playtime` | Playtime leaderboard |
| `/achievements [player]` | Show player achievements with timestamps |
| `/deaths [player]` | Show death history |
| `/death_summary` | Deaths grouped by cause (the killer, e.g. `Iron Golem`, or `Lava`, `Falls`, …), listing each death with player and time |
| `/say <text>` | Show a message to every player in game as *<ethereal voice> your-handle: text*. See [Messages into the game](#messages-into-the-game) |
| `/chat_id` | Show the current chat's ID and your user ID (for `/mods add`) |
| `/use [<server>]` | *(Admin/Mod)* Pick which server your commands act on; bare `/use` lists servers (multi-server bots only; a moderator sees only theirs) |
| `/chats` | *(Admin)* List authorised chats, numbered (name + bound server + pause state) |
| `/chats authorize <chat_id> [<server>]` | *(Admin)* Whitelist a chat; on a multi-server bot bind it to `<server>` |
| `/chats revoke <chat_id>` | *(Admin)* Remove a chat from the whitelist |
| `/chats pause\|resume <N>` | *(Admin)* Mute/unmute the bot's announcements to chat `N` (commands from it still work) |
| `/mods` | *(Admin)* List moderators and the servers each may act on |
| `/mods add <user_id> [<server>]` | *(Admin)* Let a user run the moderator commands on `<server>` (the only server, on a one-server bot) |
| `/mods remove <user_id> [<server>]` | *(Admin)* Revoke one server, or every server when none is given |
| `/scan_achievements` | *(Admin/Mod)* Scan all log files for achievements |
| `/scan_deaths` | *(Admin/Mod)* Scan all log files for deaths |
| `/backup` | *(Admin/Mod)* Trigger a server backup now |
| `/allowlist <on\|off\|add\|remove\|list\|reload> [player]` | *(Admin/Mod)* Manage the server allow/whitelist; the server's response is piped back |
| `/restore_player <username> [<N> [confirm]]` | *(Admin/Mod)* List, select, and restore one player's data |
| `/restore [<N> [confirm]]` | *(Admin/Mod)* Restore the whole world to a backup point — warns players in-game, then stops, replaces, and restarts the server |
| `/start` | *(Admin/Mod)* Start the server if it's offline (via `mux.start_cmd`) |

*(Admin/Mod)* commands can also be run by a [moderator](#moderators), in a DM with
the bot, on the servers they've been granted.

**Online-only commands.** `/backup`, `/allowlist`, and `/restore_player` need the
server **running** and are refused with a clear message when it's offline (bring
it up with `/start`). Read commands (`/list`, `/stats`, `/deaths`, …) read stored
data/world files and work whether the server is up or down. `/restore` works
offline (it's the recovery path).

**Same names everywhere.** Every command has the same name on Telegram and
Slack. (Slack reserves `/status`, `/help` and `/msg`, which is why these are
`/online`, `/commands` and `/say`.)

**Edition notes.** On **Bedrock**, `/achievements` and `/scan_achievements` are
unavailable (achievements are Xbox-bound and not exposed to servers). `/deaths`
and `/death_summary` work only with the optional [behavior
pack](#bedrock-chat--death-events) + `edition.bedrock_script_events: true`; the `/scan_*`
commands stay Java-only (they scan log history, which Bedrock doesn't keep).
`/restore_player` works on both, via different mechanisms (see
[Per-player restore](#restoring-a-single-player)).

### Messages into the game

`/say <text>` shows a line to every player on the chat's
server — `<ethereal voice> your-handle:` in grey italics, then your text — via the
server's `tellraw` command. Anyone who can run commands in a chat can use it: members
of an authorised group/channel (its bound server), and the admin and moderators in a
DM (their servers). The name is your chat handle (Telegram username, or full name if
you have none; Slack handle). One message per person every 5 seconds; long messages
are shortened to fit (the reply says so). "Sent." means the line was typed into the
server console — nothing confirms players saw it.

On **Bedrock** the line is typed into the server's tmux/screen pane, which is a shell
prompt if the server has just stopped. So everything in the message except letters
and digits — including spaces and punctuation — is written as a `\uXXXX` escape that
BDS decodes: the line can't run anything at a shell prompt, and its echo in
`console.log` can't be mistaken for a join, leave or save message. This is verified
with tmux; `screen` may show the escapes literally on some versions.

`/allowlist` runs the server's allow/whitelist command and pipes the response
back — `whitelist` on Java (via RCON) and `allowlist` on Bedrock (via tmux/screen,
read back from `console.log`). Subcommands are identical on both: `on`, `off`,
`add <player>`, `remove <player>`, `list`, `reload`. Player names may contain only
letters, digits, `_` and single spaces — a Bedrock gamertag with a space can be
typed with or without quotes, and the bot sends it quoted as BDS requires. On
Bedrock the line is typed into the server's tmux/screen pane, so nothing a shell
could interpret is accepted.

---

## Notifications & chat relay

The bot announces player **join/leave** on both editions, and **deaths** and
**achievements** where available (see the [matrix](#what-works-on-each-edition)).
Deaths are recorded for `/deaths` and `/death_summary`; achievements for
`/achievements`.

**Chat relay** (a server's `chat_relay: true`, off by default) mirrors in-game
chat to that server's authorised chats as `💬 <player>: <message>` — one-way (chat
platforms → game is not relayed). On **Java** this works out of the box (chat is
read from `latest.log`); on **Bedrock** it needs the [behavior
pack](#bedrock-chat--death-events).

---

## Backups

The bot takes automated full backups of the entire server directory on a schedule
(daily, weekly, or monthly), and can take **incremental** backups while players
are online.

**How a full backup works (Java):**

1. `save-off` (via RCON) disables auto-save.
2. `save-all` flushes world data to disk.
3. Wait for the filesystem to settle (no changes for 5 s).
4. Zip the entire `minecraft_dir` (e.g. `survival_20260401_040000.zip`) into the
   server's `backup.dir`.
5. `save-on` re-enables auto-save (guaranteed even if the zip fails).
6. Optionally run `backup.copy_cmd` to copy the zip off-server.

Players don't need to be kicked — the save-off/save-all/save-on sequence ensures a
consistent snapshot while the server stays online.

On **Bedrock** the freeze sequence is `save hold` → `save query` → `save resume`,
copying each file truncated to the snapshot length `save query` reports;
everything else (scheduling, chains, off-server copy, restore) is identical. Bot
infrastructure that lives in the server directory is excluded from every zip (the
`.diamondsign_chain` marker on both editions, and the Bedrock `console.log`), and
Unix file permissions (e.g. the executable bit on the Bedrock server binary) are
preserved through backup and restore.

**Configuration** (per server, under `backup`):

| `backup.…` key | Description | Default |
|----------------|-------------|---------|
| `dir` | Where backup zips are saved | `~/minecraft_backup` |
| `schedule` | `daily`, `weekly` (Monday), or `monthly` (1st) | `daily` |
| `hour` | Hour of day (0–23) for the scheduled backup | `4` |
| `copy_cmd` | Shell command to copy the zip off-server; `{file}` → the full zip path (shell-quoted for you). Runs in the background after the backup, so a slow upload doesn't hold up the next one | *(empty — disabled)* |
| `keep_full` | Full backups to keep, with the incrementals built on them (see [Retention](#retention-and-disk-space)); `0` keeps everything | `2` |
| `pre_restore_backup` | `/restore`: take a full backup of the current world before wiping it | `false` |
| `restore_warning_seconds` | `/restore`: in-game warning lead time before the stop | `15` |
| `incremental.enabled` | Enable incrementals while players are online | `false` |
| `incremental.interval_minutes` | Minutes between incrementals while players are active | `15` |

**Off-server copy examples** (`backup.copy_cmd`):

```jsonc
"copy_cmd": "cp {file} /mnt/nas/minecraft_backups/"                 // mounted NAS
"copy_cmd": "scp {file} user@backup-server:/backups/minecraft/"     // SCP
"copy_cmd": "rsync -az {file} user@backup-server:/backups/minecraft/" // rsync
```

**Triggering:** `/backup` runs one immediately (admin, private chat); the
scheduled backup runs at `hour` on the `schedule`. Progress is sent to the admin's
chat.

**Scheduled backups run one at a time across all servers.** If several servers
share a `hour`, their scheduled full backups don't run concurrently — they queue
and run back-to-back, so simultaneous schedules don't thrash the disk/uplink or
prolong each backup's save-hold. To spread them out in wall-clock time anyway,
give each server a distinct `hour`. (This serialization applies only to scheduled
full backups; incrementals and manual `/backup` still gate per-server.)

### Incremental backups

When `incremental.enabled` is set, the bot backs up only files changed since the
last backup while players are active — far smaller than repeated full backups.

1. The cycle starts when the first player joins.
2. Every `interval_minutes`, the bot compares file mtimes against a stored
   manifest, freezes the world (Java: save-off/save-all; Bedrock: save
   hold/query), waits for the filesystem to settle, and zips only changed/added
   files (plus `_deletions.json` for removed ones), then resumes saving.
3. When the last player leaves, one final incremental runs and the cycle stops.
4. A full backup resets the manifest, so the next incremental only captures
   changes since that full backup.

**Chains.** Each full backup starts a new chain (an 8-char hex ID embedded in
incremental filenames and contents) so that after a restore, new incrementals are
never confused with old ones. A `.diamondsign_chain` marker in the server
directory lets the bot detect if the server state was replaced while it was
offline; if the marker doesn't match the manifest on startup, incrementals pause
until the next full backup. File naming:

- Full: `servername_20260401_040000.zip`
- Incremental: `servername_incr_a1b2c3d4_20260401_041500.zip` (includes the chain ID)

### Retention and disk space

Old backups are deleted automatically so the disk doesn't fill up. Each server
keeps its **`backup.keep_full` (default 2) most recently used full backups**,
with every incremental built on them; older fulls go, together with their
incrementals. That is about `keep_full` × the schedule of history: two weeks
with a weekly schedule, about two days with a daily one.

- **When:** right after each *scheduled* full backup succeeds, and whenever
  the backup disk drops below the **prune level** (checked at start-up and
  every 10 minutes; see the alerts below). `/backup`, `/update_server` and
  `/restore` never prune, so with enough disk they leave extra fulls until the
  next scheduled backup (two `/backup`s in a row must not delete the chain
  you're on).
- **What is always kept:** the current chain's full backup (even when a restore
  moved the chain onto an old one), and the full just made. "Most recently
  used" means the latest of the full's own file time and its newest
  incremental — so copy backups with `cp -p`/`rsync -t` if you move them.
- **What is never deleted:** a full backup that fails its integrity check
  (it's reported, and doesn't count toward `keep_full`); incrementals whose full
  is already gone (on Bedrock they still serve `/restore_player`); anything when
  a chain's full can't be determined, or fewer than `keep_full` good fulls
  exist; other servers' backups; off-server copies (`copy_cmd` targets).
- **Disk space needed:** room for `keep_full + 1` fulls — the new one is written
  before the old ones are deleted. Every full backup (`/backup`, scheduled,
  before a restore or update, after an update) first checks there is room:
  1.1 × the last full + 1 GB, or before the first full, the server folder's
  size + 1 GB. If not, it is refused before the world is frozen or anything
  written (a restore or update then doesn't go ahead) and the admin is told.
  A scheduled full prunes surplus old backups first and only then gives up;
  a lower `keep_full` frees the most.
  Incremental backups check for the changed files' size + 100 MB, and
  `/restore_player` for 100 MB on the world's and the backups' disk — both
  before the world is frozen (or, on Bedrock, the server stopped) — and are
  skipped or refused otherwise.
- Two servers whose backups would have the same names in the same `backup.dir`
  (same `minecraft_dir` folder name) can't be told apart, so retention is off
  for both and the admin is told — give one its own `backup.dir`.
- Use `restore.py` with the bot stopped; if the bot is pruning that folder at
  the time, `restore.py` refuses and asks you to retry. Where the folder can't
  be locked at all (some network mounts), it stops; with the bot stopped, run
  it again with `--no-lock`.

**Alerts to the admin** (Telegram/Slack DM):

- **Low disk**, checked every 10 minutes (the first 5 minutes after start) on
  every disk the servers use (backups, worlds, the update download cache), at
  two levels:

  | Level | Setting (default) | Below it |
  |---|---|---|
  | Warn | `low_disk_warn` (`"4x"`) | ⚠️ alert; nothing deleted |
  | Prune | `low_disk_prune` (`"2x"`) | surplus old backups (beyond `keep_full`) are pruned and you're told what was freed; 🚨 if that isn't enough |

  Each is either a multiple of the full backup size — `"2x"` is twice the
  newest full backup of every server backing up to that disk, re-measured as
  backups grow — or a plain number of GB free (`50`). Disks without backups
  warn below 2 GB. Alerts repeat at most daily, and "disk space OK again"
  follows once it recovers (within the same bot run). Both are top-level in
  `diamondsign.json`; the warn level is never below the prune level. A prune
  level below one full backup (`"0.5x"`, or too few GB) is reported daily:
  the disk could then be too full for a full backup without anything being
  pruned.
- **Backup failures:** a failed full backup at once; incrementals or the
  off-server copy after two failures in a row; a broken backup chain (no chain,
  so incrementals are skipped) at once. Repeated at most daily, with a
  "working again" message when that kind of backup next succeeds.

---

## Restoring from backups

### Whole-world restore from chat — `/restore`

`/restore` (admin, in a DM) restores the entire world to a chosen backup point
**and handles the server for you**: it warns players in-game, stops the server,
replaces the world with the restored chain, and restarts it — no manual
stop/start. It runs in three enforced steps so a mistyped message can't wipe the
world:

1. `/restore` — lists restore points (full + incrementals, latest first);
   `/restore more` pages.
2. `/restore <N>` — shows a confirmation block (the point, whether a pre-restore
   backup will run, and the in-game warning window).
3. `/restore <N> confirm` — warns players, stops, restores, and restarts.

Tune it with `backup.pre_restore_backup` (take a recoverable snapshot of the
current world before wiping — default off) and `backup.restore_warning_seconds`.

**Server state is checked first.** Before injecting any console command,
`/restore` probes whether the server process is actually running: a server
that answers its console/port (`list` / the RCON port) is running; a silent
one gets a shell-safe sentinel echo — a line only a shell prompt can satisfy —
to prove who owns the console. If the server is **already stopped** (it crashed,
or you killed a hung shutdown by hand), the warning and stop are skipped, any
pre-restore backup is taken offline from the quiescent files, and the restore
proceeds directly — nothing gets typed into the shell prompt that now owns the
console pane. If the server acknowledges `stop` but never exits (BDS
occasionally hangs during shutdown), the bot escalates the way an admin would:
it sends **Ctrl-C** to the console pane (up to three times) and continues once
the exit is confirmed; only if that also fails does it abort and ask you to
check the server manually.

**Backup integrity.** Backup zips are written atomically: built at
`<name>.zip.tmp`, CRC-verified in full, and only then renamed into place — a
bot killed mid-backup (OOM, reboot) leaves harmless debris that is cleaned on
the next backup, never a truncated `.zip` silently poisoning the chain. The
chain manifest only advances after that verification, so a backup that never
finished is automatically re-captured in full by the next incremental.
`/restore` checks the chain before touching anything: a fast structural check
at selection (each zip is opened and its central directory read, which is what
a truncated write destroys) refuses a corrupt point by filename while you are
still choosing, and a disk-space estimate runs at confirm. Full CRC
verification happens during extraction — `zipfile` raises on any bad entry
— so every byte is still checked before the world is replaced, without
decompressing the whole chain up front just to do it again.

**Staged swap.** Where the layout allows it, the restored world is extracted
into a sibling directory **while the server is still running**, and only then
is the server stopped, the new directory renamed into place, and the server
started. Downtime becomes two renames rather than the length of the
extraction, and the live world is untouched until that swap — so a corrupt
zip or a full disk aborts with players still online and nothing to repair. The
previous world is kept alongside until the restart is confirmed, then removed.

The bot falls back to replacing the world in place (stop, wipe, extract) when
a swap would not be safe — the backup dir living inside the server
directory, a symlinked or mounted server directory, a different filesystem, or
too little free space. The reason is logged. If an in-place restore fails
after the world was replaced, the server is deliberately **left stopped** (the
world on disk is incomplete; `/start` overrides) and incremental backups are
suspended until the next full backup. Chain discovery only accepts zips whose filename matches this server's
name exactly — to quarantine a bad backup, rename it (e.g. a `corrupt_`
prefix) and it drops out of every chain.

**Memory diagnostics.** Every backup logs a memory checkpoint at each phase
(`[full:start]`, `[full:zipped]`, `[full:finalized]`, `[full:copied]` for a
full backup; `[incr:copied]` for an incremental) with the process's RSS and
live Python object count — e.g. `Backup: [full:zipped] RSS=127MB
objects=48213`. Read a sequence of these across one backup: if RSS climbs
while `objects` stays flat, the growth is native/allocator memory (a buffer
the process freed but the OS-level allocator kept mapped — e.g. zipfile
deflate work or a copy command's captured output); if `objects` climbs too,
something in this process is holding Python references. `run_copy_command`
also logs how many bytes of output it captured (a copy command that prints a
lot, like `rsync --progress` over many files, buffers all of it in memory
before returning). For a deeper look, set `DIAMONDSIGN_MEMTRACE=1` in the
bot's environment before starting it: each checkpoint then also names the
top 3 source lines by currently-traced allocation size via `tracemalloc`.
Leave it unset in normal operation — `tracemalloc` has real overhead.

That investigation traced a repeatable RSS increase to CRC-verifying a
Bedrock zip's many small entries — proven (via the flat `objects` count
across the increase) to be native allocator memory, not a Python reference
leak — so a `gc.collect()` + `malloc_trim(0)` call now runs right after that
step on every backup, full and incremental, logging `malloc_trim: RSS
<before>-><after> MB` so its effect is directly visible. Follow-up: a fresh
process's first call for each server reclaimed nothing (the zipfile
machinery's first run leaves reference cycles only the cyclic GC breaks, on
its own schedule); a second call minutes later reclaimed 2-3 MB every time.
`gc.collect()` forces that sweep immediately instead of waiting for a second
call. No-op on platforms without glibc's `malloc_trim` (macOS, Windows,
musl).

**Command confirmations survive split writes.** Every console command
diamond-sign sends and waits on (`save hold`/`save resume`, `stop`, `Server
started`, …) is confirmed by watching the server's log for a specific phrase.
If the server's writer flushes that line in two pieces — under load from a
burst of concurrent events, for instance — the tailer holds the boundary at
the last complete line and picks the rest up on the next read, rather than
processing (and discarding) a half-written line and silently missing the
phrase. Without this, a genuine confirmation could go undetected and trigger
an unnecessary retry — including a redundant `save resume` that BDS then
rejects with "A previous save has not been completed".

**Restart transport.** `/restore` must stop and restart the server. **Bedrock**
already runs under tmux/screen with a start command, so it works out of the box.
**Java** additionally needs `mux.session` + `mux.start_cmd` set (see
[Java](#java-rcon)). Without them, `/restore` is refused with a clear message;
everything else keeps working.

### Offline restore — `restore.py`

For disaster recovery when the bot isn't running, `restore.py` does the same
restore from a shell (it does **not** stop/start the server — do that yourself):

```bash
python restore.py                            # pick a server from diamondsign.json
python restore.py --server <name>            # skip the picker (name/key)
python restore.py --dry-run                  # preview only
python restore.py --backup-dir P --target-dir Q   # files-only, no chain reset
```

Run with no arguments and it reads `diamondsign.json` and offers a **numbered
list of servers** to choose from (a single-server config is auto-selected);
`--server <name>` skips the picker. It then scans that server's backup directory,
groups incrementals into chains, shows restore points, and extracts the full
backup and applies each incremental up to your pick. In server mode (in-place) it
rebuilds the manifest and writes a fresh `.diamondsign_chain`; restoring to an
incremental point also consolidates the applied incrementals into a single new
artifact so the new chain stays small — **whichever form is smaller**: a
**merged incremental** (Java's usual case — small in-place changes against a
multi-GB full) or a **new full backup** of the restored world (Bedrock's usual
case — LevelDB renames every file within days, so a merge would rival the whole
world in size while still requiring the old full underneath it). The choice is
made by measured size, not edition; a re-based full also embeds the Bedrock
player sidecar when the amulet libraries are available. The `--backup-dir P --target-dir Q`
files-only mode (no server context) extracts files only — no chain reset.

If you restore by other means (manual copy, other tools), delete that server's
`data/<name>/backup_manifest.json` and its `.diamondsign_chain` so the bot starts
a fresh chain on the next full backup.

### Restoring a single player

`/restore_player` rolls back **one** player without touching the rest of the
world. It runs in three enforced steps so a mistyped message can't trigger a
destructive restore, and the player must be offline:

1. `/restore_player <username>` — lists every available version of that player's
   data, latest first (live working copies, prior pre-restore safety copies, and
   every backup zip that contains them).
2. `/restore_player <username> <N>` — shows a confirmation block for selection `N`.
3. `/restore_player <username> <N> confirm` — performs the restore, keeping the
   current data as a pre-restore safety copy first.

Steps must run in order and within 5 minutes; the selection state is per user (admin
or moderator) and in-memory (a bot restart clears it). The confirm restores exactly the
version you selected, even if a newer backup has since shifted the list.

The mechanics differ by edition:

- **Java** — replaces the player's `<uuid>.dat` live (server up). Sources include
  the live player-data folder and backup zips; both the pre-26.1
  (`<world>/playerdata/`) and 26.1+ (`<world>/players/data/`) layouts are
  supported. The previous file is kept as `<uuid>.dat.pre-restore-<timestamp>`.
- **Bedrock** — players live in one world **LevelDB** that BDS locks while
  running, so the bot **stops the server**, overwrites that player's record,
  writes a pre-restore undo copy to `backup.dir`, and **relaunches** via
  `mux.start_cmd` (the server is briefly offline). See [Per-player restore on
  Bedrock](#bedrock-per-player-restore) for the extra dependencies and setup.

---

## Server version updates — `/update_server`

The bot checks every 6 hours whether a newer server build has been released,
downloads it, and **DMs the admin**. It deliberately does not post to the
server's group chats: `/update_server` is admin-and-DM-only, so an announcement
there would tell players about something none of them can act on. Nothing is
installed until you run `/update_server confirm`.

Where releases come from (the minecraft.net download pages are JS-gated and
cannot be scraped, so each edition uses its real API):

| Edition | Source | Verified with |
|---|---|---|
| Java — Paper | `fill.papermc.io/v3` | SHA-256 |
| Java — vanilla | Mojang's version manifest | SHA-1 |
| Bedrock | the Minecraft services download-links endpoint | CRC on unpack (no checksum is published) |

Downloads land in **`~/.diamond-sign/minecraft_servers/{java,bedrock}/`**, shared
by every server of that edition and pruned to the newest build plus whatever is
currently installed — so the running version is always on hand for a manual
rollback.

**Both kinds of update are reported, labelled differently.** A new Paper *build*
of the Minecraft version you already run is routine. A new *Minecraft version*
migrates the world format and **cannot be undone** — the upgraded world will
not load on the old server — so it is called out explicitly. `/update_server` refuses while anyone is playing — it disconnects everyone and, on a
version bump, migrates their world on the way back up. Wait until the server is
empty. (A query it cannot answer counts as "someone might be on".)

**A rollback point is always in place before anything is touched.** If the
backup chain is valid and incrementals are running, that chain already is one —
the cycle captures the world every few minutes while players are online and once
more as the last one leaves — so `/update_server` reuses it rather than spending
minutes on a duplicate full backup. It takes a fresh full backup when there is no
chain, the marker does not match, or incrementals are disabled (in which case the
chain is only as fresh as the last *scheduled* full, which can be days old).

```
/update_server            # installed vs available, and whether it's a major jump
/update_server confirm    # back up, warn players, stop, swap, restart
```

### Configuration

```jsonc
"edition": {
  "type": "java",
  "server_jar": "server.jar",   // the jar /update_server overwrites (Java only)
  "flavor": "paper"             // "paper" | "vanilla"; omit to auto-detect
},
"updates": {
  "enabled": true,              // opt this server out of monitoring
  "pin_mc_version": false       // true = only take new builds of the Minecraft
                                //        version you already run, never a jump
}
```

**Java: standardise on one jar filename.** `/update_server` overwrites exactly
`edition.server_jar`, so your `mux.start_cmd` (and any shell alias or systemd
unit) never has to change when the version does. If your jar is still named
after its version — `paper-1.21.11-127.jar` — rename it to `server.jar`,
update `start_cmd` and your alias to match, and you never touch them again. The
bot will **not** rename it for you: it cannot see your aliases, so a silent
rename would break your own launch script. `/update_server` refuses with a message
naming both the file it expected and the jar it found.

**Bedrock: your config and packs are preserved.** The BDS zip ships
`server.properties`, `permissions.json` and `allowlist.json`, so unpacking it
over an install would overwrite them. Instead the release is unpacked to a
staging directory, and your `worlds/`, those three config files, `console.log`,
and **any pack the release does not ship** (this bot's `diamondsign_events`,
plus anything of your own) are moved across before the directory is swapped in
atomically. Packs are diffed rather than hardcoded, so a release adding or
removing a vanilla pack does not strand yours.

**The backup chain is re-based, not carried over.** An update retires the old
chain: its base full backup holds the previous binary and a pre-migration world,
and after a Bedrock swap every file has a fresh mtime, so the next incremental
would diff against a stale manifest and re-capture the whole directory. So
`/update_server` drops the chain marker, and once the server is confirmed back up it
runs a **full backup** — giving future incrementals a base that matches the
updated server. Two full backups therefore bracket an update: the one before it
is your rollback point, the one after it is the new chain's foundation. If the
post-update backup fails the update still stands, but incrementals stay
suspended until you run `/backup`.

Bedrock updates require a layout the staged swap supports (see
[Whole-world restore](#whole-world-restore-from-chat--restore) for the same
constraints). Unlike `/restore` there is no in-place fallback — the only
other way to apply a BDS release is to unzip over the install, which is exactly
the config-destroying thing this avoids — so `/update_server` refuses and tells you
why.

---

## Bedrock specifics

Beyond [connecting a Bedrock server](#bedrock), a few features work differently
on Bedrock because BDS exposes less than Java.

### Bedrock player list and online-time stats

Bedrock has no per-player stats files, so the bot derives both the player list and
playtime from console join/leave events:

- **Portable player list** — `bedrock_players.json` is the authoritative registry,
  keyed by xuid, holding each player's name, account-stable identities (used for
  per-player restore), and first/last-seen times. Because the identities are the
  same on any server for a given Xbox account, this file is **portable**: copy it
  to another instance and it immediately knows your players (and can restore them)
  without re-learning. Every write merges by xuid (union — nothing is lost). It
  replaces `player_names.json` on Bedrock.
- **Online-time stats** — `statistics.json` accumulates each player's total
  connected time and session count from sign-in/sign-off, driving `/stats` and
  `/playtime`. **Per-server, not portable.** It's written on join/leave, on clean
  shutdown, and checkpointed periodically (each incremental backup and each
  `/stats`/`/playtime`) so in-progress time is persisted. Caveats: a player
  already online when the bot starts is timed from bot-startup (slight undercount),
  and a hard crash loses only the time since the last checkpoint.

### Bedrock chat + death events

BDS's console doesn't report deaths or chat, so an optional **behavior pack**
(`bedrock_pack/`) supplies them via the Script API. It emits `console.warn` marker
lines (`DIAMONDSIGN {…}`) which — with `content-log-console-output-enabled=true` —
land in the same `console.log` the bot already tails, so no HTTP endpoint or
network permission is needed. The bot feeds these into the normal notify pipeline:
deaths announce + record (`/deaths`, `/death_summary` work, with a Bedrock
damage-cause→message map that mirrors Java's wording), and chat is relayed like on
Java.

**Install — one command** (with the server stopped, from the repo root):

```bash
python install_bedrock_pack.py
```

It reads the Bedrock server(s) from `diamondsign.json` (if you have more than
one, it lists them and asks which — or pass `--server <name>`), confirms it's
Bedrock and stopped, takes the world's `level-name` from `server.properties`,
copies the pack into `behavior_packs/diamondsign_events/`, activates it in the
world's `world_behavior_packs.json`, sets
`content-log-console-output-enabled=true` in `server.properties`, enables the
**Beta APIs** experiment in `level.dat`, and sets that server's
`edition.bedrock_script_events: true` (and top-level `chat_relay: true` for chat)
in `diamondsign.json` — then you just restart the server and bot. Use `--deaths-only`
to skip the experiment (deaths only, no chat), or `--uninstall` to reverse it (the
Beta APIs experiment can't be undone — Bedrock flags a world permanently once
used). Full details and the manual steps are in
[`bedrock_pack/INSTALL.md`](bedrock_pack/INSTALL.md).

Caveats: the pack uses the Script API, so it tracks Minecraft's update cadence;
and enabling an experiment is **irreversible** for that world (and disables
achievements — moot on a dedicated server). Both flags default off, and the bot
runs fine without the pack (deaths/chat simply absent).

### Bedrock per-player restore

`/restore_player` on Bedrock needs two extra Python libraries to read/write the
world LevelDB. amulet-leveldb (pinned below 1.1) has no Linux wheels and its sdist
needs Cython 3.0.x, so install it separately (one-time, in the bot's virtualenv):

```bash
sudo apt install -y build-essential zlib1g-dev
pip install --upgrade pip
printf 'cython>=3.0,<3.1\n' > /tmp/build-constraints.txt
PIP_BUILD_CONSTRAINT=/tmp/build-constraints.txt pip install -r requirements-bedrock-restore.txt
```
The bot lazily imports them — without them, backups and notifications still work;
only per-player restore is unavailable.

Each backup embeds a small `_players.json` sidecar (each player's data + their
account-stable identity), so a restore reads one zip with no chain reconstruction.
On restore the bot stops the server, overwrites that player's record, writes a
pre-restore undo to `backup.dir`, and relaunches via `mux.start_cmd` (defaults to
`cd <minecraft_dir> && ./bedrock_server 2>&1 | tee -a console.log`; override only
for non-standard launches). If the relaunch fails, the bot prints the exact manual
start command.

**Name → player mapping.** A player's xuid (from the join log) and their LevelDB
identity aren't linked anywhere queryable, so the bot **learns** the binding the
first time that player is solo-online during a backup. Until a player has been
learned, `/restore_player <name>` finds no versions for them — just have them play
once.

---

## Reference

### Runtime state

Per-server state lives under **`data/<name>/`** (keyed by the server's `name`), so
servers in one process never collide. All of it is git-ignored:

- `data/<name>/player_names.json` — *(Java)* UUID → username, learned from logs
- `data/<name>/player_achievements.json` — achievements with timestamps, by UUID
- `data/<name>/player_deaths.json` — death history with timestamps, by UUID
- `data/<name>/backup_manifest.json` — incremental backup state (chain ID, base
  full backup, file mtimes)
- `data/<name>/bedrock_players.json` — *(Bedrock)* the portable player registry
- `data/<name>/statistics.json` — *(Bedrock)* accumulated online time + session
  counts (per-server, not portable)
- `data/<name>/bedrock_player_state.json` — *(Bedrock)* per-player data hashes, so
  incremental sidecars only carry players that changed
- `data/<name>/installed_version.json` — which server build is installed. Written authoritatively by `/update_server`; otherwise bootstrapped from the startup
  banner so a server that predates the feature still has something to compare against
- `<minecraft_dir>/.diamondsign_chain` — chain-validity marker, in the server dir
- `~/.diamond-sign/minecraft_servers/{java,bedrock}/` — downloaded server
  artifacts, shared by every server of that edition. Pruned to the newest download
  plus whatever is currently installed, so the running version stays available for a
  manual rollback

Process-wide state (repo root, git-ignored):

- `auth.json` — bot-namespaced admin, authorised chats and moderators:
  `{ "<bot>": { "<platform>": { "admin_user_id", "authorized_chat_ids",
  "chat_servers", "chat_names", "paused_chats", "moderators",
  "moderator_names" } } }` (`moderators` maps a user ID to the server keys they
  may act on). An older flat / platform-level file is
  auto-migrated on load.
- `diamondsign.json` — your config. `.env` (if present) is legacy, read only to
  migrate once.
- `logs/log_<YYYYMMDD_HHMMSS>.txt` — a new log file per bot start. A file rolls
  over at 20 MB (5 pieces kept), and files from all but the last 30 starts are
  deleted.

To reset a server to fresh state, delete its `data/<name>/` directory. To reset
authorisation, delete `auth.json`. To force a fresh backup chain for a server,
delete its `data/<name>/backup_manifest.json` and `<minecraft_dir>/.diamondsign_chain`.

If `auth.json` exists but can't be read or parsed, the bot refuses to start rather
than run with no admin on record (the next person to message it would become
admin). Fix or restore the file, or delete it to start over on purpose. Other
state files that can't be parsed are set aside as `<name>.corrupt-<timestamp>`
instead of being overwritten.

### Source layout

Entry points (run directly):

| File | Description |
|------|-------------|
| `bot.py` | Main bot — multi-bot/server loop, log watcher, command handlers, backups, orchestration |
| `restore.py` | Interactive CLI to restore from backup chains (offline; over `utils/restore_core`) |
| `install_bedrock_pack.py` | One-command installer/uninstaller for the Bedrock behavior pack |

Packages and helpers (imported):

| Path | Description |
|------|-------------|
| `chat/` | Chat-platform adapters: `base` (interface + command router), `telegram`, `slack` |
| `backends/` | Edition backends: `base`, `java` (RCON), `bedrock` (tmux/screen), `mux` |
| `utils/` | Imported helpers: `config` (`AppConfig`/`BotConfig`/`ServerConfig` + JSON loader), `backup_utils` (chain/manifest), `restore_core` (headless restore, shared by the bot + `restore.py`), `bedrock_player` (world-LevelDB + sidecar) |
| `bedrock_pack/` | Optional Bedrock behavior pack for chat + death events (Script API) |
| `requirements.txt` | Python dependencies |
| `requirements-bedrock-restore.txt` | Optional deps for Bedrock per-player restore |
| `diamondsign.example.json` | Annotated config template |

### Logging

Each run writes a timestamped log under `logs/`. Per-server lines are prefixed
`[<server>]` and per-bot lines `[<bot>]`, so multi-server output stays
attributable: join/leave, death, and achievement notifications; every command
(`[<bot>] <Action>: requested by [<user>] on [<chat>]`); admin actions (claim,
authorise, revoke, moderator add/remove); player-registry updates; backup progress; log-rotation and
server-(re)start detection; and errors.
