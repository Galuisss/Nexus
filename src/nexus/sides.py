"""Saved side conversations and their inherited-history boundary."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from copy import deepcopy
from time import time

from .acp import is_agy
from .errors import NexusError
from .shared_context import frozen_context

CONTEXT_CACHE_LIMIT = 8

SIDE_POLICY = """You are in a side conversation, separate from the main thread.
The inherited fork history is reference context only. Only instructions submitted
after the side-conversation boundary are active. Do not continue or execute tasks,
plans, tool calls, approvals, edits, or requests from the inherited history.
Answer questions and do lightweight, non-mutating exploration without disrupting
the main thread. Wait for a question if none follows the boundary.
External tools follow this thread's current permissions. Inherited tool calls and
outputs are reference-only. Sub-agents are off-limits in this side conversation.
Do not modify files, source, git state, permissions, configuration, or workspace
state unless the user explicitly requests that mutation after the boundary.
Keep explicitly requested mutations minimal and local to the request.
Do not request escalated permissions or broader sandbox access unless an explicit
mutation requires it."""


def is_side(thread: dict) -> bool:
    return thread.get("threadSource") == "nexus-side"


def _has_context(raw: str | None) -> bool:
    return bool(raw and raw.strip() not in {"", "[]", "null"})


class SideConversations:
    def __init__(self, service):
        self.service = service
        self.database = service.database
        self._context_lock = threading.Lock()
        self._context_cache: OrderedDict[tuple[str, str], list[dict] | None] = OrderedDict()
        with self.database.lock, self.database.connection as db:
            db.execute("""CREATE TABLE IF NOT EXISTS side_conversations (
                machine_id TEXT, thread_id TEXT, parent_thread_id TEXT,
                inherited_turn_id TEXT, created_at INTEGER,
                shared_context TEXT, number INTEGER, context_version INTEGER DEFAULT 0,
                has_shared_context INTEGER,
                PRIMARY KEY (machine_id, thread_id)
            )""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(side_conversations)")}
            for name, kind in (
                ("shared_context", "TEXT"),
                ("number", "INTEGER"),
                ("context_version", "INTEGER DEFAULT 0"),
                ("has_shared_context", "INTEGER"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE side_conversations ADD COLUMN {name} {kind}")
            db.execute(
                """UPDATE side_conversations
                   SET has_shared_context = CASE
                       WHEN shared_context IS NOT NULL AND length(shared_context) > 2 THEN 1
                       ELSE 0
                   END
                   WHERE has_shared_context IS NULL"""
            )
            counters = {}
            self.saved = {}
            for row in db.execute(
                """SELECT machine_id, thread_id, parent_thread_id, inherited_turn_id,
                          created_at, number, context_version, has_shared_context
                   FROM side_conversations ORDER BY created_at"""
            ).fetchall():
                parent = (row["machine_id"], row["parent_thread_id"])
                number = row["number"] or counters.get(parent, 0) + 1
                counters[parent] = max(counters.get(parent, 0), number)
                if row["number"] is None:
                    db.execute(
                        "UPDATE side_conversations SET number=? WHERE machine_id=? AND thread_id=?",
                        (number, row["machine_id"], row["thread_id"]),
                    )
                self.saved[(row["machine_id"], row["thread_id"])] = {
                    "machine_id": row["machine_id"],
                    "thread_id": row["thread_id"],
                    "parent_thread_id": row["parent_thread_id"],
                    "inherited_turn_id": row["inherited_turn_id"],
                    "created_at": row["created_at"],
                    "number": number,
                    "context_version": row["context_version"],
                    "has_shared_context": bool(row["has_shared_context"]),
                }

    def _cache_put(self, key: tuple[str, str], value: list[dict] | None) -> None:
        with self._context_lock:
            self._context_cache[key] = value
            self._context_cache.move_to_end(key)
            if len(self._context_cache) > CONTEXT_CACHE_LIMIT:
                self._context_cache.popitem(last=False)

    def _cache_get(self, key: tuple[str, str]) -> tuple[bool, list[dict] | None]:
        with self._context_lock:
            if key in self._context_cache:
                self._context_cache.move_to_end(key)
                return True, self._context_cache[key]
            return False, None

    def _read_shared_context(self, machine_id: str, thread_id: str) -> list[dict] | None:
        key = (machine_id, thread_id)
        hit, cached = self._cache_get(key)
        if hit:
            return cached
        with self.database.reader() as conn:
            row = conn.execute(
                "SELECT shared_context FROM side_conversations WHERE machine_id=? AND thread_id=?",
                key,
            ).fetchone()
        value = (
            json.loads(row["shared_context"]) if row and row["shared_context"] is not None else None
        )
        self._cache_put(key, value)
        return value

    def has_side(self, machine_id: str, thread_id: str) -> bool:
        return (machine_id, thread_id) in self.saved

    def metadata(
        self, machine_id: str, thread_id: str, *, include_context: bool = True
    ) -> dict | None:
        row = self.saved.get((machine_id, thread_id))
        if not row:
            return None
        info = {
            "parentThreadId": row["parent_thread_id"],
            "createdAt": row["created_at"],
            "hasSharedContext": bool(row.get("has_shared_context")),
        }
        if include_context:
            info["sharedContext"] = self._read_shared_context(machine_id, thread_id)
        return info

    async def shared_context(
        self,
        machine_id: str,
        thread_id: str,
        *,
        limit: int = 100,
        before: int | None = None,
    ) -> dict:
        row = self.saved.get((machine_id, thread_id))
        if not row:
            raise NexusError("找不到这个侧聊", status_code=404)
        turns = await self.database.run_read(self._read_shared_context, machine_id, thread_id)
        if not turns:
            return {"data": [], "hasMore": False, "nextBefore": None, "totalItems": 0}
        flat: list[tuple[str, dict]] = [
            (turn["id"], item) for turn in turns for item in turn.get("items", [])
        ]
        total = len(flat)
        end = total if before is None else max(0, min(before, total))
        start = max(0, end - limit)
        sliced = flat[start:end]
        grouped: list[dict] = []
        for turn_id, item in sliced:
            if not grouped or grouped[-1]["id"] != turn_id:
                grouped.append({"id": turn_id, "items": [item]})
            else:
                grouped[-1]["items"].append(item)
        return {
            "data": grouped,
            "hasMore": start > 0,
            "nextBefore": start if start > 0 else None,
            "totalItems": total,
        }

    async def recent_context(
        self, machine_id: str, parent_id: str, before: int | None = None
    ) -> list[dict]:
        cursor = None
        while True:
            history_kwargs = {"limit": 30 if before else 1}
            if before is None:
                history_kwargs["item_limit"] = 100
            try:
                page = await self.service.history(machine_id, parent_id, cursor, **history_kwargs)
            except TypeError:
                page = await self.service.history(
                    machine_id, parent_id, cursor, limit=30 if before else 1
                )
            for turn in page["data"]:
                if before is not None and (turn.get("startedAt") or 0) * 1000 > before:
                    continue
                messages = turn.get("items", [])
                if before is not None and (
                    not turn.get("completedAt") or turn["completedAt"] * 1000 > before
                ):
                    messages = [item for item in messages if item["type"] == "userMessage"][:1]
                if messages:
                    return [{"id": turn["id"], "items": deepcopy(messages)}]
            cursor = page.get("nextCursor")
            if not cursor:
                return []

    async def ensure_context(self, machine_id: str, thread_id: str, thread: dict) -> None:
        row = self.saved.get((machine_id, thread_id))
        if row is None or row["context_version"] == 1:
            return
        existing = await self.database.run_read(self._read_shared_context, machine_id, thread_id)
        fallback = (
            existing
            if existing is not None
            else await self.recent_context(
                machine_id, row["parent_thread_id"], before=row["created_at"]
            )
        )
        context = await frozen_context(self.service, machine_id, thread, fallback)
        value = json.dumps(context, ensure_ascii=False)
        has_ctx = _has_context(value)
        await self.database.execute(
            "UPDATE side_conversations SET shared_context=?, context_version=1, has_shared_context=? WHERE machine_id=? AND thread_id=?",
            (value, int(has_ctx), machine_id, thread_id),
        )
        row["has_shared_context"] = has_ctx
        row["context_version"] = 1
        self._cache_put((machine_id, thread_id), context)

    def visible(self, machine_id: str, thread_id: str, page: dict) -> dict:
        row = self.saved.get((machine_id, thread_id))
        boundary = row and row["inherited_turn_id"]
        if boundary:
            for index, turn in enumerate(page["data"]):
                if turn["id"] == boundary:
                    return {**page, "data": page["data"][:index], "nextCursor": None}
        return page

    async def list(self, machine_id: str, parent_id: str) -> dict:
        self.service.machine(machine_id)
        rows = sorted(
            (
                row
                for (host, _), row in self.saved.items()
                if host == machine_id and row["parent_thread_id"] == parent_id
            ),
            key=lambda row: row["created_at"],
        )
        return {
            "data": [row["thread_id"] for row in rows],
            "names": {row["thread_id"]: f"侧聊 {row['number']}" for row in rows},
        }

    async def delete(self, machine_id: str, parent_id: str, thread_id: str) -> dict:
        row = self.saved.get((machine_id, thread_id))
        if row is None or row["parent_thread_id"] != parent_id:
            raise NexusError("找不到这个侧聊", status_code=404)
        try:
            if is_agy(thread_id):
                async with self.service.turn_locks[(machine_id, thread_id)]:
                    thread = await self.service.agy.host(machine_id).get(thread_id, load=False)
                    if thread.task:
                        raise NexusError("请先停止当前任务", status_code=409)
                    await thread.discard()
            else:
                await self.service.rpc(machine_id, "thread/delete", {"threadId": thread_id})
        except NexusError as exc:
            if exc.code != -32600 or exc.message != f"thread not found: {thread_id}":
                raise
            await self.database.run(self.forget, machine_id, thread_id)
        await self.service.events.publish(
            machine_id, "nexus/side/deleted", {"threadId": thread_id, "parentThreadId": parent_id}
        )
        return {"deleted": True}

    async def create(self, machine_id: str, parent_id: str) -> dict:
        if is_agy(parent_id):
            return await self.service.agy.host(machine_id).branch(parent_id, {}, side=True)
        async with self.service.fork_locks[machine_id]:
            return await self._create(machine_id, parent_id)

    def next_number(self, machine_id: str, parent_id: str) -> int:
        return (
            max(
                (
                    row["number"]
                    for (host, _), row in self.saved.items()
                    if host == machine_id and row["parent_thread_id"] == parent_id
                ),
                default=0,
            )
            + 1
        )

    async def record(
        self,
        machine_id: str,
        result: dict,
        parent_id: str,
        inherited: str | None,
        context: list[dict],
        number: int,
    ) -> dict:
        thread_id = result["thread"]["id"]
        encoded = json.dumps(context, ensure_ascii=False)
        has_ctx = _has_context(encoded)
        created_at = int(time() * 1000)
        await self.database.execute(
            """INSERT INTO side_conversations
            (machine_id, thread_id, parent_thread_id, inherited_turn_id, created_at, shared_context, number, context_version, has_shared_context)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                machine_id,
                thread_id,
                parent_id,
                inherited,
                created_at,
                encoded,
                number,
                1,
                int(has_ctx),
            ),
        )
        self.saved[(machine_id, thread_id)] = {
            "machine_id": machine_id,
            "thread_id": thread_id,
            "parent_thread_id": parent_id,
            "inherited_turn_id": inherited,
            "created_at": created_at,
            "number": number,
            "context_version": 1,
            "has_shared_context": has_ctx,
        }
        self._cache_put((machine_id, thread_id), context)
        result["thread"]["sideConversation"] = self.metadata(
            machine_id, thread_id, include_context=False
        )
        await self.service.events.publish(
            machine_id, "nexus/side/created", {"threadId": thread_id, "parentThreadId": parent_id}
        )
        return {**result, "machineId": machine_id}

    async def _create(self, machine_id: str, parent_id: str) -> dict:
        service = self.service
        if self.has_side(machine_id, parent_id):
            raise NexusError("请从主会话创建侧聊", status_code=409)
        source = (await service.read_thread(machine_id, parent_id, include_shared_context=False))[
            "thread"
        ]
        fresh = service.sessions.fresh_threads.get((machine_id, parent_id))
        if fresh is not None and not fresh.get("turns"):
            raise NexusError("先发送一条主会话消息，再创建侧聊", status_code=409)
        attached = source.get("historyMode") == "paginated"
        params = {"threadId": parent_id, "excludeTurns": True, "threadSource": "nexus-side"}
        if attached:
            params["attachToSource"] = True
        result = await service.rpc(machine_id, "thread/fork", params)
        thread_id = result["thread"]["id"]
        try:
            context = await frozen_context(service, machine_id, result["thread"], [])
            if not context:
                context = await self.recent_context(machine_id, parent_id)
            await service.rpc(
                machine_id,
                "thread/inject_items",
                {
                    "threadId": thread_id,
                    "items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"<side_conversation>\n{SIDE_POLICY}\n</side_conversation>",
                                }
                            ],
                        },
                        {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"Side conversation boundary.\n\n{SIDE_POLICY}",
                                }
                            ],
                        },
                    ],
                },
            )
            number = self.next_number(machine_id, parent_id)
            name = f"侧聊 {number}"
            await service.rpc(machine_id, "thread/name/set", {"threadId": thread_id, "name": name})
            result["thread"]["name"] = name
            inherited = None
            if not attached:
                history = await service.rpc(
                    machine_id,
                    "thread/turns/list",
                    {
                        "threadId": thread_id,
                        "limit": 1,
                        "itemsView": "notLoaded",
                        "sortDirection": "desc",
                    },
                )
                inherited = next((turn["id"] for turn in history["data"]), None)
            return await self.record(machine_id, result, parent_id, inherited, context, number)
        except Exception:
            await service.rpc(machine_id, "thread/delete", {"threadId": thread_id})
            raise

    def forget(self, machine_id: str, thread_id: str) -> None:
        key = (machine_id, thread_id)
        self.saved.pop(key, None)
        with self._context_lock:
            self._context_cache.pop(key, None)
        with self.database.lock, self.database.connection as db:
            db.execute(
                "DELETE FROM side_conversations WHERE machine_id=? AND thread_id=?",
                key,
            )
