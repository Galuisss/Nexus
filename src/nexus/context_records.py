"""Persist native response attribution, including observations of tool definitions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import OrderedDict

logger = logging.getLogger(__name__)
BLOB_ITEM_TYPES = {"additional_tools", "tool_search_output"}
BLOB_MARKER = "__nexus_tools_blob__"
SEEN_LIMIT = 65536
BATCH_DELAY = 0.05
BATCH_SIZE = 256


def tool_key(item):
    return json.dumps(
        item.get("tools", []), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _encode_item(item: dict) -> tuple[str, tuple[str, str] | None]:
    if item.get("type") in BLOB_ITEM_TYPES and "tools" in item:
        tools_json = json.dumps(item["tools"], ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(tools_json.encode("utf-8")).hexdigest()[:32]
        compact = {k: v for k, v in item.items() if k != "tools"}
        compact[BLOB_MARKER] = digest
        return json.dumps(compact, ensure_ascii=False, separators=(",", ":")), (digest, tools_json)
    return json.dumps(item, ensure_ascii=False, separators=(",", ":")), None


def _decode_item(raw: str, blob_lookup) -> dict:
    item = json.loads(raw)
    digest = item.pop(BLOB_MARKER, None)
    if digest is not None:
        body = blob_lookup(digest)
        item["tools"] = json.loads(body) if body is not None else []
    return item


class ContextRecords:
    def __init__(self, database):
        self.database = database
        self.db, self.lock = database.connection, database.lock
        self._seen: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._known_blobs: set[str] = set()
        self._pending_items: list[tuple[str, dict]] = []
        self._pending_responses: list[tuple[str, str, dict]] = []
        self._flush_task: asyncio.Task | None = None
        self._flush_event: asyncio.Event | None = None
        with self.lock, self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS context_items (
                    machine TEXT, id TEXT, item TEXT NOT NULL, PRIMARY KEY(machine, id)
                );
                CREATE TABLE IF NOT EXISTS context_blobs (
                    hash TEXT PRIMARY KEY, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS context_responses (
                    machine TEXT, thread TEXT, id TEXT, model TEXT, attribution TEXT NOT NULL,
                    PRIMARY KEY(machine, id)
                );
                CREATE INDEX IF NOT EXISTS context_responses_thread ON context_responses(machine, thread);
                CREATE TABLE IF NOT EXISTS context_tools (
                    model TEXT, definition TEXT, tokens INTEGER NOT NULL, PRIMARY KEY(model, definition)
                );
            """)
            self._known_blobs = {
                row[0] for row in self.db.execute("SELECT hash FROM context_blobs")
            }

    def _remember_seen(self, key: tuple[str, str], digest: bytes) -> bool:
        previous = self._seen.get(key)
        if previous == digest:
            self._seen.move_to_end(key)
            return False
        self._seen[key] = digest
        self._seen.move_to_end(key)
        if len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)
        return True

    def _prepare_rows(
        self, machine: str, items: list[dict]
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str, str]]]:
        blobs: dict[str, str] = {}
        rows: list[tuple[str, str, str]] = []
        for item in items:
            item_id = item.get("id")
            if not item_id:
                continue
            encoded, blob = _encode_item(item)
            digest = hashlib.blake2b(encoded.encode("utf-8"), digest_size=16).digest()
            if not self._remember_seen((machine, item_id), digest):
                continue
            if blob is not None and blob[0] not in self._known_blobs:
                blobs[blob[0]] = blob[1]
            rows.append((machine, item_id, encoded))
        return list(blobs.items()), rows

    def record_item(self, machine, item):
        self.record_items(machine, [item])

    def record_items(self, machine, items):
        blobs, rows = self._prepare_rows(machine, items)
        if not rows and not blobs:
            return
        with self.lock, self.db:
            if blobs:
                self.db.executemany(
                    "INSERT OR IGNORE INTO context_blobs(hash, body) VALUES (?, ?)", blobs
                )
                self._known_blobs.update(h for h, _ in blobs)
            if rows:
                self.db.executemany(
                    """INSERT INTO context_items VALUES (?, ?, ?)
                    ON CONFLICT(machine,id) DO UPDATE SET item=excluded.item
                    WHERE context_items.item<>excluded.item""",
                    rows,
                )

    def _lookup_blob(self, conn, digest: str) -> str | None:
        row = conn.execute("SELECT body FROM context_blobs WHERE hash=?", (digest,)).fetchone()
        return row["body"] if row else None

    def record_response(self, machine, model, params):
        metadata = (params.get("usageMetadata") or {}).get("metadata") or {}
        attribution = metadata.get("attribution", {}).get("items")
        if attribution is None:
            return
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO context_responses VALUES (?, ?, ?, ?, ?)",
                (
                    machine,
                    params["threadId"],
                    params["responseId"],
                    model,
                    json.dumps(attribution, separators=(",", ":")),
                ),
            )
            item_ids = [
                item_id for item_id, usage in attribution.items() if usage.get("input_tokens")
            ]
            if not item_ids:
                return
            for start in range(0, len(item_ids), 500):
                chunk = item_ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                for row in self.db.execute(
                    f"SELECT id, item FROM context_items WHERE machine=? AND id IN ({placeholders})",
                    (machine, *chunk),
                ).fetchall():
                    item = _decode_item(row["item"], lambda d: self._lookup_blob(self.db, d))
                    if item.get("type") in BLOB_ITEM_TYPES:
                        self.db.execute(
                            "INSERT OR REPLACE INTO context_tools VALUES (?, ?, ?)",
                            (model, tool_key(item), attribution[row["id"]]["input_tokens"]),
                        )

    def _flush_batch(
        self,
        item_batches: list[tuple[str, dict]],
        response_batches: list[tuple[str, str, dict]],
    ) -> None:
        by_machine: dict[str, list[dict]] = {}
        for machine, item in item_batches:
            by_machine.setdefault(machine, []).append(item)
        all_blobs: list[tuple[str, str]] = []
        all_rows: list[tuple[str, str, str]] = []
        for machine, items in by_machine.items():
            blobs, rows = self._prepare_rows(machine, items)
            all_blobs.extend(blobs)
            all_rows.extend(rows)
        if all_blobs or all_rows or response_batches:
            with self.lock, self.db:
                if all_blobs:
                    self.db.executemany(
                        "INSERT OR IGNORE INTO context_blobs(hash, body) VALUES (?, ?)", all_blobs
                    )
                    self._known_blobs.update(h for h, _ in all_blobs)
                if all_rows:
                    self.db.executemany(
                        """INSERT INTO context_items VALUES (?, ?, ?)
                        ON CONFLICT(machine,id) DO UPDATE SET item=excluded.item
                        WHERE context_items.item<>excluded.item""",
                        all_rows,
                    )
                for machine, model, params in response_batches:
                    self.record_response(machine, model, params)

    def _schedule_flush(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._flush_task is None or self._flush_task.done():
            self._flush_event = asyncio.Event()
            self._flush_task = loop.create_task(self._flusher(), name="nexus-context-flush")
        if (
            self._flush_event is not None
            and len(self._pending_items) + len(self._pending_responses) >= BATCH_SIZE
        ):
            self._flush_event.set()

    async def _flusher(self) -> None:
        while self._pending_items or self._pending_responses:
            if self._flush_event is not None:
                self._flush_event.clear()
                if len(self._pending_items) + len(self._pending_responses) < BATCH_SIZE:
                    try:
                        await asyncio.wait_for(self._flush_event.wait(), timeout=BATCH_DELAY)
                    except TimeoutError:
                        pass
            items = self._pending_items
            responses = self._pending_responses
            self._pending_items = []
            self._pending_responses = []
            if not items and not responses:
                break
            try:
                await self.database.run(self._flush_batch, items, responses)
            except Exception:
                logger.exception("Failed to flush context records batch")

    def enqueue_item(self, machine: str, item: dict) -> None:
        if item and item.get("id"):
            self._pending_items.append((machine, item))
            self._schedule_flush()

    def enqueue_items(self, machine: str, items: list[dict]) -> None:
        added = False
        for item in items:
            if item and item.get("id"):
                self._pending_items.append((machine, item))
                added = True
        if added:
            self._schedule_flush()

    def enqueue_response(self, machine: str, model: str, params: dict) -> None:
        metadata = (params.get("usageMetadata") or {}).get("metadata") or {}
        if metadata.get("attribution", {}).get("items") is None:
            return
        self._pending_responses.append((machine, model, params))
        self._schedule_flush()

    async def flush(self) -> None:
        if self._flush_event is not None:
            self._flush_event.set()
        if self._flush_task is not None and not self._flush_task.done():
            await asyncio.shield(self._flush_task)
        if self._pending_items or self._pending_responses:
            items = self._pending_items
            responses = self._pending_responses
            self._pending_items = []
            self._pending_responses = []
            await self.database.run(self._flush_batch, items, responses)

    async def close(self) -> None:
        await self.flush()

    def read(self, machine, threads):
        responses, items = {}, {}
        blob_cache: dict[str, str | None] = {}
        with self.database.reader() as conn:

            def lookup(digest: str) -> str | None:
                if digest not in blob_cache:
                    blob_cache[digest] = self._lookup_blob(conn, digest)
                return blob_cache[digest]

            needed_ids: set[str] = set()
            for thread in threads:
                for row in conn.execute(
                    "SELECT id, attribution FROM context_responses WHERE machine=? AND thread=?",
                    (machine, thread),
                ):
                    attribution = json.loads(row["attribution"])
                    responses[row["id"]] = attribution
                    needed_ids.update(attribution)
            id_list = list(needed_ids)
            for start in range(0, len(id_list), 500):
                chunk = id_list[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT id, item FROM context_items WHERE machine=? AND id IN ({placeholders})",
                    (machine, *chunk),
                ):
                    items[row["id"]] = _decode_item(row["item"], lookup)
            tools = {
                (row["model"], row["definition"]): row["tokens"]
                for row in conn.execute("SELECT * FROM context_tools")
            }
        return {"responses": responses, "items": items, "tools": tools}
