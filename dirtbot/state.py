"""
Channel and user tracking.

Each Connection keeps:

    conn.channels   {lower-cased name: Channel} for channels the bot is in
    conn.users      {lower-cased nick: User} for everyone in those channels

kept up to date from JOIN, PART, KICK, QUIT, NICK, MODE, TOPIC, NAMES (353),
WHO (352), channel modes (324), topics (332/333) and ISUPPORT (005). Scripts
see the state as it is after the line they're handling, so in a QUIT handler
the user has already gone.
"""
import re
import time

from .irc import irc_lower

# Op-level prefix modes: owner, admin, op.
OP_MODES = frozenset("qao")


class User:
    def __init__(self, nick):
        self.nick = nick
        self.user = ""
        self.host = ""
        self.realname = ""
        self.account = ""
        self.away = False
        self.channels = set()       # lower-cased names of shared channels

    @property
    def hostmask(self):
        if self.user and self.host:
            return "%s!%s@%s" % (self.nick, self.user, self.host)
        return self.nick

    def __repr__(self):
        return "<User %s>" % self.hostmask


class Channel:
    def __init__(self, name):
        self.name = name
        self.topic = ""
        self.topic_by = ""
        self.topic_time = 0
        self.modes = {}         # mode letter -> its parameter, or True
        self.users = {}         # lower-cased nick -> User
        self.prefixes = {}      # lower-cased nick -> set of prefix modes, e.g. {"o"}
        self.joined_at = time.time()

    def __contains__(self, nick):
        return irc_lower(nick) in self.users

    def modes_of(self, nick):
        return self.prefixes.get(irc_lower(nick), set())

    def is_op(self, nick):
        """True for ops and above (+o, +a, +q)."""
        return bool(self.modes_of(nick) & OP_MODES)

    def is_halfop(self, nick):
        return "h" in self.modes_of(nick)

    def is_voiced(self, nick):
        return "v" in self.modes_of(nick)

    @property
    def nicks(self):
        return sorted((user.nick for user in self.users.values()), key=irc_lower)

    def __repr__(self):
        return "<Channel %s (%d users)>" % (self.name, len(self.users))


