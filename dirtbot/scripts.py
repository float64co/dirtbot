"""
The script system.

A script is a Python file in the scripts directory. It marks functions with
the decorators below, and the bot calls them; each one gets a Context.

    from dirtbot import on, command, cron

    @on("join")
    async def greet(ctx):
        ctx.reply("Hello, %s" % ctx.line.nick)

    @command("echo", help="echo <text> - say something back")
    def echo(ctx):
        ctx.reply(ctx.args)

    @cron("0 * * * *")            # standard cron syntax, via aiocron
    async def hourly(ctx):
        ...

A script can also define setup(ctx) and teardown(ctx), called when it is
loaded and unloaded. Handlers may be plain functions or coroutines; a
coroutine that runs longer than script_timeout seconds is cancelled. A script
whose handlers fail script_max_errors times in a row is disabled until it is
reloaded.
"""
import asyncio
import inspect
import logging
import os
import re
import sys
import types
from dataclasses import dataclass, field

import aiocron

from .irc import irc_lower, mask_match

log = logging.getLogger("dirtbot.scripts")

SCRIPT_NAME = re.compile(r"^[A-Za-z0-9_]+$")
WATCH_INTERVAL = 2


# Decorators. They only label functions; the loader collects them, so
# reloading a script never leaves stale registrations behind.

def on(*events):
    """Call this function for every line with one of these IRC commands
    ("privmsg", "join", "001"...), or "*" for every line."""
    def decorate(fn):
        fn.__dict__.setdefault("_dirtbot_events", []).extend(e.lower() for e in events)
        return fn
    return decorate


@dataclass
class CommandSpec:
    name: str
    aliases: tuple = ()
    help: str = ""
    admin: bool = False
    fn: object = field(default=None, repr=False)
    script: object = field(default=None, repr=False)


def command(name, *aliases, help="", admin=False):
    """Run this function for "!name args". admin=True limits it to the
    hostmasks in the config's "admins" list."""
    def decorate(fn):
        fn._dirtbot_command = CommandSpec(
            name.lower(), tuple(a.lower() for a in aliases),
            help or (fn.__doc__ or "").strip(), admin,
        )
        return fn
    return decorate


def cron(spec):
    """Run this function on a cron schedule, e.g. "0 * * * *" for hourly.
    A sixth field gives seconds."""
    def decorate(fn):
        fn.__dict__.setdefault("_dirtbot_crons", []).append(spec)
        return fn
    return decorate


class Context:
    """What a handler gets: the bot, plus the connection and line that
    triggered it (both None for cron jobs)."""

    def __init__(self, bot, script, conn=None, line=None):
        self.bot = bot
        self.script = script
        self.conn = conn
        self.line = line
        self.command = None     # set for commands: the name used
        self.args = ""          # set for commands: everything after it

    @property
    def store(self):
        """This script's persistent key/value store."""
        return self.script.store

    @property
    def config(self):
        """This script's section of the config's "script_config"."""
        return self.script.config

    @property
    def log(self):
        return self.script.log

    @property
    def is_admin(self):
        return self.line is not None and self.bot.is_admin(self.line.prefix)

    @property
    def channel(self):
        """The tracked Channel the line came from, or None."""
        if self.conn is None or self.line is None:
            return None
        return self.conn.get_channel(self.line.channel)

    @property
    def user(self):
        """The tracked User who sent the line, or None if we share no channel."""
        if self.conn is None or self.line is None:
            return None
        return self.conn.get_user(self.line.nick)

    @property
    def reply_target(self):
        return self.line.channel or self.line.nick

    def reply(self, text):
        """Answer in the channel the line came from, or privately."""
        self.conn.msg(self.reply_target, text)


