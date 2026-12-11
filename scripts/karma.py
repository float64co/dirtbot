"""
Karma: "thing++" or "thing--" in a channel, or "(some thing)++" for more
than one word. !karma <thing> shows a score; !karma alone shows the top and
bottom few. Scores are kept per network.
"""
import re

from dirtbot import command, irc_lower, on

# A word, or (words in brackets), directly followed by ++ or -- and then
# whitespace, punctuation or the end of the message.
KARMA = re.compile(r"(?:(?<=\s)|^)(?:\(([^()]+)\)|([^\s()]+?))(\+\+|--)(?=[\s,.;:!?]|$)")


def _key(ctx, thing):
    return "%s:%s" % (ctx.conn.name, irc_lower(thing))


def _get(ctx, thing):
    return ctx.store.get(_key(ctx, thing), {"name": thing, "score": 0})


@on("privmsg")
def karma_change(ctx):
    line = ctx.line
    if not line.channel or line.text.startswith(ctx.bot.scripts.prefix):
        return
    changed = set()
    for bracketed, word, op in KARMA.findall(line.text):
        thing = (bracketed or word).strip()
        key = irc_lower(thing)
        if not thing.strip("+-") or key in changed:
            continue
        changed.add(key)
        if key == irc_lower(line.nick):
            if op == "++":
                ctx.reply("%s: no self-karma." % line.nick)
            continue
        record = _get(ctx, thing)
        record["score"] += 1 if op == "++" else -1
        ctx.store.set(_key(ctx, thing), record)


@command("karma", help="karma [thing] - show a karma score, or the best and worst")
def karma(ctx):
    if ctx.args:
        record = _get(ctx, ctx.args.strip().strip("()"))
        ctx.reply("%s has karma of %d." % (record["name"], record["score"]))
        return
    scores = [v for _, v in ctx.store.items(ctx.conn.name + ":") if v["score"]]
    if not scores:
        ctx.reply("Nobody has any karma yet.")
        return
    scores.sort(key=lambda r: r["score"], reverse=True)
    fmt = lambda records: ", ".join("%s (%d)" % (r["name"], r["score"]) for r in records)
    ctx.reply("Best: %s" % fmt([r for r in scores[:5] if r["score"] > 0]))
    worst = [r for r in scores[::-1][:5] if r["score"] < 0]
    if worst:
        ctx.reply("Worst: %s" % fmt(worst))
