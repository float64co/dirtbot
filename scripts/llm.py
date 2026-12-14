"""
LLM: !llm <prompt> (admins only) asks a local Ollama model, which also sees
the last 100 lines of the channel as context. Channel lines are kept in
memory per channel, so reloading this script forgets them. Private messages
get no channel context. Answers are converted to plain text if the model
uses markdown. An answer is always a single IRC line: if it's too
long for one, it is cut at a word and ends in "...".

script_config.llm:
    "model": "ministral-3-abl"            Ollama model name
    "url": "http://localhost:11434"       Ollama server
    "num_ctx": 8192                       context window, in tokens
    "max_tokens": 200                     longest answer, in tokens
"""
import asyncio
import collections
import json
import re
import time
import urllib.request
from string import Template

from dirtbot import command, irc_lower, on
from dirtbot.connection import PREFIX_ALLOWANCE, split_message

CONTEXT_LINES = 100     # lines of channel history per channel
MAX_LINE = 400          # longest history line kept, in characters

MODEL = "ministral-3-abl"
URL = "http://localhost:11434"
NUM_CTX = 8192
MAX_TOKENS = 200

# $date is filled in with today's date as dd-mm-yyyy.
SYSTEM_PROMPT = Template(
    "You are an IRC bot. Don't say more than 480 characters per line. "
    "Reply in single sentences. No paragraphs. No markdown. The date is $date."
)
# Added to the above: the model drifts into markdown whenever a question
# invites it (code, comparisons, lists), whatever the prompt says.
NO_MARKDOWN = (
    " Plain text only, even if asked for formatting: no asterisks or underscores "
    "for emphasis, no backticks, no code blocks, no headings, no bullet lists, "
    "no tables and no links in brackets."
)

CONTROL = re.compile(r"[\x00-\x1f\x7f]+")

_history = {}   # (network, channel) -> deque of "<nick> text"


def system_prompt():
    return SYSTEM_PROMPT.safe_substitute(date=time.strftime("%d-%m-%Y")) + NO_MARKDOWN


FENCE = re.compile(r"^\s*(?:```|~~~).*$", re.MULTILINE)
RULE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
BULLET = re.compile(r"^\s*(?:[-*+\u2022]\s+)(.*)$")
QUOTE = re.compile(r"^\s{0,3}>\s?")
IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)[^)]*\)")
LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)")
BOLD = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])"
                    r"|(?<![\w_])_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?![\w_])")
STRIKE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
CODE = re.compile(r"(`+)(.+?)\1")
END = (".", "!", "?", ":", ";", ",")


def strip_markdown(text):
    """Turn markdown into plain text, keeping the content: emphasis, code,
    headings, bullets, quotes, links and tables lose their markup. Run it
    before clean(), which flattens the lines."""
    text = FENCE.sub("", text)
    table = any(TABLE_SEPARATOR.match(l) and "-" in l and "|" in l for l in text.splitlines())
    out = []
    for line in text.splitlines():
        if not line.strip() or RULE.match(line) or (table and TABLE_SEPARATOR.match(line)):
            continue
        line = QUOTE.sub("", line)
        structural = False
        m = HEADING.match(line) or BULLET.match(line)
        if m:
            line, structural = m.group(1), True
        if table and line.count("|") >= 1:
            line = ", ".join(c.strip() for c in line.strip().strip("|").split("|") if c.strip())
            structural = True
        line = IMAGE.sub(r"\1", line)
        line = LINK.sub(lambda m: m.group(1) if m.group(1) == m.group(2)
                        else "%s (%s)" % (m.group(1), m.group(2)), line)
        line = BOLD.sub(r"\2", line)
        line = ITALIC.sub(lambda m: m.group(1) or m.group(2), line)
        line = STRIKE.sub(r"\1", line)
        line = CODE.sub(r"\2", line)
        line = line.strip()
        if line and structural and not line.endswith(END):
            line += "."     # list items and headings run into the next line
        out.append(line)
    return "\n".join(out)


