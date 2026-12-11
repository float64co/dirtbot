"""
Persistent storage for scripts: a small SQLite key/value store.

Each script gets its own namespace, so two scripts can use the same keys.
Values are stored as JSON. Scripts that need real tables can use
bot.storage.db, the underlying sqlite3 connection, directly.
"""
import json
import sqlite3


class Storage:
    def __init__(self, path):
        self.path = path
        # isolation_level=None: autocommit, so every set() is saved at once.
        self.db = sqlite3.connect(path, isolation_level=None)
        # Scripts write on every channel message: WAL with synchronous=NORMAL
        # avoids an fsync per write, which would stall the event loop.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS kv ("
            " ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,"
            " PRIMARY KEY (ns, key))"
        )

    def namespace(self, ns):
        return Namespace(self, ns)

    def close(self):
        self.db.close()


class Namespace:
    """A dict-like view of one script's keys."""

    def __init__(self, storage, ns):
        self.storage = storage
        self.ns = ns

    def get(self, key, default=None):
        row = self.storage.db.execute(
            "SELECT value FROM kv WHERE ns = ? AND key = ?", (self.ns, key)
        ).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.storage.db.execute(
            "INSERT OR REPLACE INTO kv (ns, key, value) VALUES (?, ?, ?)",
            (self.ns, key, json.dumps(value)),
        )

    def delete(self, key):
        self.storage.db.execute(
            "DELETE FROM kv WHERE ns = ? AND key = ?", (self.ns, key)
        )

    def items(self, prefix=""):
        """All (key, value) pairs, optionally only keys starting with prefix."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.storage.db.execute(
            "SELECT key, value FROM kv WHERE ns = ? AND key LIKE ? ESCAPE '\\'",
            (self.ns, escaped + "%"),
        )
        return [(key, json.loads(value)) for key, value in rows]

    def __contains__(self, key):
        return self.storage.db.execute(
            "SELECT 1 FROM kv WHERE ns = ? AND key = ?", (self.ns, key)
        ).fetchone() is not None
