"""Durable tick journal: sequence numbers and the retransmission window.

Every tick is committed here before it is sent on the multicast feed, so a
datagram lost on the wire (or never sent because the process died) is still
recoverable: receivers detect the sequence gap and fetch the exact tick back
through the retransmission endpoint.
"""
import json
import sqlite3
import uuid
from pathlib import Path


class Journal:
    def __init__(self, path, symbols, source="market-data-python"):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending'").fetchone():
            self.db.close()
            raise ValueError("Producer state was written by the Kafka-era outbox; use a fresh PRODUCER_STATE_DIR")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS symbols (symbol TEXT PRIMARY KEY, sequence INTEGER NOT NULL, price REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS ticks (symbol TEXT NOT NULL, sequence INTEGER NOT NULL, payload TEXT NOT NULL,
                                              PRIMARY KEY (symbol, sequence)) WITHOUT ROWID;
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('stream_id', ?)", (uuid.uuid4().hex,))
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('source', ?)", (source,))
            for symbol in symbols:
                self.db.execute("INSERT OR IGNORE INTO symbols VALUES (?, 0, 100)", (symbol,))
        self.stream_id = self.db.execute("SELECT value FROM metadata WHERE key='stream_id'").fetchone()[0]
        if self.db.execute("SELECT value FROM metadata WHERE key='source'").fetchone()[0] != source:
            raise ValueError("Producer source changed; restore its configuration or use a separate state directory")
        self.source = source

    def append(self, symbol, timestamp, movement):
        """Assign the next sequence and commit the tick before it is sent."""
        sequence, price = self.db.execute("SELECT sequence,price FROM symbols WHERE symbol=?", (symbol,)).fetchone()
        tick = {"schema_version": 1, "stream_id": self.stream_id,
                "event_id": f"{self.stream_id}:{symbol}:{sequence + 1}",
                "sequence": sequence + 1, "symbol": symbol,
                "price": round(max(1, price + movement), 4),
                "source": self.source, "timestamp": timestamp}
        with self.db:
            self.db.execute("INSERT INTO ticks VALUES (?, ?, ?)",
                            (symbol, tick["sequence"], json.dumps(tick, allow_nan=False)))
            self.db.execute("UPDATE symbols SET sequence=?,price=? WHERE symbol=?",
                            (tick["sequence"], tick["price"], symbol))
        return tick

    def prune(self, retain):
        """Keep the newest `retain` ticks per symbol for retransmission."""
        with self.db:
            for symbol, head in self.db.execute("SELECT symbol, sequence FROM symbols").fetchall():
                self.db.execute("DELETE FROM ticks WHERE symbol=? AND sequence<=?", (symbol, head - retain))

    def close(self):
        self.db.close()


class JournalReader:
    """Read-only view for the retransmission endpoint (WAL allows concurrent readers)."""

    def __init__(self, path):
        if not Path(path).exists():
            raise FileNotFoundError(path)
        self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)

    def stream_id(self):
        return self.db.execute("SELECT value FROM metadata WHERE key='stream_id'").fetchone()[0]

    def head(self):
        return dict(self.db.execute("SELECT symbol, sequence FROM symbols ORDER BY symbol"))

    def range(self, symbol, first, last):
        rows = self.db.execute("SELECT payload FROM ticks WHERE symbol=? AND sequence BETWEEN ? AND ? ORDER BY sequence",
                               (symbol, first, last))
        return [json.loads(payload) for (payload,) in rows]

    def close(self):
        self.db.close()
