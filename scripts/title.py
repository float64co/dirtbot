"""
Post the <title> of links said in channel.

Only http(s) links to public hosts are fetched (loopback, private and
link-local addresses are refused, including via redirects). Private messages
are ignored. Each link is announced at most once per channel per cooldown.

script_config.title:
    "channels": ["#chan", ...]   only act here (default: every channel)
    "max_links": 2               titles to post per message
    "cooldown": 300              seconds before the same link is announced again
    "ignore": ["host", ...]      hostnames (and subdomains) to skip
"""
import asyncio
import html
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

from dirtbot import irc_lower, on

URL_RE = re.compile(r"https?://[^\s<>\"\x01\x02\x03\x0f]+", re.I)
TITLE_RE = re.compile(rb"<title[^>]*>(.*?)</title", re.I | re.S)
MAX_BYTES = 512 * 1024
MAX_TITLE = 200
USER_AGENT = "Mozilla/5.0 (compatible; dirtbot)"

_recent = {}    # (channel, url) -> time announced


def check_public(url):
    """Raise ValueError unless url is http(s) and resolves only to public IPs."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("bad url")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError("non-public address")


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url):
    check_public(url)
    opener = urllib.request.build_opener(SafeRedirect)
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"})
    with opener.open(request, timeout=10) as response:
        ctype = response.headers.get_content_type()
        if ctype not in ("text/html", "application/xhtml+xml"):
            return None
        charset = response.headers.get_content_charset() or "utf-8"
        data = response.read(MAX_BYTES)
    match = TITLE_RE.search(data)
    if not match:
        return None
    try:
        text = match.group(1).decode(charset, "replace")
    except LookupError:
        text = match.group(1).decode("utf-8", "replace")
    text = " ".join(html.unescape(text).split())
    if len(text) > MAX_TITLE:
        text = text[:MAX_TITLE - 1] + "…"
    return text or None


def ignored(ctx, url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h)
               for h in map(str.lower, ctx.config.get("ignore", [])))


@on("privmsg")
async def links(ctx):
    line = ctx.line
    if not line.channel or not line.nick or line.action is not None:
        return
    wanted = {irc_lower(c) for c in ctx.config.get("channels", [])}
    if wanted and irc_lower(line.channel) not in wanted:
        return
    if line.text.startswith("!"):
        return

    now = time.time()
    cooldown = ctx.config.get("cooldown", 300)
    for key in [k for k, t in _recent.items() if now - t > cooldown]:
        del _recent[key]

    seen = set()
    for url in URL_RE.findall(line.text):
        url = url.rstrip(".,;:!?)]}'\"")
        key = (irc_lower(line.channel), url)
        if url in seen or key in _recent or ignored(ctx, url):
            continue
        seen.add(url)
        if len(seen) > ctx.config.get("max_links", 2):
            break
        try:
            title = await asyncio.to_thread(_download, url)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            ctx.log.info("No title for %s: %s", url, exc)
            continue
        if title:
            _recent[key] = time.time()
            ctx.reply("[ %s ]" % title)
