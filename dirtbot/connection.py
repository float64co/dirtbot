"""
A single IRC server connection: TLS, registration, PING, reconnects, flood
protection and rejoining after kicks. Channel and user state is in state.py.
"""
import asyncio
import collections
import logging
import ssl

from .irc import IRCError, Line, irc_lower
from .state import Tracker

READ_TIMEOUT = 180      # seconds of silence before we PING the server
REJOIN_MAX = 300        # longest wait before rejoining after repeated kicks
KICK_MEMORY = 600       # a kick this long after the last one resets the backoff
RECONNECT_MIN = 5
RECONNECT_MAX = 300
# Room left in a 512-byte line for ":nick!user@host PRIVMSG target :" and CRLF.
# We don't know how long the server's idea of our hostmask is, so be generous.
PREFIX_ALLOWANCE = 100


def split_message(text, limit):
    """Split text into chunks of at most limit UTF-8 bytes, preferring spaces."""
    for line in text.splitlines():
        data = line.encode("utf-8")
        while data:
            cut = len(data)
            if cut > limit:
                cut = limit
                while cut > 0 and (data[cut] & 0xC0) == 0x80:   # mid-character
                    cut -= 1
                space = data.rfind(b" ", 0, cut)
                if space > limit // 2:
                    cut = space
            yield data[:cut].decode("utf-8")
            data = data[cut:].lstrip(b" ")


