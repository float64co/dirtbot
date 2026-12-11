"""
IRC protocol helpers: line parsing, case mapping and hostmask matching.
"""
import re
import time

CHANNEL_PREFIXES = "#&+!"

# RFC 1459 case mapping: []\~ are the upper-case forms of {}|^
_RFC1459 = str.maketrans("[]\\~", "{}|^")


class IRCError(Exception):
    """Raised for lines that can't be parsed."""


def irc_lower(text):
    """Lower-case a nick or channel name the way IRC servers compare them."""
    return text.lower().translate(_RFC1459)


def mask_match(mask, hostmask):
    """
    Match a nick!user@host string against a glob mask such as *!*@example.com.
    Only * and ? are wildcards: nicks can contain [ and ], so fnmatch won't do.
    """
    pattern = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c)
        for c in irc_lower(mask)
    )
    return re.fullmatch(pattern, irc_lower(hostmask)) is not None


class Line:
    """
    A parsed line from an IRC server.

        :nick!user@host PRIVMSG #chan :hello there

    gives prefix "nick!user@host", nick "nick", user "user", host "host",
    command "privmsg", params ["#chan", "hello there"], channel "#chan" and
    text "hello there".
    """

    def __init__(self, raw):
        self.raw = raw
        self.time = time.time()
        self.tags = {}
        self.prefix = ""
        self.nick = ""
        self.user = ""
        self.host = ""

        line = raw.strip("\r\n")
        if not line.strip():
            raise IRCError("Received an empty line.")

        if line.startswith("@"):
            tags, _, line = line[1:].partition(" ")
            for tag in tags.split(";"):
                key, _, value = tag.partition("=")
                self.tags[key] = value
            line = line.lstrip(" ")

        if line.startswith(":"):
            self.prefix, _, line = line[1:].partition(" ")
            nick, bang, rest = self.prefix.partition("!")
            if bang:
                self.nick = nick
                self.user, _, self.host = rest.partition("@")
            else:
                self.nick, _, self.host = self.prefix.partition("@")

        head, colon, trailing = line.partition(" :")
        self.params = head.split()
        if colon:
            self.params.append(trailing)
        if not self.params:
            raise IRCError("No command in line: %r" % raw)
        self.command = self.params.pop(0).lower()

        first = self.params[0] if self.params else ""
        self.channel = first if first[:1] in CHANNEL_PREFIXES else ""

    @property
    def target(self):
        """The first parameter: the channel or nick a PRIVMSG was sent to."""
        return self.params[0] if self.params else ""

    @property
    def text(self):
        """The last parameter, usually the message text."""
        return self.params[-1] if self.params else ""

    @property
    def action(self):
        """The text of a CTCP ACTION (/me), or None if this isn't one."""
        text = self.text
        if self.command == "privmsg" and text.startswith("\x01ACTION "):
            return text[8:].rstrip("\x01")
        return None

    def __str__(self):
        return self.raw

    def __repr__(self):
        return "<Line %r>" % self.raw
