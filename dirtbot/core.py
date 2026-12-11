"""
Built-in commands: help and script management. Loaded as the "core" script.
"""
from .scripts import command


@command("help", help="help [command] - list commands, or show help for one")
def help_(ctx):
    scripts = ctx.bot.scripts
    if ctx.args:
        spec = scripts.find_command(ctx.args.split()[0].lstrip(scripts.prefix).lower())
        if spec is None:
            ctx.reply("No such command.")
        else:
            ctx.reply(spec.help or "No help for %s." % spec.name)
        return
    admin = ctx.is_admin
    names = sorted(
        scripts.prefix + spec.name
        for spec in scripts.commands()
        if admin or not spec.admin
    )
    ctx.reply("Commands: %s" % " ".join(names))


@command("scripts", admin=True, help="scripts - list loaded and available scripts")
def scripts_(ctx):
    manager = ctx.bot.scripts
    loaded = [
        name + (" (disabled)" if script.disabled else "")
        for name, script in sorted(manager.items())
    ]
    unloaded = [name for name in manager.available() if name not in manager]
    ctx.reply("Loaded: %s" % ", ".join(loaded))
    if unloaded:
        ctx.reply("Not loaded: %s" % ", ".join(unloaded))


@command("load", admin=True, help="load <script> - load a script from the scripts directory")
def load(ctx):
    _each(ctx, ctx.bot.scripts.load, "Loaded")


@command("reload", admin=True,
         help="reload [script...] - reload scripts (all of them if none are named)")
def reload_(ctx):
    if not ctx.args:
        ctx.bot.scripts.reload_all()
        ctx.reply("Reloaded all scripts.")
    else:
        _each(ctx, ctx.bot.scripts.load, "Reloaded")


@command("unload", admin=True, help="unload <script> - unload a script")
def unload(ctx):
    def unload_one(name):
        if name == "core":
            return "core can't be unloaded."
        return ctx.bot.scripts.unload(name, hold=True)
    _each(ctx, unload_one, "Unloaded")


def _each(ctx, action, verb):
    names = ctx.args.split()
    if not names:
        ctx.reply("Which script?")
        return
    for name in names:
        error = action(name)
        ctx.reply(error or "%s %s." % (verb, name))