class Connection(Tracker):
    def __init__(self, bot, server, name):
        self.bot = bot
        self.name = name
        self.host = server["host"]
        self.use_ssl = bool(server.get("ssl", False))
        self.ssl_verify = bool(server.get("ssl_verify", True))
        self.port = int(server.get("port", 6697 if self.use_ssl else 6667))
        self.password = server.get("password")
        self.wanted_nick = server.get("nick", bot.config["nick"])
        self.nick = self.wanted_nick
        self.realname = server.get("realname", bot.config["realname"])
        self.autojoin = list(server.get("channels", []))
        self._reset_tracking()      # self.channels, self.users: see state.py
        self.registered = False
        self.reader = None
        self.writer = None
        self.task = None
        self.log = logging.getLogger("dirtbot.irc.%s" % name)
        self._closing = False
        # Flood protection: at most flood_lines lines in any flood_seconds.
        self.flood_lines = int(server.get("flood_lines", bot.config.get("flood_lines", 3)))
        self.flood_seconds = float(server.get("flood_seconds", bot.config.get("flood_seconds", 2.5)))
        self._queue = collections.deque()   # (bytes, text to log) waiting to go out
        self._sent = collections.deque(maxlen=max(self.flood_lines, 1))  # recent send times
        self._wakeup = None
        self._sender = None
        # Rejoining after kicks, waiting longer each time we're kicked again.
        self.rejoin_on_kick = bool(server.get("rejoin_on_kick", bot.config.get("rejoin_on_kick", True)))
        self.rejoin_delay = float(server.get("rejoin_delay", bot.config.get("rejoin_delay", 5)))
        self._keys = {}             # lower-cased channel -> key we joined with
        self._kicks = {}            # lower-cased channel -> (count, last kick time)
        self._rejoins = set()

    @property
    def connected(self):
        return self.writer is not None and not self.writer.is_closing()

    async def run(self):
        """Connect, and reconnect with a growing delay until quit() is called."""
        delay = RECONNECT_MIN
        while not self._closing:
            try:
                await self._connect()
                await self._read_loop()
            except asyncio.CancelledError:
                raise
            except (OSError, ConnectionError, asyncio.TimeoutError) as e:
                if not self._closing:
                    self.log.warning("Connection to %s:%d failed: %s",
                                     self.host, self.port, e)
            finally:
                if self.registered:
                    delay = RECONNECT_MIN
                await self._close_transport()
            if self._closing:
                break
            self.log.info("Reconnecting in %d seconds.", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    async def _connect(self):
        context = None
        if self.use_ssl:
            context = ssl.create_default_context()
            if not self.ssl_verify:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
        self.log.info("Connecting to %s:%d%s.", self.host, self.port,
                      " (TLS)" if context else "")
        # open_connection resolves with getaddrinfo, so IPv6 works too.
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(
                self.host, self.port, ssl=context,
                server_hostname=self.host if context else None,
            ),
            timeout=30,
        )
        self._queue.clear()
        self._sent.clear()
        self._wakeup = asyncio.Event()
        self._sender = asyncio.create_task(self._send_loop(), name="send-%s" % self.name)
        self.nick = self.wanted_nick
        if self.password:
            self.send("PASS %s" % self.password)
        self.send("NICK %s" % self.nick)
        self.send("USER %s 0 * :%s" % (self.nick, self.realname))

    async def _read_loop(self):
        waiting_for_pong = False
        while True:
            try:
                raw = await asyncio.wait_for(self.reader.readline(), READ_TIMEOUT)
            except asyncio.TimeoutError:
                if waiting_for_pong:
                    raise ConnectionError("ping timeout")
                self.send("PING :%s" % self.host, priority=True)
                waiting_for_pong = True
                continue
            except ValueError:
                # Line longer than the stream limit; readline() discards it.
                self.log.warning("Discarded an overlong line from the server.")
                continue
            waiting_for_pong = False
            if not raw:
                raise ConnectionError("server closed the connection")
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                self.handle(text)

    def handle(self, text):
        try:
            line = Line(text)
        except IRCError as e:
            self.log.warning("%s", e)
            return
        self.log.debug("<< %s", text)
        # Keep our own state up to date before scripts see the line.
        self._track_prefix(line)
        handler = getattr(self, "_on_%s" % line.command, None)
        if handler:
            handler(line)
        self.bot.scripts.dispatch(self, line)

    async def _close_transport(self):
        self.registered = False
        self._reset_tracking()
        for task in self._rejoins:
            task.cancel()
        if self._sender:
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
            self._sender = None
        if self._queue:
            self.log.info("Dropped %d unsent lines.", len(self._queue))
            self._queue.clear()
        writer, self.writer, self.reader = self.writer, None, None
        if writer is None:
            return
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 5)
        except (OSError, asyncio.TimeoutError, ssl.SSLError):
            pass

    # Sending

    def send(self, raw, priority=False):
        """
        Queue one raw line. CR and LF are removed so a line can't smuggle in
        a second command. Lines go out no faster than flood protection
        allows; priority lines (PING/PONG) go to the front of the queue.
        """
        if not self.connected or self._wakeup is None:
            self.log.debug("Not connected, dropping: %s", raw)
            return
        raw = raw.replace("\r", " ").replace("\n", " ")
        data = raw.encode("utf-8")[:510] + b"\r\n"
        if raw.upper().startswith("PASS "):
            raw = "PASS ********"
        if priority:
            self._queue.appendleft((data, raw))
        else:
            self._queue.append((data, raw))
        self._wakeup.set()

    async def _send_loop(self):
        loop = asyncio.get_running_loop()
        while True:
            while not self._queue:
                self._wakeup.clear()
                await self._wakeup.wait()
            if self.flood_lines > 0 and len(self._sent) == self.flood_lines:
                wait = self._sent[0] + self.flood_seconds - loop.time()
                if wait > 0:
                    # Sleep, then look again: a priority line may have arrived.
                    await asyncio.sleep(wait)
                    continue
            data, raw = self._queue.popleft()
            if not self.connected:
                return
            self.writer.write(data)
            self._sent.append(loop.time())
            self.log.debug(">> %s", raw)

    def msg(self, target, text):
        limit = 510 - PREFIX_ALLOWANCE - len(target.encode("utf-8"))
        for chunk in split_message(str(text), limit):
            self.send("PRIVMSG %s :%s" % (target, chunk))

    def notice(self, target, text):
        limit = 510 - PREFIX_ALLOWANCE - len(target.encode("utf-8"))
        for chunk in split_message(str(text), limit):
            self.send("NOTICE %s :%s" % (target, chunk))

    def join(self, channel, key=None):
        if key:
            self._keys[irc_lower(channel)] = key
        self.send("JOIN %s %s" % (channel, key) if key else "JOIN %s" % channel)

    def part(self, channel, reason=""):
        self.send("PART %s :%s" % (channel, reason))

    async def quit(self, message="Leaving"):
        """Say goodbye and stop reconnecting."""
        self._closing = True
        task = self.task
        if self.connected:
            # Skip the queue: we're leaving, and pending lines are dropped.
            if self._queue:
                self.log.info("Dropped %d unsent lines.", len(self._queue))
                self._queue.clear()
            self.writer.write(("QUIT :%s" % message).replace("\r", " ").replace("\n", " ")
                              .encode("utf-8")[:510] + b"\r\n")
            self.log.debug(">> QUIT :%s", message)
            try:
                await asyncio.wait_for(self.writer.drain(), 5)
                # The read loop ends when the server closes its side.
                if task and not task.done():
                    await asyncio.wait_for(asyncio.shield(task), 5)
            except (OSError, asyncio.TimeoutError, ssl.SSLError):
                pass
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_transport()

    # Core protocol handling

    def _on_ping(self, line):
        self.send("PONG :%s" % line.text, priority=True)

    def _on_001(self, line):
        self.registered = True
        if line.params:
            self.nick = line.params[0]
        self.log.info("Registered with %s as %s.", self.host, self.nick)
        for entry in self.autojoin:
            channel, _, key = entry.partition(" ")
            self.join(channel, key.strip() or None)

    def _on_433(self, line):
        """Nick in use: before registration, try another one."""
        if not self.registered:
            self.nick += "_"
            self.send("NICK %s" % self.nick)

    def _on_kick(self, line):
        super()._on_kick(line)
        if len(line.params) > 1 and self.is_me(line.params[1]):
            self.log.warning("Kicked from %s by %s: %s",
                             line.params[0], line.nick, line.text)
            if self.rejoin_on_kick:
                self._schedule_rejoin(line.params[0])

    def _schedule_rejoin(self, channel):
        """Rejoin after rejoin_delay, doubling the wait for each kick in a row."""
        key = irc_lower(channel)
        now = asyncio.get_running_loop().time()
        count, last = self._kicks.get(key, (0, 0))
        count = 1 if now - last > KICK_MEMORY else count + 1
        self._kicks[key] = (count, now)
        delay = min(self.rejoin_delay * 2 ** (count - 1), REJOIN_MAX)
        self.log.info("Rejoining %s in %g seconds.", channel, delay)

        async def rejoin():
            await asyncio.sleep(delay)
            if self.registered and key not in self.channels:
                self.join(channel, self._keys.get(key))

        task = asyncio.create_task(rejoin())
        self._rejoins.add(task)
        task.add_done_callback(self._rejoins.discard)

    def _on_error(self, line):
        self.log.error("Server error: %s", line.text)
