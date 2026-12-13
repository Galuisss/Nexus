"""Message attribution and throughput, stored independently of indexed history."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict

from .database import Database
from .store import Store

CACHE_LIMIT = 16384
ANNOTATABLE_TYPES = {None, "userMessage", "agentMessage"}


class MessageRecords:
    def __init__(self, database: Database, store: Store):
        self.database = database
        self.db = database.connection
        self.lock = database.lock
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[str, dict] = OrderedDict()
        with self.lock, self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS message_records (
                key TEXT PRIMARY KEY, origin TEXT, tokens INTEGER, duration_ms INTEGER
            )""")
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(message_records)")}
            if "timing_invalid" not in columns:
                self.db.execute(
                    "ALTER TABLE message_records ADD COLUMN timing_invalid INTEGER NOT NULL DEFAULT 0"
                )
            self.db.executemany(
                "INSERT OR IGNORE INTO message_records(key, origin) VALUES (?, ?)",
                [
                    (key, json.dumps(value, ensure_ascii=False))
                    for key, value in store.data.get("origins", {}).items()
                ],
            )
            self.db.executemany(
                """INSERT INTO message_records(key, tokens, duration_ms) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET tokens=excluded.tokens, duration_ms=excluded.duration_ms""",
                [
                    (key, value["tokens"], value["durationMs"])
                    for key, value in store.data.get("throughput", {}).items()
                ],
            )
        if "origins" in store.data or "throughput" in store.data:
            store.data.pop("origins", None)
            store.data.pop("throughput", None)
            store.save()

    @staticmethod
    def _from_row(row) -> dict:
        return {
            "origin": json.loads(row["origin"]) if row and row["origin"] else None,
            "nexusTps": {"tokens": row["tokens"], "durationMs": row["duration_ms"]}
            if row and row["tokens"] is not None and not row["timing_invalid"]
            else None,
        }

    def _cache_get(self, key: str) -> dict | None:
        with self._cache_lock:
            value = self._cache.get(key)
            if value is not None:
                self._cache.move_to_end(key)
            return value

    def _cache_put(self, key: str, value: dict) -> None:
        with self._cache_lock:
            self._cache[key] = value
            self._cache.move_to_end(key)
            if len(self._cache) > CACHE_LIMIT:
                self._cache.popitem(last=False)

    def _cache_drop(self, *keys: str) -> None:
        with self._cache_lock:
            for key in keys:
                self._cache.pop(key, None)

    def read_cached(self, machine_id: str, thread_id: str, item_id: str) -> dict | None:
        return self._cache_get(f"{machine_id}:{thread_id}:{item_id}")

    def read(self, machine_id: str, thread_id: str, item_id: str) -> dict:
        key = f"{machine_id}:{thread_id}:{item_id}"
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        with self.database.reader() as conn:
            row = conn.execute("SELECT * FROM message_records WHERE key=?", (key,)).fetchone()
        value = self._from_row(row)
        self._cache_put(key, value)
        return value

    def record_origin(
        self,
        machine_id: str,
        thread_id: str,
        item_id: str,
        actor: str,
        actor_name: str | None,
        delivery: dict | None = None,
    ) -> None:
        origin = {"actor": actor, "actorName": actor_name}
        if delivery is not None:
            origin["delivery"] = delivery
        key = f"{machine_id}:{thread_id}:{item_id}"
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO message_records(key, origin) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET origin=excluded.origin""",
                (key, json.dumps(origin, ensure_ascii=False)),
            )
        self._cache_drop(key)

    def record_throughput(
        self, machine_id: str, thread_id: str, item_id: str, tokens: int, duration_ms: int
    ) -> dict | None:
        key = f"{machine_id}:{thread_id}:{item_id}"
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO message_records(key, tokens, duration_ms) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET tokens=excluded.tokens, duration_ms=excluded.duration_ms
                WHERE message_records.timing_invalid=0""",
                (key, tokens, duration_ms),
            )
            row = self.db.execute("SELECT * FROM message_records WHERE key=?", (key,)).fetchone()
        value = self._from_row(row)
        self._cache_put(key, value)
        return value["nexusTps"]

    def read_turn_cached(self, machine_id: str, thread_id: str, turn_id: str) -> dict | None:
        record = self._cache_get(f"{machine_id}:{thread_id}:turn:{turn_id}")
        return record["nexusTps"] if record else None

    def add_turn_throughput(
        self, machine_id: str, thread_id: str, turn_id: str, tokens: int, duration_ms: int
    ) -> dict | None:
        key = f"{machine_id}:{thread_id}:turn:{turn_id}"
        with self.lock, self.db:
            self.db.execute(
                """INSERT INTO message_records(key, tokens, duration_ms) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    tokens=COALESCE(message_records.tokens, 0) + excluded.tokens,
                    duration_ms=COALESCE(message_records.duration_ms, 0) + excluded.duration_ms
                WHERE message_records.timing_invalid=0""",
                (key, tokens, duration_ms),
            )
            row = self.db.execute("SELECT * FROM message_records WHERE key=?", (key,)).fetchone()
        value = self._from_row(row)
        self._cache_put(key, value)
        return value["nexusTps"]

    def invalidate_throughput(self, keys: list[str]) -> None:
        """Keep the original observations while excluding invalid transport timing."""
        with self.lock, self.db:
            self.db.executemany(
                "UPDATE message_records SET timing_invalid=1 WHERE key=?", [(key,) for key in keys]
            )
        self._cache_drop(*keys)

    def annotate(self, machine_id: str, thread_id: str, turns: list[dict]) -> None:
        prefix = f"{machine_id}:{thread_id}:"
        needed_keys: set[str] = set()
        resolved: dict[str, dict] = {}
        for turn in turns:
            if turn_id := turn.get("id"):
                turn_key = f"{prefix}turn:{turn_id}"
                if turn_key not in resolved:
                    cached = self._cache_get(turn_key)
                    if cached is not None:
                        resolved[turn_key] = cached
                    else:
                        needed_keys.add(turn_key)
            for item in turn.get("items", []):
                if item.get("type") not in ANNOTATABLE_TYPES:
                    continue
                item_key = prefix + item.get("id", "")
                if item_key not in resolved:
                    cached = self._cache_get(item_key)
                    if cached is not None:
                        resolved[item_key] = cached
                    else:
                        needed_keys.add(item_key)
                if client_id := item.get("clientId"):
                    client_key = prefix + client_id
                    if client_key not in resolved:
                        cached = self._cache_get(client_key)
                        if cached is not None:
                            resolved[client_key] = cached
                        else:
                            needed_keys.add(client_key)
        if needed_keys:
            missing = list(needed_keys)
            found: dict[str, dict] = {}
            with self.database.reader() as conn:
                for start in range(0, len(missing), 500):
                    chunk = missing[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT * FROM message_records WHERE key IN ({placeholders})", chunk
                    ):
                        found[row["key"]] = self._from_row(row)
            empty = {"origin": None, "nexusTps": None}
            for key in missing:
                value = found.get(key, empty)
                resolved[key] = value
                self._cache_put(key, value)
        for turn in turns:
            if turn_id := turn.get("id"):
                turn_record = resolved.get(f"{prefix}turn:{turn_id}")
                if turn_record and turn_record["nexusTps"]:
                    turn["nexusTps"] = turn_record["nexusTps"]
            for item in turn.get("items", []):
                if item.get("type") not in ANNOTATABLE_TYPES:
                    continue
                record = resolved[prefix + item.get("id", "")]
                origin = (
                    resolved[prefix + item["clientId"]]["origin"]
                    if item.get("clientId")
                    else record["origin"]
                )
                if origin:
                    item["origin"] = origin
                if record["nexusTps"]:
                    item["nexusTps"] = record["nexusTps"]
                elif item.get("type") == "agentMessage":
                    item["nexusTps"] = None
