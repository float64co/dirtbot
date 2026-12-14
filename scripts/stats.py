"""
!stats [nick]: what someone says in channels, how much, when, and their
reading level.

Reading level is the Flesch-Kincaid grade (US school grade needed to follow
the text) and the Flesch reading ease (0-100, higher is easier), worked out
from running totals of words, sentences and syllables. Syllables are counted
with a heuristic, so treat the result as a rough guide; it only makes sense
for English. Only channel messages are counted, not commands or private
messages. Stats are kept per network, per nick.
"""
import re
import time

from dirtbot import command, irc_lower, on

MIN_WORDS = 100     # words needed before reporting a reading level
URL = re.compile(r"\b(?:https?://|www\.)\S+", re.IGNORECASE)
WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)*")
SENTENCE_END = re.compile(r"[.!?]+")


def syllables(word):
    word = word.lower().replace("'", "")
    if len(word) <= 3:
        return 1
    word = re.sub(r"(?:[^laeiouy]es|[^laeiouytd]ed|[^laeiouy]e)$", "", word)   # silent e
    word = re.sub(r"^y", "", word)
    return max(1, len(re.findall(r"[aeiouy]{1,2}", word)))


def analyse(text):
    """Return (words, letters, sentences, syllables) for one message."""
    text = URL.sub(" ", text)
    words = WORD.findall(text)
    if not words:
        return 0, 0, 0, 0
    # A line without a full stop still counts as one sentence.
    sentences = sum(1 for part in SENTENCE_END.split(text) if WORD.search(part))
    return (len(words), sum(len(w) for w in words), max(1, sentences),
            sum(syllables(w) for w in words))


def reading_level(record):
    """Return (Flesch-Kincaid grade, Flesch reading ease), or None if too little text."""
    words, sentences, syl = record["words"], record["sentences"], record["syllables"]
    if words < MIN_WORDS or not sentences:
        return None
    per_sentence, per_word = words / sentences, syl / words
    grade = 0.39 * per_sentence + 11.8 * per_word - 15.59
    ease = 206.835 - 1.015 * per_sentence - 84.6 * per_word
    # The formulas run off the ends of their scales for extreme text.
    return max(0.0, grade), min(100.0, max(0.0, ease))


def describe_ease(ease):
    for floor, label in ((90, "very easy"), (80, "easy"), (70, "fairly easy"),
                         (60, "plain English"), (50, "fairly difficult"),
                         (30, "difficult")):
        if ease >= floor:
            return label
    return "very difficult"


def _key(ctx, nick):
    return "%s:%s" % (ctx.conn.name, irc_lower(nick))


def _new_record(nick):
    return {
        "nick": nick, "first": time.time(), "last": time.time(),
        "lines": 0, "words": 0, "letters": 0, "sentences": 0, "syllables": 0,
        "questions": 0, "exclamations": 0, "shouts": 0, "actions": 0, "links": 0,
        "hours": [0] * 24, "channels": {},
    }


@on("privmsg")
def count(ctx):
    line = ctx.line
    if not line.channel or not line.nick:
        return
    text = line.action
    if text is None:
        text = line.text
        if text.startswith("\x01") or text.startswith(ctx.bot.scripts.prefix):
            return
    key = _key(ctx, line.nick)
    record = ctx.store.get(key) or _new_record(line.nick)
    words, letters, sentences, syl = analyse(text)

    record["nick"] = line.nick
    record["last"] = line.time
    record["lines"] += 1
    record["words"] += words
    record["letters"] += letters
    record["sentences"] += sentences
    record["syllables"] += syl
    record["actions"] += line.action is not None
    record["questions"] += text.rstrip().endswith("?")
    record["exclamations"] += text.rstrip().endswith("!")
    record["links"] += len(URL.findall(text))
    caps = [c for c in URL.sub("", text) if c.isalpha()]
    record["shouts"] += len(caps) >= 5 and all(c.isupper() for c in caps)
    record["hours"][time.localtime(line.time).tm_hour] += 1
    channel = irc_lower(line.channel)
    record["channels"][channel] = record["channels"].get(channel, 0) + 1
    ctx.store.set(key, record)


def _percent(part, whole):
    return "%d%%" % round(100 * part / whole) if whole else "0%"


@command("stats", admin=True, help="stats [nick] - message stats and reading level for a nick (or you) (admins only)")
def stats(ctx):
    nick = ctx.args.split()[0] if ctx.args else ctx.line.nick
    record = ctx.store.get(_key(ctx, nick))
    if not record or not record["lines"]:
        ctx.reply("No stats for %s yet." % nick)
        return
    lines = record["lines"]
    words = record["words"]
    peak = max(range(24), key=lambda h: record["hours"][h])
    top_key = max(record["channels"].items(), key=lambda kv: kv[1])[0]
    tracked = ctx.conn.get_channel(top_key)
    top_channel = tracked.name if tracked else top_key
    channel = ctx.channel
    started = time.localtime(record["first"])

    first = "%s: %s lines and %s words since %s (%.1f words a line, %.1f letters a word). " % (
        record["nick"], format(lines, ","), format(words, ","),
        "%d %s" % (started.tm_mday, time.strftime("%b %Y", started)),
        words / lines, record["letters"] / words if words else 0)
    first += "%s questions, %s exclamations, %s shouting, %d actions, %d links. " % (
        _percent(record["questions"], lines), _percent(record["exclamations"], lines),
        _percent(record["shouts"], lines), record["actions"], record["links"])
    first += "Busiest around %02d:00, mostly in %s." % (peak, top_channel)

    # Live state from channel tracking.
    if channel is not None and nick in channel:
        user = ctx.conn.get_user(nick)
        status = "op" if channel.is_op(nick) else "voiced" if channel.is_voiced(nick) else ""
        first += " Here now%s%s." % (" as " + status if status else "",
                                    ", away" if user and user.away else "")
    ctx.reply(first)

    level = reading_level(record)
    if level is None:
        ctx.reply("Reading level: not enough text yet (%d of %d words)." % (words, MIN_WORDS))
    else:
        grade, ease = level
        ctx.reply("Reading level: Flesch-Kincaid grade %.1f, reading ease %.0f (%s)." % (
            grade, ease, describe_ease(ease)))
