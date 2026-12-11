"""
The bot: owns the server connections, scripts and storage, and handles
signals.
"""
import asyncio
import logging
import signal

from .connection import Connection
from .scripts import ScriptManager, is_admin
from .storage import Storage

log = logging.getLogger("dirtbot")


class DirtBot:
    def __init__(self, config):
        self.config = config
        self.storage = Storage(config["database"])
        self.scripts = ScriptManager(self)
        self.connections = {}       # name -> Connection
        self._stop = None

    async def run(self):
        """Run until SIGTERM or SIGINT, then disconnect cleanly."""
        loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stop, sig.name)
        loop.add_signal_handler(signal.SIGHUP, self.scripts.reload_all)

        self.scripts.start()
        for server in self.config["servers"]:
            self.connect(server)

        await self._stop.wait()
        await self.shutdown()

    def connect(self, server):
        if "host" not in server:
            log.error("Server entry without a host: %r", server)
            return None
        name = server.get("name") or server["host"]
        base, n = name, 2
        while name in self.connections:
            name, n = "%s-%d" % (base, n), n + 1
        conn = Connection(self, server, name)
        self.connections[name] = conn
        conn.task = asyncio.create_task(conn.run(), name="irc-%s" % name)
        return conn

    def stop(self, reason="stop requested"):
        log.info("Received %s, shutting down.", reason)
        self._stop.set()

    async def shutdown(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.remove_signal_handler(sig)
        message = self.config.get("quit_message", "Leaving")
        await asyncio.gather(
            *(conn.quit(message) for conn in self.connections.values()),
            return_exceptions=True,
        )
        self.scripts.stop()
        self.storage.close()
        log.info("Stopped.")

    def is_admin(self, hostmask):
        return is_admin(self.config, hostmask)
