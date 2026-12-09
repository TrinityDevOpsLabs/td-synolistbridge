# Copyright 2026 Trinity DevOps LLC
# SPDX-License-Identifier: Apache-2.0
import fcntl
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def exclusive_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "bridge.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another bridge process holds the data lock") from None
        yield


class State:
    def __init__(self, directory, route):
        self.db = sqlite3.connect(Path(directory) / "transfers.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS category_cache (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                refreshed REAL NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfers (
                id TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending','sending','review','delivered','done')),
                destination_id TEXT,
                updated TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        encoded = json.dumps(route, sort_keys=True)
        existing = self.db.execute("SELECT value FROM metadata WHERE key='route'").fetchone()
        if existing and existing[0] != encoded:
            self.db.close()
            raise ValueError("Data directory belongs to another account/list route; use a new directory")
        with self.db:
            if "attempts" not in {column["name"] for column in self.db.execute("PRAGMA table_info(transfers)")}:
                self.db.execute("ALTER TABLE transfers ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('route', ?)", (encoded,))
            # A previous process may have died after the remote write succeeded.
            self.db.execute("""
                UPDATE transfers
                SET status=CASE WHEN attempts=1 AND destination_id IS NOT NULL THEN 'pending' ELSE 'review' END
                WHERE status='sending'
            """)

    def load_categories(self):
        row = self.db.execute("SELECT refreshed, payload FROM category_cache WHERE id=1").fetchone()
        return (row["refreshed"], json.loads(row["payload"])) if row else None

    def save_categories(self, refreshed, payload):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO category_cache VALUES (1, ?, ?)",
                            (refreshed, json.dumps(payload)))

    def get(self, item_id):
        return self.db.execute("SELECT * FROM transfers WHERE id=?", (item_id,)).fetchone()

    def enqueue(self, item_id, text):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO transfers (id,text,status) VALUES (?,?,'pending')",
                            (item_id, text))

    def prepare(self, item_id, text, destination_id=None):
        with self.db:
            self.db.execute("""
                UPDATE transfers SET text=?, status='sending', destination_id=?,
                                     attempts=attempts+1, updated=CURRENT_TIMESTAMP
                WHERE id=?
            """, (text, destination_id, item_id))

    def set(self, item_id, status, destination_id=None):
        with self.db:
            self.db.execute("UPDATE transfers SET status=?, destination_id=COALESCE(?,destination_id),"
                            " updated=CURRENT_TIMESTAMP WHERE id=?", (status, destination_id, item_id))

    def rows(self):
        return self.db.execute("SELECT * FROM transfers ORDER BY updated,id").fetchall()

    def resolve(self, item_id, decision):
        if decision not in ("delivered", "retry", "skip"):
            raise ValueError("Invalid resolution")
        row = self.get(item_id)
        if row is None or row["status"] != "review":
            raise ValueError("Only a transfer in review can be resolved")
        if decision == "retry":
            with self.db:
                self.db.execute("""
                    UPDATE transfers SET status='pending', attempts=0, destination_id=NULL,
                                         updated=CURRENT_TIMESTAMP WHERE id=?
                """, (item_id,))
        else:
            self.set(item_id, {"delivered": "delivered", "skip": "done"}[decision])

    def close(self):
        self.db.close()
