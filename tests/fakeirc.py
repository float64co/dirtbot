"""A tiny IRC server for tests: records what the bot sends and lets the test talk back."""
import asyncio


class FakeIRCServer:
    def __init__(self, ssl=None):
        self.ssl = ssl
        self.received = asyncio.Queue()
        self.writer = None
        self.connected = asyncio.Event()
        self.server = None
        self.port = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0, ssl=self.ssl)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def _client(self, reader, writer):
        self.writer = writer
        self.connected.set()
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                assert line.endswith(b"\r\n"), line
                text = line.decode().rstrip("\r\n")
                await self.received.put(text)
                if text.startswith("QUIT"):
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    def send(self, line):
        self.writer.write(line.encode() + b"\r\n")

    def send_raw(self, data):
        self.writer.write(data)

    async def expect(self, predicate, timeout=5):
        """Wait for a line from the bot matching predicate (a str prefix or a
        function); return it. Lines that don't match are skipped."""
        if isinstance(predicate, str):
            prefix = predicate
            predicate = lambda line: line.startswith(prefix)
        async def wait():
            while True:
                line = await self.received.get()
                if predicate(line):
                    return line
        return await asyncio.wait_for(wait(), timeout)

    async def welcome(self, nick="dirtbot"):
        """Finish registration: wait for NICK/USER, send 001, wait for JOINs."""
        await self.connected.wait()
        await self.expect("NICK")
        await self.expect("USER")
        self.send(":irc.test 001 %s :Welcome" % nick)

    async def close(self):
        if self.writer:
            self.writer.close()
        self.server.close()
        await self.server.wait_closed()
