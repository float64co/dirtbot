"""
Hacker News: every hour, post the highest front-page story that hasn't been
posted yet. !hn shows the top story not yet posted. Anything
posted (by cron or !hn) is remembered and never repeated.

script_config.hn:
    "channels": ["#chan", ...]   where to post (default: every joined channel)
    "feed": "https://..."        RSS feed URL
"""
import asyncio
import urllib.request
import xml.etree.ElementTree as ET

from dirtbot import command, cron, irc_lower

FEED = "https://news.ycombinator.com/rss"
MAX_FEED_BYTES = 2 * 1024 * 1024
REMEMBER = 500  # how many posted links to remember


def _download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "dirtbot"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read(MAX_FEED_BYTES)


async def fetch(ctx):
    """Return the feed's items as dicts with title, link and comments."""
    data = await asyncio.to_thread(_download, ctx.config.get("feed", FEED))
    root = ET.fromstring(data)
    return [
        {
            "title": " ".join((item.findtext("title") or "").split()),
            "link": (item.findtext("link") or "").strip(),
            "comments": (item.findtext("comments") or "").strip(),
        }
        for item in root.iter("item")
        if item.findtext("link")
    ]


def format_item(item):
    text = "[HN] %s - %s" % (item["title"], item["link"])
    if item["comments"] and item["comments"] != item["link"]:
        text += " (comments: %s)" % item["comments"]
    return text


def targets(ctx):
    wanted = {irc_lower(c) for c in ctx.config.get("channels", [])}
    for conn in ctx.bot.connections.values():
        for key, channel in sorted(conn.channels.items()):
            if not wanted or key in wanted:
                yield conn, channel.name


async def take_next(ctx):
    """Return the top story not yet said, recording it so it's never repeated."""
    items = await fetch(ctx)
    posted = ctx.store.get("posted", [])
    for item in items:
        if item["link"] not in posted:
            posted.append(item["link"])
            ctx.store.set("posted", posted[-REMEMBER:])
            return item
    return None


async def post_next(ctx):
    item = await take_next(ctx)
    if not item:
        ctx.log.info("No new stories to post.")
        return
    for conn, channel in targets(ctx):
        conn.msg(channel, format_item(item))


@cron("0 * * * *")
async def hourly(ctx):
    await post_next(ctx)


@command("hn", help="hn - show the top Hacker News story not yet posted")
async def hn(ctx):
    item = await take_next(ctx)
    ctx.reply(format_item(item) if item else "No new stories right now.")
