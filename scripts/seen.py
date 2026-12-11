"""
!seen <nick>: when a nick was last active, and what they were doing.

Only channel activity is recorded, never private messages. Nicks are tracked
per network.
"""
import time

from dirtbot import command, irc_lower, on


def _key(ctx, nick):
    return "%s:%s" % (ctx.conn.name, irc_lower(nick))


def _record(ctx, nick, doing):
    ctx.store.set(_key(ctx, nick), {"nick": nick, "time": time.time(), "doing": doing})


def ago(seconds):
    seconds = int(seconds)
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size or (unit == "s" and not parts):
            parts.append("%d%s" % (seconds // size, unit))
            seconds %= size
    return " ".join(parts[:2])


@on("privmsg")
def message(ctx):
    line = ctx.line
    if not line.channel or not line.nick:
        return
    action = line.action
    if action is not None:
        _record(ctx, line.nick, "in %s: * %s %s" % (line.channel, line.nick, action))
    elif not line.text.startswith("\x01"):
        _record(ctx, line.nick, 'in %s saying "%s"' % (line.channel, line.text))


@on("join")
def join(ctx):
    _record(ctx, ctx.line.nick, "joining %s" % ctx.line.target)


@on("part")
def part(ctx):
    line = ctx.line
    reason = line.params[1] if len(line.params) > 1 else ""
    _record(ctx, line.nick, "leaving %s%s" % (line.target, " (%s)" % reason if reason else ""))


@on("quit")
def quit_(ctx):
    _record(ctx, ctx.line.nick, "quitting (%s)" % ctx.line.text)


@on("nick")
def nick(ctx):
    old, new = ctx.line.nick, ctx.line.text
    _record(ctx, old, "changing nick to %s" % new)
    _record(ctx, new, "changing nick from %s" % old)


@on("kick")
def kick(ctx):
    line = ctx.line
    if len(line.params) > 1:
        _record(ctx, line.params[1], "being kicked from %s by %s" % (line.target, line.nick))


@command("seen", help="seen <nick> - when <nick> was last active")
def seen(ctx):
    if not ctx.args:
        ctx.reply("Usage: %sseen <nick>" % ctx.bot.scripts.prefix)
        return
    who = ctx.args.split()[0]
    if irc_lower(who) == irc_lower(ctx.conn.nick):
        ctx.reply("I'm right here.")
    elif irc_lower(who) == irc_lower(ctx.line.nick):
        ctx.reply("You're right here.")
    else:
        record = ctx.store.get(_key(ctx, who))
        if record is None:
            ctx.reply("I haven't seen %s." % who)
        else:
            ctx.reply("%s was last seen %s ago, %s." % (
                record["nick"], ago(time.time() - record["time"]), record["doing"]))