class Tracker:
    """Mixed into Connection: the _on_<command> handlers that keep state."""

    def _reset_tracking(self):
        self.channels = {}
        self.users = {}
        self.isupport = {}
        self.prefix_modes = "ov"        # from ISUPPORT PREFIX=(ov)@+
        self.prefix_symbols = "@+"
        self.chanmodes = ("beI", "k", "l", "")  # ISUPPORT CHANMODES=A,B,C,D

    # Lookups

    def get_channel(self, name):
        return self.channels.get(irc_lower(name)) if name else None

    def get_user(self, nick):
        return self.users.get(irc_lower(nick)) if nick else None

    def is_me(self, nick):
        return irc_lower(nick) == irc_lower(self.nick)

    # Bookkeeping

    def _track_prefix(self, line):
        """Every line from a user carries their current user@host."""
        user = self.get_user(line.nick)
        if user and line.user:
            user.user, user.host = line.user, line.host

    def _add_member(self, channel, nick, modes=(), user=None, host=None):
        key = irc_lower(nick)
        member = self.users.get(key)
        if member is None:
            member = self.users[key] = User(nick)
        if user:
            member.user, member.host = user, host or ""
        channel.users[key] = member
        channel.prefixes[key] = set(modes)
        member.channels.add(irc_lower(channel.name))
        return member

    def _remove_member(self, channel, nick):
        key = irc_lower(nick)
        member = channel.users.pop(key, None)
        channel.prefixes.pop(key, None)
        if member:
            member.channels.discard(irc_lower(channel.name))
            if not member.channels:
                self.users.pop(key, None)

    def _drop_channel(self, name):
        channel = self.channels.pop(irc_lower(name), None)
        if channel:
            for nick in list(channel.users):
                self._remove_member(channel, nick)
        return channel

    def _apply_modes(self, channel, modes, args):
        args = list(args)
        adding = True
        always, setting_and_unsetting, setting_only, _ = self.chanmodes
        for mode in modes:
            if mode in "+-":
                adding = mode == "+"
            elif mode in self.prefix_modes:
                nick = args.pop(0) if args else ""
                prefixes = channel.prefixes.get(irc_lower(nick))
                if prefixes is not None:
                    (prefixes.add if adding else prefixes.discard)(mode)
            elif mode in always:
                # List modes (bans, exceptions): not tracked, but use up an argument.
                if args:
                    args.pop(0)
            elif mode in setting_and_unsetting or (mode in setting_only and adding):
                arg = args.pop(0) if args else True
                if adding:
                    channel.modes[mode] = arg
                else:
                    channel.modes.pop(mode, None)
            elif adding:
                channel.modes[mode] = True
            else:
                channel.modes.pop(mode, None)

    # Handlers

    def _on_005(self, line):
        for token in line.params[1:-1]:
            key, _, value = token.partition("=")
            if key.startswith("-"):
                self.isupport.pop(key[1:], None)
                continue
            self.isupport[key] = value
            if key == "PREFIX":
                match = re.fullmatch(r"\((\w*)\)(\S*)", value)
                if match and len(match.group(1)) == len(match.group(2)):
                    self.prefix_modes, self.prefix_symbols = match.groups()
            elif key == "CHANMODES":
                parts = (value.split(",") + ["", "", "", ""])[:4]
                self.chanmodes = tuple(parts)

    def _on_join(self, line):
        if not line.params:
            return
        name = line.params[0]
        if self.is_me(line.nick):
            channel = self.channels[irc_lower(name)] = Channel(name)
            self.log.info("Joined %s.", name)
            self.send("MODE %s" % name)
            self.send("WHO %s" % name)
        else:
            channel = self.get_channel(name)
            if channel is None:
                return
        member = self._add_member(channel, line.nick, user=line.user, host=line.host)
        # extended-join: JOIN #chan account :realname
        if len(line.params) >= 3:
            member.account = "" if line.params[1] == "*" else line.params[1]
            member.realname = line.params[2]

    def _on_part(self, line):
        if not line.params:
            return
        if self.is_me(line.nick):
            self._drop_channel(line.params[0])
        else:
            channel = self.get_channel(line.params[0])
            if channel:
                self._remove_member(channel, line.nick)

    def _on_kick(self, line):
        if len(line.params) < 2:
            return
        name, victim = line.params[0], line.params[1]
        if self.is_me(victim):
            self._drop_channel(name)
        else:
            channel = self.get_channel(name)
            if channel:
                self._remove_member(channel, victim)

    def _on_quit(self, line):
        user = self.users.pop(irc_lower(line.nick), None)
        if user:
            for name in list(user.channels):
                channel = self.channels.get(name)
                if channel:
                    channel.users.pop(irc_lower(line.nick), None)
                    channel.prefixes.pop(irc_lower(line.nick), None)

    def _on_nick(self, line):
        old, new = irc_lower(line.nick), irc_lower(line.text)
        if self.is_me(line.nick):
            self.nick = line.text
        user = self.users.pop(old, None)
        if user is None:
            return
        user.nick = line.text
        self.users[new] = user
        for name in user.channels:
            channel = self.channels.get(name)
            if channel and old in channel.users:
                channel.users[new] = channel.users.pop(old)
                channel.prefixes[new] = channel.prefixes.pop(old, set())

    def _on_353(self, line):
        """NAMES reply: <me> <type> <channel> :[@+]nick[!user@host] ..."""
        if len(line.params) < 4:
            return
        channel = self.get_channel(line.params[2])
        if channel is None:
            return
        symbols = dict(zip(self.prefix_symbols, self.prefix_modes))
        for entry in line.text.split():
            modes = set()
            while entry and entry[0] in symbols:     # several with multi-prefix
                modes.add(symbols[entry[0]])
                entry = entry[1:]
            nick, _, userhost = entry.partition("!")
            user, _, host = userhost.partition("@")
            if nick:
                self._add_member(channel, nick, modes, user or None, host or None)

    def _on_352(self, line):
        """WHO reply: <me> <channel> <user> <host> <server> <nick> <flags> :<hops> <realname>"""
        if len(line.params) < 8:
            return
        member = self.get_user(line.params[5])
        if member is None:
            return
        member.user, member.host = line.params[2], line.params[3]
        member.away = line.params[6].startswith("G")
        member.realname = line.text.partition(" ")[2]

    def _on_324(self, line):
        """Channel modes: <me> <channel> <modes> [args...]"""
        channel = self.get_channel(line.params[1]) if len(line.params) > 2 else None
        if channel:
            channel.modes.clear()
            self._apply_modes(channel, line.params[2], line.params[3:])

    def _on_mode(self, line):
        channel = self.get_channel(line.channel)
        if channel and len(line.params) > 1:
            self._apply_modes(channel, line.params[1], line.params[2:])

    def _on_332(self, line):
        channel = self.get_channel(line.params[1]) if len(line.params) > 2 else None
        if channel:
            channel.topic = line.text

    def _on_333(self, line):
        channel = self.get_channel(line.params[1]) if len(line.params) > 3 else None
        if channel:
            channel.topic_by = line.params[2]
            try:
                channel.topic_time = int(line.params[3])
            except ValueError:
                pass

    def _on_topic(self, line):
        channel = self.get_channel(line.channel)
        if channel:
            channel.topic = line.text
            channel.topic_by = line.prefix
            channel.topic_time = int(line.time)

    def _on_away(self, line):
        """away-notify"""
        user = self.get_user(line.nick)
        if user:
            user.away = bool(line.params)

    def _on_account(self, line):
        """account-notify"""
        user = self.get_user(line.nick)
        if user and line.params:
            user.account = "" if line.params[0] == "*" else line.params[0]

    def _on_chghost(self, line):
        user = self.get_user(line.nick)
        if user and len(line.params) >= 2:
            user.user, user.host = line.params[0], line.params[1]
