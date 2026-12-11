"""
Relay channel messages from every other network to one network.

script_config.relay:
    "to": "network"            name (or host) of the connection to relay to
    "channels": ["#chan"]      channels there (default: its autojoin list)
"""
from dirtbot import on


@on("privmsg")
def relay(ctx):
    to = ctx.config.get("to")
    line = ctx.line
    if not to or not line.channel or ctx.conn.name == to:
        return
    dest = ctx.bot.connections.get(to)
    if dest is None:
        return
    action = line.action
    if action is not None:
        text = "* %s/%s@%s %s" % (line.nick, line.channel, ctx.conn.name, action)
    elif line.text.startswith("\x01"):
        return  # other CTCP
    else:
        text = "<%s/%s@%s> %s" % (line.nick, line.channel, ctx.conn.name, line.text)
    channels = ctx.config.get("channels") or [c.split()[0] for c in dest.autojoin]
    for channel in channels:
        dest.msg(channel, text)