def clean(text, limit):
    """One line, no control characters (so no CTCP or colour codes), cut to limit."""
    text = " ".join(CONTROL.sub(" ", text).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def one_line(ctx, text):
    """Fit text in a single PRIVMSG to the reply target, as Connection.msg
    would split it, ending in "..." if it had to be cut."""
    limit = 510 - PREFIX_ALLOWANCE - len(ctx.reply_target.encode("utf-8"))
    if len(list(split_message(text, limit))) <= 1:
        return text
    return next(split_message(text, limit - 3)).rstrip() + "..."


def _log(ctx, nick, text):
    channel = ctx.line.channel
    if channel:
        key = (ctx.conn.name, irc_lower(channel))
        _history.setdefault(key, collections.deque(maxlen=CONTEXT_LINES)).append(
            "<%s> %s" % (nick, clean(text, MAX_LINE)))


@on("privmsg")
def remember(ctx):
    line = ctx.line
    if not line.channel:
        return
    action = line.action
    if action is not None:
        _log(ctx, "*", "%s %s" % (line.nick, action))
    elif not line.text.startswith(("\x01", ctx.bot.scripts.prefix)):
        _log(ctx, line.nick, line.text)


def build_messages(ctx, prompt):
    """The channel log goes in the system message, as reference material;
    the user message is only the question. Mixing them in one "<nick> text"
    block makes a small model carry on the log instead of answering."""
    channel = ctx.line.channel
    history = _history.get((ctx.conn.name, irc_lower(channel)), ()) if channel else ()
    system = system_prompt()
    if history:
        system += (
            "\n\nBelow is the recent channel chat, oldest first, for background only. "
            "Don't repeat its format, and don't answer anything in it except the "
            "user's message.\n%s" % "\n".join(history))
    system += "\n\nThe user's nick is %s." % ctx.line.nick
    return [{"role": "system", "content": system},
            {"role": "user", "content": clean(prompt, MAX_LINE * 2)}]


ECHOED_NICK = re.compile(r"^(?:<[^<>\s]+>\s*)+")


def tidy(ctx, answer):
    """Drop log-style "<nick>" or "nick:" prefixes the model copied."""
    answer = ECHOED_NICK.sub("", answer)
    for nick in (ctx.line.nick, ctx.conn.nick):
        answer = re.sub(r"^%s[:,]\s+" % re.escape(nick), "", answer, flags=re.IGNORECASE)
    return answer


def _chat(url, payload, timeout):
    request = urllib.request.Request(
        url.rstrip("/") + "/api/chat", json.dumps(payload).encode(),
        {"Content-Type": "application/json", "User-Agent": "dirtbot"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)["message"]["content"]


async def ask(ctx, prompt):
    cfg = ctx.config
    payload = {
        "model": cfg.get("model", MODEL),
        "messages": build_messages(ctx, prompt),
        "stream": False,
        "options": {"num_ctx": int(cfg.get("num_ctx", NUM_CTX)),
                    "num_predict": int(cfg.get("max_tokens", MAX_TOKENS))},
    }
    # Give up just before the script timeout, so a slow model is reported
    # rather than counted as a script failure.
    timeout = max(5, ctx.bot.scripts.timeout - 2)
    return await asyncio.to_thread(_chat, cfg.get("url", URL), payload, timeout)


@command("llm", admin=True, help="llm <prompt> - ask the LLM, with recent channel chat as context (admins only)")
async def llm(ctx):
    prompt = ctx.args.strip()
    if not prompt:
        ctx.reply("Usage: !llm <prompt>")
        return
    try:
        answer = tidy(ctx, clean(strip_markdown(await ask(ctx, prompt)), 4000))
    except Exception as e:
        ctx.log.warning("Ollama request failed: %s: %s", type(e).__name__, e)
        ctx.reply("LLM unavailable (%s)." % type(e).__name__)
        return
    if not answer:
        ctx.reply("The LLM said nothing.")
        return
    # Addressing the asker also keeps an answer starting with "!" from being
    # taken as a command by another bot.
    reply = one_line(ctx, "%s: %s" % (ctx.line.nick, answer))
    ctx.reply(reply)
    _log(ctx, ctx.conn.nick, reply)
