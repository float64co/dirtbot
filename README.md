# dirtbot
An IRC automaton: a scriptable, multi-server IRC bot built on asyncio.

## Running

```sh
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/dirtbot config.json          # or: python -m dirtbot config.json
```

The config can also be fetched from a URL: `dirtbot https://example.com/bot.json`.

Signals: `SIGTERM` / `SIGINT` send QUIT to every server and exit cleanly;
`SIGHUP` reloads all scripts.

## Configuration

```json
{
    "nick": "dirtbot",
    "realname": "Automata",
    "prefix": "!",
    "admins": ["*!*@my.trusted.host"],
    "scripts": "scripts",
    "database": "dirtbot.db",
    "servers": [
        {"host": "irc.libera.chat", "ssl": true, "channels": ["#mychan", "#keyed secretkey"]},
        {"host": "localhost", "port": 6667, "name": "local", "channels": ["#test"]}
    ],
    "script_config": {
        "hn": {"channels": ["#mychan"]},
        "mrreader": {"channels": ["#mychan"]}
    }
}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `nick`, `realname` | `dirtbot`, `Automata` | Identity. Servers can override `nick`. |
| `prefix` | `!` | Command prefix. Commands also work as `dirtbot: cmd` and in private messages. |
| `admins` | `[]` | Hostmask globs (`nick!user@host`) allowed to use admin commands. |
| `disabled_commands` | `[]` | Commands nobody can use, admins included, e.g. `["run"]`. They're hidden from `!help`. |
| `disabled_scripts` | `["mrreader", "title"]` | Scripts that aren't loaded at startup. `!load <name>` turns one on until the next restart; remove it from the list to enable it permanently. |
| `blocked_users` | `[]` | Nicks or `nick!user@host` masks (`*`/`?` wildcards) whose commands are silently ignored, e.g. `["RAMBO"]`. Matching is case-insensitive. |
| `scripts` | `scripts` | Directory of scripts. |
| `database` | `dirtbot.db` | SQLite file for script data. |
| `script_config` | `{}` | Per-script settings, keyed by script name. |
| `script_timeout` | `30` | Seconds before a coroutine handler is cancelled. |
| `script_max_errors` | `10` | Consecutive failures before a script is disabled (0 = never). |
| `auto_reload` | `true` | Load new and changed scripts, and unload deleted ones, automatically. |
| `debug` | `false` | Debug logging for dirtbot, including raw IRC traffic. |
| `log_level`, `log_file` | `INFO`, none | Logging. `log_file` is rotated at 5 MB. |
| `run_as` | none | User to switch to at startup. |
| `daemonise`, `pidfile` | `false`, `dirtbot.pid` | Detach from the terminal. Set `log_file` too. |
| `flood_lines`, `flood_seconds` | `1`, `3` | Flood protection: at most this many lines in any this many seconds. Servers can override. `flood_lines: 0` turns it off. |
| `rejoin_on_kick`, `rejoin_delay` | `true`, `5` | Rejoin after a kick, after this many seconds. The wait doubles for each kick in a row (up to 5 minutes), resetting after 10 quiet minutes. |
| `quit_message` | `Leaving` | Sent when shutting down. |

Server keys: `host`, `port` (6697 with `ssl`, else 6667), `ssl`, `ssl_verify`
(default `true`), `password`, `flood_lines`, `flood_seconds`, `rejoin_on_kick`, `rejoin_delay`, `nick`, `realname`, `channels`, and `name` (used
in logs, in `!seen`/karma keys and by `relay`; defaults to the host).
The bot reconnects with backoff if a connection drops.

## Scripts

| Script | Commands | Notes |
| --- | --- | --- |
| core (built in) | `!help`, `!scripts`, `!load`, `!unload`, `!reload` | All but `!help` are admin-only. |
| `seen.py` | `!seen <nick>` | Records channel activity only, never private messages. |
| `karma.py` | `!karma [thing]` | `thing++`, `thing--`, `(two words)++`. No self-karma. |
| `stats.py` | `!stats [nick]` (admins only) | Lines, words, questions, shouting, actions, links, busiest hour and channel, plus reading level (Flesch-Kincaid grade and Flesch reading ease, after 100 words). Channel messages only. |
| `hn.py` | `!hn` | `!hn` shows the top front-page story not yet posted, and one is posted every hour to `channels` (default: every joined channel). Posted links are remembered and never repeated. |
| `mrreader.py` | `!cnn`, `!cbs`, `!nbc`, `!fox` | Like `hn.py` for CNN, CBS News, NBC News and Fox News: the top unposted headline on demand, and one per outlet every hour (at :00, :15, :30, :45). Config: `channels`, `feeds` (override an outlet's RSS URL). **Disabled by default.** |
| `title.py` | | Posts the title of links said in channel, at most `max_links` (2) per message, and not the same link again within `cooldown` (300) seconds. Refuses non-public addresses, including via redirects. Config: `channels`, `ignore`. **Disabled by default.** |
| `llm.py` | `!llm <prompt>` (admins only) | Asks a local Ollama model, which also sees the last 100 channel lines. Answers are a single IRC line. Config: `model`, `url`, `num_ctx`, `max_tokens`. |
| `run.py` | `!run <program> [args]` | Admin-only. No shell. Config: `timeout`, `max_lines`. |
| `relay.py` | | Relays channel messages from other networks to the network named in `to`. |

`mrreader` and `title` are listed in `disabled_scripts` by default. To use
one, run `!load title` (until the next restart) or remove it from that list.

### Writing a script

Drop a `.py` file in the scripts directory; it loads within a couple of seconds.

```python
from dirtbot import on, command, cron