class Script:
    def __init__(self, manager, name, module, path=None, mtime=None):
        bot = manager.bot
        self.manager = manager
        self.name = name
        self.module = module
        self.path = path
        self.mtime = mtime
        self.store = bot.storage.namespace(name)
        self.config = bot.config.get("script_config", {}).get(name, {})
        self.log = logging.getLogger("dirtbot.scripts.%s" % name)
        self.errors = 0
        self.disabled = False
        self.handlers = {}      # event -> [fn]
        self.commands = []      # [CommandSpec]
        self.cron_specs = []    # [(spec, fn)]
        self.crons = []         # running aiocron.Cron objects

        for _, fn in inspect.getmembers(module, callable):
            if getattr(fn, "__module__", None) != module.__name__:
                continue    # imported from elsewhere
            for event in getattr(fn, "_dirtbot_events", ()):
                self.handlers.setdefault(event, []).append(fn)
            spec = getattr(fn, "_dirtbot_command", None)
            if spec:
                self.commands.append(CommandSpec(
                    spec.name, spec.aliases, spec.help, spec.admin, fn, self))
            for cron_spec in getattr(fn, "_dirtbot_crons", ()):
                self.cron_specs.append((cron_spec, fn))

    def start(self):
        loop = asyncio.get_running_loop()
        for spec, fn in self.cron_specs:
            async def job(fn=fn):
                await self.manager.call(self, fn, Context(self.manager.bot, self))
            self.crons.append(aiocron.crontab(spec, func=job, start=True, loop=loop))

    def stop(self):
        for c in self.crons:
            c.stop()
        self.crons = []


