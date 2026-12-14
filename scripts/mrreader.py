"""
News readers: like hn, but for CNN, CBS News, NBC News and Fox News. Every hour
each outlet posts its newest headline that hasn't been posted yet (staggered
so they don't all land at once). !cnn, !cbs, !nbc and !fox show the top
headline not yet posted. Anything posted (by cron or command) is remembered
and never repeated.

script_config.mrreader:
    "channels": ["#chan", ...]   where to post (default: every joined channel)
    "feeds": {"cnn": "https://..."}   override any outlet's RSS feed URL
"""
import asyncio
import urllib.request
import xml.etree.ElementTree as ET

from dirtbot import command, cron, irc_lower

SOURCES = {
    "cnn": ("CNN", "http://rss.cnn.com/rss/cnn_topstories.rss"),
    "cbs": ("CBS", "https://www.cbsnews.com/latest/rss/main"),
    "nbc": ("NBC", "https://feeds.nbcnews.com/nbcnews/public/news"),
    "fox": ("FOX", "https://moxie.foxnews.com/google-publisher/latest.xml"),
}
MAX_FEED_BYTES = 2 * 1024 * 1024
REMEMBER = 500  # how many posted links to remember per outlet


def _download(url):
    request = urllib.request.Request(url, headers={"User-Agent": "dirtbot"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read(MAX_FEED_BYTES)


async def fetch(ctx, key):
    """Return the outlet's feed items as dicts with title and link."""
    url = ctx.config.get("feeds", {}).get(key, SOURCES[key][1])
    data = await asyncio.to_thread(_download, url)
    root = ET.fromstring(data)
    return [
        {
            "title": " ".join((item.findtext("title") or "").split()),
            "link": (item.findtext("link") or "").strip(),
        }
        for item in root.iter("item")
        if item.findtext("link")
    ]


def format_item(key, item):
    return "[%s] %s - %s" % (SOURCES[key][0], item["title"], item["link"])


def targets(ctx):
    wanted = {irc_lower(c) for c in ctx.config.get("channels", [])}
    for conn in ctx.bot.connections.values():
        for chan_key, channel in sorted(conn.channels.items()):
            if not wanted or chan_key in wanted:
                yield conn, channel.name


async def take_next(ctx, key):
    """Return the top headline not yet said, recording it so it's never repeated."""
    items = await fetch(ctx, key)
    store_key = "posted_" + key
    posted = ctx.store.get(store_key, [])
    for item in items:
        if item["link"] not in posted:
            posted.append(item["link"])
            ctx.store.set(store_key, posted[-REMEMBER:])
            return item
    return None


async def post_next(ctx, key):
    try:
        item = await take_next(ctx, key)
    except Exception as exc:
        ctx.log.warning("%s feed failed: %s", key, exc)
        return
    if not item:
        ctx.log.info("No new %s stories to post.", key)
        return
    for conn, channel in targets(ctx):
        conn.msg(channel, format_item(key, item))


async def reply_next(ctx, key):
    try:
        item = await take_next(ctx, key)
    except Exception as exc:
        ctx.log.warning("%s feed failed: %s", key, exc)
        ctx.reply("Couldn't fetch the %s feed." % SOURCES[key][0])
        return
    ctx.reply(format_item(key, item) if item else "No new %s stories right now." % SOURCES[key][0])


@cron("0 * * * *")
async def hourly_cnn(ctx):
    await post_next(ctx, "cnn")


@cron("15 * * * *")
async def hourly_cbs(ctx):
    await post_next(ctx, "cbs")


@cron("30 * * * *")
async def hourly_nbc(ctx):
    await post_next(ctx, "nbc")


@cron("45 * * * *")
async def hourly_fox(ctx):
    await post_next(ctx, "fox")


@command("cnn", help="cnn - show the top CNN story not yet posted")
async def cnn(ctx):
    await reply_next(ctx, "cnn")


@command("cbs", help="cbs - show the top CBS News story not yet posted")
async def cbs(ctx):
    await reply_next(ctx, "cbs")


@command("nbc", help="nbc - show the top NBC News story not yet posted")
async def nbc(ctx):
    await reply_next(ctx, "nbc")


@command("fox", help="fox - show the top Fox News story not yet posted")
async def fox(ctx):
    await reply_next(ctx, "fox")