@on("join")                      # any IRC command, a numeric like "001", or "*"
def greet(ctx):
    if ctx.line.nick != ctx.conn.nick:
        ctx.reply("Hello, %s!" % ctx.line.nick)

@command("count", help="count - how many times this has been used")
def count(ctx):
    n = ctx.store.get("n", 0) + 1
    ctx.store.set("n", n)
    ctx.reply("Used %d times. You said: %s" % (n, ctx.args))

@command("restart-thing", admin=True)
async def admin_only(ctx):
    ...

@cron("*/15 * * * *")           # cron syntax via aiocron; ctx.conn and ctx.line are None
async def every_15_minutes(ctx):
    for conn in ctx.bot.connections.values():
        ...
```

`ctx` has `bot`, `conn`, `line` (`nick`, `user`, `host`, `prefix`, `command`,
`params`, `channel`, `text`, `action`, `tags`), `command` and `args` for
commands, `channel` and `user` (the tracked `Channel` and `User`, below),
`reply()`, `is_admin`, `store` (a persistent key/value store with
`get`, `set`, `delete`, `items(prefix)`), `config` (the script's
`script_config` section) and `log`. Connections have `msg`, `notice`, `join`,
`part`, `send` (a raw line), `nick`, `get_channel(name)`, `get_user(nick)`,
and the tracked state:

- `conn.channels`: `{lower-cased name: Channel}` for channels the bot is in.
  A `Channel` has `name`, `topic`, `topic_by`, `topic_time`, `modes`
  (`{"k": "key", "n": True}`), `users`, `nicks`, `nick in channel`,
  `modes_of(nick)`, `is_op(nick)`, `is_halfop(nick)` and `is_voiced(nick)`.
- `conn.users`: `{lower-cased nick: User}` for everyone in those channels.
  A `User` has `nick`, `user`, `host`, `hostmask`, `realname`, `away`,
  `account` and `channels`.

State is updated before scripts see a line, so in a `quit` handler the user
is already gone.

A script may define `setup(ctx)` and `teardown(ctx)`. Handlers can be plain
functions or coroutines; don't block in plain functions, use
`await asyncio.to_thread(...)` for blocking work. Errors are logged with a
traceback and don't affect other scripts.

## Tests

```sh
.venv/bin/python -m unittest
```