class ScriptManager(dict):
    """Loads scripts, dispatches lines and commands to them, and reloads
    them when their files change."""

    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        config = bot.config
        self.dir = os.path.abspath(config["scripts"]) if config.get("scripts") else None
        self.prefix = config.get("prefix", "!")
        self.timeout = float(config.get("script_timeout", 30))
        self.max_errors = int(config.get("script_max_errors", 10))
        self.auto_reload = bool(config.get("auto_reload", True))
        # Commands nobody can use, admins included, e.g. ["run"].
        self.disabled_commands = {
            c.lower()[len(self.prefix):] if self.prefix and c.startswith(self.prefix) else c.lower()
            for c in config.get("disabled_commands", [])
        }
        # Users whose commands are ignored: nicks or nick!user@host masks.
        self.blocked_users = [
            m if "!" in m or "@" in m else m + "!*@*"
            for m in config.get("blocked_users", [])
        ]
        self._tasks = set()
        self._broken = {}       # path -> mtime of a file that failed to load
        # Not auto-loaded: scripts the config disables, and ones unloaded by
        # hand. Loading one by name (!load) clears it until the next restart.
        self.held = {n.lower() for n in config.get("disabled_scripts", [])}
        self._watcher = None

    # Loading

    def start(self):
        from . import core
        self._add(Script(self, "core", core))
        if self.dir and not os.path.isdir(self.dir):
            log.error("Scripts directory %s doesn't exist.", self.dir)
            self.dir = None
        if self.dir:
            for name in self.available():
                if name not in self.held:
                    self.load(name)
            if self.auto_reload:
                self._watcher = asyncio.create_task(self._watch())
        else:
            log.warning("No scripts directory; only core commands are available.")

    def available(self):
        if not self.dir:
            return []
        return sorted(
            f[:-3] for f in os.listdir(self.dir)
            if f.endswith(".py") and not f.startswith("_") and SCRIPT_NAME.match(f[:-3])
        )

    def path_for(self, name):
        return os.path.join(self.dir, name + ".py") if self.dir else None

    def load(self, name):
        """Load or reload a script by name. Returns an error message or None."""
        if not SCRIPT_NAME.match(name) or name == "core":
            return "Invalid script name."
        self.held.discard(name)
        path = self.path_for(name)
        if not path or not os.path.isfile(path):
            return "No such script: %s" % name
        module_name = "dirtbot_scripts.%s" % name
        module = types.ModuleType(module_name)
        module.__file__ = path
        mtime = os.path.getmtime(path)
        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module   # dataclasses and pickle look here
        try:
            with open(path, encoding="utf-8") as f:
                source = f.read()
            # Compile it ourselves rather than import: no stale bytecode on
            # quick successive edits, and no __pycache__ in the scripts dir.
            exec(compile(source, path, "exec"), module.__dict__)
            script = Script(self, name, module, path, mtime)
        except Exception as e:
            log.exception("Failed to load %s", path)
            if previous is not None:
                sys.modules[module_name] = previous
            else:
                sys.modules.pop(module_name, None)
            self._broken[path] = mtime
            return "Failed to load %s: %s: %s" % (name, type(e).__name__, e)
        self._broken.pop(path, None)
        if name in self:
            self.unload(name)
        sys.modules[module_name] = module
        self._add(script)
        log.info("Loaded %s", path)
        return None

    def _add(self, script):
        self[script.name] = script
        script.start()
        setup = getattr(script.module, "setup", None)
        if callable(setup):
            self._spawn(self.call(script, setup, Context(self.bot, script)))

    def unload(self, name, hold=False):
        """Unload a script. hold=True keeps the watcher from loading it again."""
        if hold:
            self.held.add(name)
        script = self.pop(name, None)
        if script is None:
            return "%s isn't loaded." % name
        script.stop()
        teardown = getattr(script.module, "teardown", None)
        if callable(teardown):
            try:
                teardown(Context(self.bot, script))
            except Exception:
                script.log.exception("Error in teardown")
        sys.modules.pop(script.module.__name__, None)
        log.info("Unloaded %s", name)
        return None

    def reload_all(self):
        log.info("Reloading scripts.")
        for name in list(self):
            if name != "core":
                self.unload(name)
        for name in self.available():
            if name not in self.held:
                self.load(name)

    def stop(self):
        if self._watcher:
            self._watcher.cancel()
        for name in list(self):
            self.unload(name)
        for task in self._tasks:
            task.cancel()

    async def _watch(self):
        """Poll the scripts directory and pick up new, changed and deleted files."""
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            try:
                present = set(self.available())
                for name in present - self.held:
                    path = self.path_for(name)
                    mtime = os.path.getmtime(path)
                    script = self.get(name)
                    if self._broken.get(path) == mtime:
                        continue
                    if script is None or script.mtime != mtime:
                        self.load(name)
                for name in list(self):
                    if name != "core" and name not in present:
                        self.unload(name)
            except OSError:
                pass    # file vanished between listdir and stat

    # Running handlers

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def call(self, script, fn, ctx):
        """Run one handler, keeping its failures from affecting anything else."""
        if script.disabled:
            return
        try:
            result = fn(ctx)
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, self.timeout)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            script.log.error("%s timed out after %gs", fn.__name__, self.timeout)
            self._failed(script)
        except Exception:
            script.log.exception("Error in %s", fn.__name__)
            self._failed(script)
        else:
            script.errors = 0

    def _failed(self, script):
        script.errors += 1
        if self.max_errors and script.errors >= self.max_errors and not script.disabled:
            script.disabled = True
            script.stop()
            script.log.error("Disabled after %d errors in a row; reload it to re-enable.",
                             script.errors)

    def dispatch(self, conn, line):
        """Schedule every handler interested in this line."""
        jobs = []
        for script in list(self.values()):
            if script.disabled:
                continue
            for fn in script.handlers.get(line.command, []) + script.handlers.get("*", []):
                jobs.append((script, fn, Context(self.bot, script, conn, line)))

        parsed = self.parse_command(conn, line)
        if parsed and line.prefix and any(
                mask_match(m, line.prefix) for m in self.blocked_users):
            parsed = None
        if parsed:
            name, args = parsed
            spec = self.find_command(name)
            if spec and not spec.script.disabled:
                ctx = Context(self.bot, spec.script, conn, line)
                ctx.command, ctx.args = name, args
                if spec.admin and not ctx.is_admin:
                    conn.notice(line.nick, "Permission denied.")
                else:
                    jobs.append((spec.script, spec.fn, ctx))

        if jobs:
            self._spawn(self._run_jobs(jobs))

    async def _run_jobs(self, jobs):
        for script, fn, ctx in jobs:
            await self.call(script, fn, ctx)

    def parse_command(self, conn, line):
        """Return (command, args) for "!cmd args", "nick: cmd args" or a
        private "cmd args"; otherwise None."""
        if line.command != "privmsg" or not line.nick:
            return None
        text = line.text.strip()
        private = irc_lower(line.target) == irc_lower(conn.nick)
        addressed = re.match(r"%s[:,]\s+" % re.escape(conn.nick), text, re.IGNORECASE)
        if self.prefix and text.startswith(self.prefix):
            body = text[len(self.prefix):]
        elif addressed:
            body = text[addressed.end():]
        elif private and not text.startswith("\x01"):
            body = text
        else:
            return None
        name, _, args = body.strip().partition(" ")
        if not name:
            return None
        return name.lower(), args.strip()

    def commands(self):
        for script in self.values():
            if script.disabled:
                continue
            for spec in script.commands:
                names = {spec.name, *spec.aliases}
                if not names & self.disabled_commands:
                    yield spec

    def find_command(self, name):
        for spec in self.commands():
            if name == spec.name or name in spec.aliases:
                return spec
        return None


def is_admin(config, hostmask):
    return any(mask_match(mask, hostmask) for mask in config.get("admins", []))
